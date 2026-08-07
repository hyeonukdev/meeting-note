// 6단계 프런트엔드 배선 검증 — jsdom + **실물 모듈** (playwright/chromium 금지).
//
//   web/app/page.jsx 의 배선을 본다: 자동 종료가 실제로 업로드로 이어지는가.
//
//   6단계 1차 반려(BLOCKER 1)의 사각지대: 처음 하네스는 recorder.js 까지만 증명하고
//   page.jsx 를 하나도 증명하지 않았다. 여기서는 진짜 React 로 page.jsx 를 마운트하고,
//   가상 시계로 60분·120분을 지나가게 한 뒤 **XMLHttpRequest 호출 횟수**를 센다.
//
//   스텁 경계는 네트워크·브라우저 API 뿐이다. page.jsx / lib/api.js / lib/recorder.js 는
//   전부 실물이다(`tests/build/stage6.mjs` 를 grep 하면 확인된다).
//
//   구성 (8단계에 저장소로 편입하며 세 벌을 합쳤다)
//     [1][2][3][4]  구현자 원본 시나리오
//     [3b][5][6][7][8]  **6단계 심사자 추가분.** 특히 [3b] 역순 경합은 구현자 시나리오
//                   3이 자물쇠를 지워도 통과하는 무증명 테스트였음을 드러낸 것이다 —
//                   `tests/mutate.mjs` 의 첫 변조가 그 사실을 매 실행마다 재확인한다.
//     [9]           7단계 이월 (복구 배너가 녹음 중 잠기지 않는다)
//     [10]          8단계 이월 (복구 업로드 중에도 녹음을 끝낼 수 있다)

import { JSDOM } from 'jsdom';
import React from 'react';
import ReactDOMClient from 'react-dom/client';
import TestUtils from 'react-dom/test-utils';

const act = TestUtils.act;
const realSetTimeout = globalThis.setTimeout;

// ── DOM ──────────────────────────────────────────────────────────────────────
const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
  url: 'https://localhost:5150/',
  pretendToBeVisual: true,
});
const { window } = dom;
globalThis.window = window;
globalThis.document = window.document;
globalThis.navigator = window.navigator;
globalThis.HTMLElement = window.HTMLElement;
globalThis.Node = window.Node;
globalThis.Event = window.Event;
globalThis.Blob = window.Blob;
globalThis.File = window.File;
globalThis.FormData = window.FormData;
globalThis.MessageChannel = window.MessageChannel;
globalThis.requestAnimationFrame = (fn) => realSetTimeout(() => fn(Date.now()), 0);
globalThis.cancelAnimationFrame = () => {};
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

// ── 가상 시계 ────────────────────────────────────────────────────────────────
//   `setTimeout` 은 실물 그대로 둔다(마이크로태스크 배수구 역할). `setInterval` 만
//   가로채 recorder 의 1초 tick 을 우리가 직접 돌린다 — 실제로 60분을 기다릴 수 없다.
let NOW = 1_700_000_000_000;
Date.now = () => NOW;
const tickers = [];
const fakeSetInterval = (fn) => {
  tickers.push(fn);
  return tickers.length;
};
const fakeClearInterval = () => {};
globalThis.setInterval = fakeSetInterval;
globalThis.clearInterval = fakeClearInterval;
window.setInterval = fakeSetInterval;
window.clearInterval = fakeClearInterval;

const flush = () => new Promise((r) => realSetTimeout(r, 0));
// IndexedDB 쓰기는 직렬화돼 있다(순서 보존). 가상 시계는 동기라 큐가 크게 밀린다 —
// 검사 전에 충분히 비운다. act 로 감싸 React 상태 갱신도 함께 흘려보낸다.
const settle = async (n = 800) => {
  await act(async () => {
    for (let i = 0; i < n; i += 1) await flush();
  });
};

/** 가상 시간을 흘려보낸다. React 상태 변경이 따라오므로 act 로 감싼다. */
async function advance(ms, step = 1000, hook = null) {
  await act(async () => {
    for (let i = 0; i < ms; i += step) {
      NOW += step;
      tickers.forEach((fn) => fn());
      if (hook) hook(NOW);
    }
  });
  await settle(60);
}

// ── 최소 IndexedDB (기존 recorder 하네스와 동일 구현) ────────────────────────
class FakeRequest {
  constructor(run, after) {
    realSetTimeout(() => {
      try {
        this.result = run();
        this.onsuccess && this.onsuccess();
      } catch (err) {
        this.error = err;
        this.onerror && this.onerror();
      }
      after && after();
    }, 0);
  }
}
class FakeStore {
  constructor(name, { keyPath, autoIncrement } = {}) {
    this.name = name;
    this.keyPath = keyPath;
    this.autoIncrement = !!autoIncrement;
    this.rows = new Map();
    this.seq = 0;
    this.indexes = new Map();
  }
  createIndex(name, path) {
    this.indexes.set(name, path);
    return { name };
  }
}
class FakeTx {
  constructor(db, names) {
    this.db = db;
    this.names = names;
    this.pending = 0;
    this.done = false;
    this._schedule();
  }
  _schedule() {
    realSetTimeout(() => {
      if (this.pending > 0 || this.done) return;
      this.done = true;
      this.oncomplete && this.oncomplete();
    }, 0);
  }
  objectStore(name) {
    const store = this.db.stores.get(name);
    const wrap = (run) => {
      this.pending += 1;
      return new FakeRequest(run, () => {
        this.pending -= 1;
        this._schedule();
      });
    };
    return {
      put: (v) => wrap(() => (store.rows.set(v[store.keyPath], v), v[store.keyPath])),
      add: (v) =>
        wrap(() => {
          const key = store.autoIncrement ? ++store.seq : v[store.keyPath];
          store.rows.set(key, { ...v, [store.keyPath]: key });
          return key;
        }),
      get: (key) => wrap(() => store.rows.get(key) || undefined),
      getAll: () => wrap(() => [...store.rows.values()]),
      delete: (key) => wrap(() => store.rows.delete(key)),
      index: (idx) => {
        const path = store.indexes.get(idx);
        return {
          getAll: (key) => wrap(() => [...store.rows.values()].filter((r) => r[path] === key)),
          getAllKeys: (key) =>
            wrap(() => [...store.rows.entries()].filter(([, r]) => r[path] === key).map(([k]) => k)),
        };
      },
    };
  }
}
class FakeDb {
  constructor() {
    this.stores = new Map();
    this.objectStoreNames = { contains: (n) => this.stores.has(n) };
  }
  createObjectStore(name, opts) {
    const store = new FakeStore(name, opts);
    this.stores.set(name, store);
    return store;
  }
  transaction(names) {
    return new FakeTx(this, [].concat(names));
  }
}
const DB = new FakeDb();
globalThis.indexedDB = {
  open() {
    const req = {};
    realSetTimeout(() => {
      req.result = DB;
      if (DB.stores.size === 0) req.onupgradeneeded && req.onupgradeneeded();
      req.onsuccess && req.onsuccess();
    }, 0);
    return req;
  },
};
function wipeDb() {
  DB.stores.forEach((s) => {
    s.rows.clear();
    s.seq = 0;
  });
}

// ── 마이크 / MediaRecorder ───────────────────────────────────────────────────
let recorderInstance = null;
class FakeMediaRecorder {
  static isTypeSupported(t) {
    return t === 'audio/webm;codecs=opus';
  }
  constructor(stream, opts) {
    this.mimeType = opts?.mimeType || 'audio/webm';
    this.state = 'inactive';
    recorderInstance = this;
  }
  start() {
    this.state = 'recording';
  }
  emitChunk(size = 1024) {
    this.ondataavailable && this.ondataavailable({ data: new Blob(['x'.repeat(size)]) });
  }
  stop() {
    this.emitChunk(512);
    this.state = 'inactive';
    this.onstop && this.onstop();
  }
}
globalThis.MediaRecorder = FakeMediaRecorder;
Object.defineProperty(window.navigator, 'mediaDevices', {
  configurable: true,
  value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) },
});

// ── 네트워크 경계 (여기가 유일한 스텁) ───────────────────────────────────────
const json = (body) => ({
  ok: true,
  status: 200,
  json: async () => body,
  text: async () => JSON.stringify(body),
});
globalThis.fetch = async (url) => {
  const u = String(url);
  if (u.includes('/tag-categories')) return json([]);
  if (u.includes('/meetings')) return json({ items: [], next_cursor: null });
  return json({});
};

/** POST /api/meetings 호출 기록. **이 배열의 길이가 곧 업로드 횟수다.** */
let uploads = [];
let uploadShouldFail = false;
// 응답을 **붙잡아 두는** 스위치. 업로드가 진행 중인 순간의 화면 상태를 보려면
// (시나리오 10 — 8단계 이월) 응답이 오기 전에 멈춰 있어야 한다.
let uploadHold = false;
let heldUploads = [];
const releaseHeld = () => {
  const pending = heldUploads;
  heldUploads = [];
  pending.forEach((fn) => fn());
};
class FakeXHR {
  constructor() {
    this.listeners = {};
    this.upload = { addEventListener: () => {} };
  }
  open(method, url) {
    this.method = method;
    this.url = url;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  send(form) {
    const audio = form.get ? form.get('audio') : null;
    uploads.push({
      method: this.method,
      url: this.url,
      bytes: audio && audio.size ? audio.size : 0,
      name: (audio && audio.name) || '',
      title: form.get ? form.get('title') : null,
      tags: form.get ? form.get('tags_draft') : null,
    });
    const finish = () => {
      if (uploadShouldFail) {
        this.status = 500;
        this.responseText = JSON.stringify({ detail: '서버 오류' });
      } else {
        this.status = 202;
        this.responseText = JSON.stringify({ meeting_id: 101, task_id: 'task-1' });
      }
      (this.listeners.load || []).forEach((fn) => fn());
    };
    if (uploadHold) heldUploads.push(finish);
    else realSetTimeout(finish, 0);
  }
}
globalThis.XMLHttpRequest = FakeXHR;
window.XMLHttpRequest = FakeXHR;

// ── 리포트 ───────────────────────────────────────────────────────────────────
let fails = 0;
const say = (ok, label, extra = '') => {
  if (!ok) fails += 1;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${label}${extra ? '  — ' + extra : ''}`);
};

// ── 마운트 도우미 ────────────────────────────────────────────────────────────
const { Home } = await import('./build/stage6.mjs');

let root = null;
let container = null;

async function mount() {
  wipeDb();
  uploads = [];
  uploadShouldFail = false;
  uploadHold = false;
  heldUploads = [];
  tickers.length = 0;
  recorderInstance = null;
  container = document.createElement('div');
  document.body.appendChild(container);
  root = ReactDOMClient.createRoot(container);
  await act(async () => {
    root.render(React.createElement(Home));
  });
  await settle(50);
}

async function unmount() {
  await act(async () => {
    root.unmount();
  });
  container.remove();
}

function findButton(text) {
  return [...container.querySelectorAll('button')].find((b) => b.textContent.includes(text));
}
async function click(text) {
  const btn = findButton(text);
  if (!btn) throw new Error(`버튼을 찾지 못했습니다: ${text}`);
  await act(async () => {
    btn.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  });
  await settle(80);
}
const bodyText = () => container.textContent;

/**
 * 녹음을 n분 진행시킨다. tick 은 5초 간격으로 돌리고(상한 판정 해상도), 청크는 1분에
 * 하나만 넣는다 — 실제 5초 간격이면 60분에 720조각이라 IndexedDB 큐를 비우는 데만
 * 수만 번의 이벤트 루프가 필요하다. 검증 대상은 조각 개수가 아니라 자동 종료 배선이다.
 */
async function record(minutes) {
  let acc = 0;
  await advance(minutes * 60 * 1000, 5000, () => {
    acc += 5000;
    if (acc < 60000) return;
    acc = 0;
    if (recorderInstance && recorderInstance.state === 'recording') recorderInstance.emitChunk();
  });
  await settle(400);
}

// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 1 — 60분 미응답 자동 종료 → 업로드 (PRD 6.1 · 16장 인수기준)
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[1] 60분 미응답 자동 종료 → 즉시 업로드');
await mount();
say(!!findButton('● 녹음 시작'), '초기 화면에 녹음 시작 버튼');
await click('● 녹음 시작');
say(!!findButton('■ 종료하고 업로드'), '녹음 시작 → 종료 버튼으로 전환');

await record(54);
say(!bodyText().includes('분 후 녹음이 자동 종료됩니다'), '54분: 경고 오버레이 없음');
say(uploads.length === 0, '54분: 업로드 없음', `uploads=${uploads.length}`);

await record(1.2); // 55분 통과
say(bodyText().includes('5분 후 녹음이 자동 종료됩니다'), '55분: 경고 오버레이 표시');
say(uploads.length === 0, '55분: 아직 업로드 없음', `uploads=${uploads.length}`);

// 사용자가 아무 것도 하지 않는다(미응답).
await record(5);
await settle(400);

say(uploads.length === 1, '60분 자동 종료 → 업로드 **1회**', `uploads=${uploads.length}`);
say(
  uploads[0]?.method === 'POST' && uploads[0]?.url === '/api/meetings',
  '업로드가 POST /api/meetings 로 나갔다',
  `${uploads[0]?.method} ${uploads[0]?.url}`
);
say(uploads[0]?.bytes > 0, '업로드 본문에 오디오가 실렸다', `${uploads[0]?.bytes}B ${uploads[0]?.name}`);
say(
  bodyText().includes('자동으로 종료하고 업로드했습니다'),
  '자동 종료 사실이 화면에 남는다(recMessage)',
  bodyText().match(/\d+분 상한에 도달해[^.]*\./)?.[0] || '(문구 없음)'
);
say(!!findButton('● 녹음 시작'), '업로드 후 다시 녹음 가능 상태');
{
  const rows = [...container.querySelectorAll('.rec-recovery-list li')];
  say(rows.length === 0, '업로드 성공 → 복구 목록 비어 있음', `rows=${rows.length}`);
}
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 2 — 연장 1회 → 120분 상한 자동 종료 → 업로드 + "이어서 시작" 배너
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[2] 연장 1회 → 120분 상한 자동 종료 → 업로드 + 배너');
await mount();
await click('● 녹음 시작');
await record(55.2);
say(bodyText().includes('5분 후 녹음이 자동 종료됩니다'), '55분: 경고');
await click('Enter — 60분 연장');
say(!bodyText().includes('분 후 녹음이 자동 종료됩니다'), '연장 → 경고 해제');
say(!!findButton('■ 종료하고 업로드'), '연장 후에도 녹음 계속');

await record(60); // 115분
say(bodyText().includes('5분 후 녹음이 자동 종료됩니다'), '115분: 두 번째 경고');
say(!findButton('Enter — 60분 연장'), '연장 소진 → 연장 버튼 없음');

await record(5.2); // 120분 상한
await settle(400);
say(uploads.length === 1, '120분 자동 종료 → 업로드 **1회**', `uploads=${uploads.length}`);
say(
  bodyText().includes('120분 상한에 도달해 자동으로 종료하고 업로드했습니다'),
  '120분 자동 종료·업로드 문구',
  bodyText().match(/\d+분 상한에 도달해[^.]*\./)?.[0] || '(문구 없음)'
);
say(
  bodyText().includes('새 녹음을') && !!findButton('새 녹음 시작'),
  '"이어서 시작" 배너가 업로드 후에도 남는다 (PRD 6.1)'
);
await click('새 녹음 시작');
say(!!findButton('■ 종료하고 업로드'), '배너의 새 녹음 시작 → 별개 세션으로 녹음 재개');
say(uploads.length === 1, '새 녹음 시작이 직전 세션을 다시 올리지 않는다', `uploads=${uploads.length}`);
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 3 — 경합: 상한 도달과 '종료하고 업로드' 클릭이 같은 순간에 일어난다
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[3] 경합 — 자동 종료와 수동 종료 버튼이 동시에');
await mount();
await click('● 녹음 시작');
await record(59.9); // 상한 6초 전, 경고 오버레이가 떠 있다
say(bodyText().includes('5분 후 녹음이 자동 종료됩니다'), '상한 직전: 경고 오버레이');
{
  const manual = findButton('지금 종료하고 업로드');
  say(!!manual, '오버레이에 수동 종료 버튼');
  // 같은 act 안에서 클릭과 상한 통과를 함께 일으킨다 → 두 경로가 모두 살아난다.
  await act(async () => {
    manual.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
    for (let i = 0; i < 20; i += 1) {
      NOW += 1000;
      tickers.forEach((fn) => fn());
    }
  });
  await settle(500);
}
say(uploads.length === 1, '경합에도 업로드는 **1회**', `uploads=${uploads.length}`);
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 4 — 자동 종료 업로드 실패 → 세션이 복구 배너로 살아난다
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[4] 자동 종료 업로드 실패 → 복구 배너');
await mount();
uploadShouldFail = true;
await click('● 녹음 시작');
await record(60.2);
await settle(500);
say(uploads.length === 1, '업로드 시도 1회', `uploads=${uploads.length}`);
say(
  bodyText().includes('업로드에 실패했습니다'),
  '실패 사실이 화면에 남는다',
  bodyText().match(/자동 종료했지만[^]*?다시 올릴 수 있습니다\./)?.[0]?.slice(0, 80) || '(문구 없음)'
);
{
  const rows = [...container.querySelectorAll('.rec-recovery-list li')];
  say(rows.length === 1, '세션이 복구 목록에 살아 있다', `rows=${rows.length}`);
  uploadShouldFail = false;
  await click('업로드');
  say(uploads.length === 2, '복구 배너에서 재업로드 성공', `uploads=${uploads.length}`);
  say(
    [...container.querySelectorAll('.rec-recovery-list li')].length === 0,
    '재업로드 후 복구 목록 비었다'
  );
}
await unmount();


// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 3b (심사관 추가) — 역순 경합: tick 이 먼저 상한을 넘고, 그 직후 사용자가
// 오버레이의 '지금 종료하고 업로드' 를 누른다. recorder.stop() 은 REC_STOPPING 상태에서
// 두 호출 모두에 같은 결과를 돌려주므로 finishAndUpload 가 두 번 도달할 수 있다.
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[3b] 역순 경합 — 자동 종료가 먼저, 수동 클릭이 그 직후');
await mount();
await click('● 녹음 시작');
await record(59.9);
{
  const manual = findButton('지금 종료하고 업로드');
  say(!!manual, '오버레이에 수동 종료 버튼(역순)');
  await act(async () => {
    // 먼저 상한을 넘긴다 → tick 이 stop() 을 건다(state=REC_STOPPING).
    for (let i = 0; i < 20; i += 1) {
      NOW += 1000;
      tickers.forEach((fn) => fn());
    }
    // 아직 onstop 의 write 사슬이 끝나기 전에 사용자가 버튼을 누른다.
    manual.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  });
  await settle(500);
}
say(uploads.length === 1, '역순 경합에도 업로드는 **1회**', `uploads=${uploads.length}`);
await unmount();


// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 5 (심사관 추가) — 자물쇠가 세션이 바뀌면 풀리는가 + 수동 종료 경로 회귀
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[5] 세션 2회차 — 자물쇠 해제 + 수동 종료 경로');
await mount();
// 1회차: 자동 종료(60분)
await click('● 녹음 시작');
await record(60.2);
await settle(400);
say(uploads.length === 1, '1회차 자동 종료 업로드', `uploads=${uploads.length}`);
const firstName = uploads[0]?.name;

// 2회차: 수동 종료 버튼
NOW += 120000;
await click('● 녹음 시작');
say(!!findButton('■ 종료하고 업로드'), '2회차 녹음 시작됨');
await record(3);
await click('■ 종료하고 업로드');
await settle(500);
say(uploads.length === 2, '2회차 수동 종료 → 업로드 (자물쇠가 풀렸다)', `uploads=${uploads.length}`);
say(
  bodyText().includes('녹음을 업로드했습니다'),
  '수동 종료 문구(자동 문구가 아니다)',
  bodyText().match(/녹음을 업로드했습니다|상한에 도달해[^.]*\./)?.[0] || '(문구 없음)'
);
say(uploads[1]?.bytes > 0, '2회차 업로드에 오디오가 실렸다', `${uploads[1]?.bytes}B ${uploads[1]?.name}`);
say(uploads[1]?.name !== firstName || uploads[1]?.bytes !== uploads[0]?.bytes,
    '2회차가 1회차와 다른 녹음이다', `${uploads[0]?.bytes}B → ${uploads[1]?.bytes}B`);
{
  const rows = [...container.querySelectorAll('.rec-recovery-list li')];
  say(rows.length === 0, '두 세션 모두 정리됨', `rows=${rows.length}`);
}
await unmount();


// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 6 (심사관 추가) — 55분 경고의 기본 포커스가 '연장'인가 (PRD 6.1 "Enter 만으로")
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[6] 경고 오버레이 기본 포커스');
await mount();
await click('● 녹음 시작');
await record(55.2);
{
  const ae = document.activeElement;
  const extendBtn = findButton('Enter — 60분 연장');
  say(!!extendBtn, '연장 버튼 존재');
  say(ae === extendBtn, '기본 포커스가 연장 버튼에 있다 (Enter 만으로 연장)', `activeElement=${ae?.textContent?.slice(0,20)}`);
  say(findButton('Enter — 60분 연장')?.className.includes('btn-primary'), '연장이 기본 액션(primary)');
}
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 7 (심사관 추가) — 녹음 중 탭 강제 종료 → 재방문 시 복구 배너 (PRD 16장)
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[7] 녹음 중 탭 강제 종료 → 재방문 복구 배너');
await mount();
await click('● 녹음 시작');
await record(7); // 조각 7개 적재, stop() 은 부르지 않는다
say(uploads.length === 0, '아직 업로드 없음', `uploads=${uploads.length}`);
// 탭이 죽는다: stop() 없이 언마운트. IndexedDB(DB) 는 wipe 하지 않는다.
await act(async () => { root.unmount(); });
container.remove();
tickers.length = 0;

// 재방문 — wipeDb 를 건너뛰고 새로 마운트한다.
uploads = [];
container = document.createElement('div');
document.body.appendChild(container);
root = ReactDOMClient.createRoot(container);
await act(async () => { root.render(React.createElement(Home)); });
await settle(300);
{
  const rows = [...container.querySelectorAll('.rec-recovery-list li')];
  say(rows.length === 1, '재방문 시 복구 배너에 살아남은 세션 1건', `rows=${rows.length}`);
  say(bodyText().includes('아직 업로드되지 않았습니다'), '복구 배너 문구');
  await click('업로드');
  say(uploads.length === 1, '복구 배너에서 업로드 성공', `uploads=${uploads.length}`);
  say(uploads[0]?.bytes > 0, '복구 업로드에 오디오가 실렸다', `${uploads[0]?.bytes}B`);
  say([...container.querySelectorAll('.rec-recovery-list li')].length === 0, '업로드 후 배너 사라짐');
}
await unmount();


// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 8 (심사관 추가) — 1회차 BLOCKER 잔여분:
//   "배너의 '새 녹음 시작'이 업로드 안 된 직전 세션을 화면에서 지운다"
//   120분 상한 + 업로드 실패 → 새 녹음 시작 → 직전 세션이 화면에 남아 있는가?
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[8] 120분 상한 + 업로드 실패 → "새 녹음 시작" 후에도 직전 세션이 남는가');
await mount();
uploadShouldFail = true;
await click('● 녹음 시작');
await record(55.2);
await click('Enter — 60분 연장');
await record(65.2); // 120분 상한 통과
await settle(500);
say(uploads.length === 1, '120분 자동 종료 업로드 시도', `uploads=${uploads.length}`);
say(bodyText().includes('업로드에 실패했습니다'), '실패 문구');
say([...container.querySelectorAll('.rec-recovery-list li')].length === 1, '복구 목록에 1건');
say(!!findButton('새 녹음 시작'), '"이어서 시작" 배너 존재');
await click('새 녹음 시작');
await settle(300);
{
  const rows = [...container.querySelectorAll('.rec-recovery-list li')];
  say(rows.length === 1, '새 녹음 시작 후에도 직전 세션이 복구 목록에 남는다', `rows=${rows.length}`);
  const upBtn = [...container.querySelectorAll('.rec-recovery-list button')].find((b) => b.textContent.includes('업로드'));
  say(!!upBtn, '복구 업로드 버튼 존재');
  // 6단계에서는 여기가 `disabled === true` 였다(당시 알려진 이월 지적). 7단계가
  // `busy` → `uploading` 으로 좁혀 풀었으므로 이제 **눌려야 한다**. 아래 [9]가
  // 같은 사실을 실제 업로드까지 밀어붙여 확인한다.
  say(upBtn?.disabled === false, '녹음 중에도 복구 업로드 버튼이 눌린다 (7단계 수정)', `disabled=${upBtn?.disabled}`);
}
await unmount();


// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 9 (7단계 이월) — 복구 배너가 **녹음 중에도 잠기지 않는다**
//
//   6단계에서는 `busy`(= uploading || recording || starting)로 막혀 녹음 중 최대
//   120분간 복구 조작이 불가능했다. 파일 업로드를 막는 것은 타당하지만(같은 draft 를
//   쓰는 배타적 활동), 복구는 이미 저장된 다른 세션을 올리는 녹음과 무관한 조작이다.
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[9] 복구 배너가 녹음 중에도 살아 있다 (7단계 이월)');
await mount();
uploadShouldFail = true;
await click('● 녹음 시작');
await record(60.2);
await settle(500);
{
  const rows = [...container.querySelectorAll('.rec-recovery-list li')];
  say(rows.length === 1, '실패한 세션이 복구 목록에 있다', `rows=${rows.length}`);
}
uploadShouldFail = false;
// **새 녹음을 시작한 상태**에서 복구 버튼을 본다.
await click('● 녹음 시작');
await record(1);
say(!!findButton('■ 종료하고 업로드'), '지금 녹음 중이다');
{
  const row = container.querySelector('.rec-recovery-list li');
  const btns = [...row.querySelectorAll('button')];
  const up = btns.find((b) => b.textContent.includes('업로드'));
  const rm = btns.find((b) => b.textContent.includes('삭제'));
  say(up && !up.disabled, '녹음 중에도 복구 **업로드** 버튼이 눌린다');
  say(rm && !rm.disabled, '녹음 중에도 복구 **삭제** 버튼이 눌린다');
  const before = uploads.length;
  await click('업로드');
  say(uploads.length === before + 1, '실제로 업로드가 나간다', `uploads=${uploads.length}`);
  say(!!findButton('■ 종료하고 업로드'), '복구 업로드가 진행 중인 녹음을 끊지 않는다');
}
// 파일 업로드는 여전히 막혀 있어야 한다(같은 draft 를 쓰는 배타적 활동).
say(
  bodyText().includes('녹음 중에는 파일 업로드를 쓸 수 없습니다'),
  '파일 업로드 차단은 그대로다'
);
await unmount();


// ─────────────────────────────────────────────────────────────────────────────
// 시나리오 10 (8단계 이월) — **복구 업로드 중에 녹음 수동 종료 버튼이 잠기지 않는다**
//
//   7단계가 복구 버튼의 잠금을 풀면서 생긴 새 조합이다. 복구 업로드가 `uploading` 을
//   켜는데 '■ 종료하고 업로드' 가 그 값을 함께 보고 있어, 남의 업로드 때문에 **내
//   회의를 끝낼 수 없는** 상태가 생겼다. 자동 종료 경로에는 애초에 이 잠금이 없었다.
// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[10] 복구 업로드 중에도 녹음을 끝낼 수 있다 (8단계 이월)');
await mount();
// 1) 업로드에 실패한 세션 하나를 복구 목록에 만든다.
uploadShouldFail = true;
await click('● 녹음 시작');
await record(60.2);
await settle(500);
say(
  [...container.querySelectorAll('.rec-recovery-list li')].length === 1,
  '복구 목록에 1건'
);
// 2) 새 녹음을 시작하고, 복구 업로드를 **응답 전까지 붙잡아** 둔다.
uploadShouldFail = false;
uploadHold = true;
await click('● 녹음 시작');
await record(2);
await click('업로드');           // 복구 업로드 시작 — 응답이 오지 않는다
say(heldUploads.length === 1, '복구 업로드가 진행 중이다', `held=${heldUploads.length}`);
{
  const stop = findButton('■ 종료하고 업로드');
  say(!!stop, '녹음 종료 버튼이 화면에 있다');
  say(stop?.disabled === false, '복구 업로드 중에도 녹음 종료 버튼이 눌린다', `disabled=${stop?.disabled}`);
}
// 3) 실제로 눌러서 끝나는지까지 본다 — `disabled` 만 보면 배선이 죽어도 통과한다.
uploadHold = false;
await click('■ 종료하고 업로드');
await settle(600);
say(uploads.length >= 2, '녹음이 실제로 업로드로 이어졌다', `uploads=${uploads.length}`);
say(!findButton('■ 종료하고 업로드'), '녹음이 끝났다');
// 붙잡아 둔 복구 업로드도 마저 끝난다.
releaseHeld();
await settle(400);
await unmount();


// ─────────────────────────────────────────────────────────────────────────────
console.log(`\n결과: ${fails === 0 ? '전부 PASS' : `${fails}건 FAIL`}`);
process.exit(fails === 0 ? 0 : 1);
