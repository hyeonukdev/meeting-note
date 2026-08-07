// 7단계 프런트엔드 배선 검증 — jsdom + **실물 모듈**.
//
//   playwright/chromium 은 금지(하드 다운 대응 유지)라 6단계에서 쓴 방식을 그대로 쓴다:
//   진짜 React 로 `web/app/meetings/[id]/page.jsx` 와 `web/app/page.jsx` 를 마운트하고,
//   스텁은 **네트워크 경계(fetch)와 브라우저 대화상자(confirm)뿐**이다. lib/api.js 와
//   두 페이지는 전부 실물이다(tests/build/stage7.mjs 를 grep 하면 확인된다).
//
//   증명하려는 것
//     1. 오디오가 있으면 <audio src="/api/meetings/{id}/audio"> 가 그려진다
//     2. 오디오가 없으면 **플레이어 대신 안내 문구**  ← 인수기준 문구 그대로
//     3. D-n 배지가 목록·상세 양쪽에 뜬다
//     4. 요약만 재시도 → POST /resummarize?force=false
//     5. 409(사람 수정 요약) → **서버 문구로 확인** → 승낙 시에만 force=true 재전송
//     6. 확인 거절 → 두 번째 요청이 나가지 않는다
//     7. 확인 완료 토글 / 오디오 삭제 / 회의 삭제(→ 목록으로 이동)
//     8. 처리 중이거나 자격이 없으면 버튼이 잠긴다
//     9. 목록: 빈 전사 DONE 배지, 복구 버튼이 **녹음 중에도 잠기지 않는다**

import { JSDOM, VirtualConsole } from 'jsdom';
import React from 'react';
import ReactDOMClient from 'react-dom/client';
import TestUtils from 'react-dom/test-utils';

const act = TestUtils.act;
const realSetTimeout = globalThis.setTimeout;

// jsdom 은 HTMLMediaElement 를 구현하지 않아 <audio> 마운트 시 jsdomError 를 낸다.
// 그것은 우리 코드의 문제가 아니므로 삼킨다(엘리먼트 자체는 정상적으로 만들어진다).
const vc = new VirtualConsole();
vc.on('jsdomError', () => {});
vc.on('error', () => {});

const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
  url: 'https://localhost:5150/meetings/61',
  pretendToBeVisual: true,
  virtualConsole: vc,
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

// 폴링 타이머는 돌리지 않는다(이 하네스의 검증 대상이 아니다).
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
window.setInterval = globalThis.setInterval;
window.clearInterval = globalThis.clearInterval;

const flush = () => new Promise((r) => realSetTimeout(r, 0));
const settle = async (n = 60) => {
  await act(async () => {
    for (let i = 0; i < n; i += 1) await flush();
  });
};

// ── 확인 대화상자 (두 번째 스텁) ─────────────────────────────────────────────
let confirmAnswer = true;
const confirms = [];
window.confirm = (text) => {
  confirms.push(String(text));
  return confirmAnswer;
};

// ── 네트워크 경계 (유일한 다른 스텁) ─────────────────────────────────────────
const calls = [];
let DETAIL = null;
/** 경로별 응답 오버라이드. `[status, body]` 를 큐로 넣으면 순서대로 소비한다. */
const queued = new Map();

function enqueue(key, status, body) {
  if (!queued.has(key)) queued.set(key, []);
  queued.get(key).push([status, body]);
}

const respond = (status, body) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
  text: async () => (body === undefined ? '' : JSON.stringify(body)),
});

globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  const method = (opts.method || 'GET').toUpperCase();
  calls.push(`${method} ${u}`);

  const key = `${method} ${u.split('?')[0]}`;
  const q = queued.get(key);
  if (q && q.length) {
    const [status, body] = q.shift();
    return respond(status, body);
  }

  if (u.includes('/tag-categories')) return respond(200, []);
  if (method === 'DELETE' && u.endsWith('/audio')) {
    DETAIL = {
      ...DETAIL,
      audio_available: false,
      audio_deleted_at: '2026-08-07T02:00:00Z',
      audio_days_left: null,
    };
    return respond(200, {
      id: DETAIL.id,
      audio_available: false,
      audio_deleted_at: '2026-08-07T02:00:00Z',
      audio_expires_at: DETAIL.audio_expires_at,
      audio_days_left: null,
      audio_bytes: DETAIL.audio_bytes,
    });
  }
  if (method === 'DELETE') return respond(204, undefined);
  if (u.includes('/review')) {
    DETAIL = { ...DETAIL, reviewed: !DETAIL.reviewed };
    return respond(200, { id: DETAIL.id, reviewed: DETAIL.reviewed });
  }
  if (u.includes('/resummarize') || u.includes('/reprocess')) {
    return respond(202, { meeting_id: DETAIL.id, task_id: 't-1' });
  }
  if (u.includes('/status')) {
    return respond(200, { id: DETAIL.id, status: DETAIL.status, progress_pct: 100 });
  }
  if (u.match(/\/meetings\/\d+$/)) return respond(200, DETAIL);
  if (u.includes('/meetings')) return respond(200, { items: LIST, next_cursor: null });
  return respond(200, {});
};

// ── 고정 데이터 ──────────────────────────────────────────────────────────────
const BASE_DETAIL = {
  id: 61,
  title: '2026-08-07 회의',
  meeting_date: '2026-08-07',
  status: 'DONE',
  progress_pct: 100,
  chunk_done: 1,
  chunk_total: 1,
  duration_sec: 300,
  reviewed: false,
  created_at: '2026-08-07T01:31:06Z',
  updated_at: '2026-08-07T01:40:00Z',
  audio_available: true,
  audio_expires_at: '2026-08-14T01:31:06Z',
  audio_deleted_at: null,
  audio_days_left: 7,
  audio_bytes: 355713,
  can_resummarize: true,
  summary: {
    summary_md: '핵심 요약',
    discussion: [],
    decisions: [],
    next_agenda: [],
    project_notes: [],
    edited: false,
    owner_dropped: [],
  },
  transcript: { full_text: '전사본', segments: [] },
  action_items: [],
  tags: [],
};

let LIST = [];

// ── 리포트 ───────────────────────────────────────────────────────────────────
let fails = 0;
const say = (ok, label, extra = '') => {
  if (!ok) fails += 1;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${label}${extra ? '  — ' + extra : ''}`);
};

const { Detail, Home } = await import('./build/stage7.mjs');

let root = null;
let container = null;

async function mount(Component, detail) {
  DETAIL = detail ? { ...BASE_DETAIL, ...detail } : { ...BASE_DETAIL };
  calls.length = 0;
  confirms.length = 0;
  confirmAnswer = true;
  queued.clear();
  globalThis.__NAV_PUSHES = [];
  container = document.createElement('div');
  document.body.appendChild(container);
  root = ReactDOMClient.createRoot(container);
  await act(async () => {
    root.render(React.createElement(Component));
  });
  await settle();
}

async function unmount() {
  await act(async () => root.unmount());
  container.remove();
}

const buttons = () => [...container.querySelectorAll('button')];
const findButton = (text) => buttons().find((b) => b.textContent.includes(text));
async function click(text) {
  const btn = findButton(text);
  if (!btn) throw new Error(`버튼을 찾지 못했습니다: ${text}`);
  await act(async () => {
    btn.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  });
  await settle();
}
const bodyText = () => container.textContent;
const posts = (needle) => calls.filter((c) => c.startsWith('POST') && c.includes(needle));

// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[1] 원본 오디오 재생 (인수기준: 상세에서 원본을 재생할 수 있다)');
await mount(Detail);
{
  const audio = container.querySelector('audio');
  say(!!audio, '<audio> 플레이어가 그려진다');
  say(audio?.hasAttribute('controls'), '재생·일시정지·구간 이동 = 브라우저 기본 컨트롤');
  say(
    audio?.getAttribute('src') === '/api/meetings/61/audio',
    'src 가 Range 를 지원하는 API 로 직접 간다(Blob 화하지 않는다)',
    audio?.getAttribute('src')
  );
  say(audio?.getAttribute('preload') === 'metadata', '전체를 미리 받지 않는다(preload=metadata)');
  say(bodyText().includes('오디오 D-7'), '상세에 잔여일 배지 D-7', bodyText().match(/오디오 D-\d+/)?.[0]);
}
await unmount();

console.log('\n[2] 오디오가 사라진 회의 — 플레이어 대신 안내 문구 (인수기준)');
await mount(Detail, {
  audio_available: false,
  audio_deleted_at: '2026-08-01T00:00:00Z',
  audio_days_left: null,
});
say(!container.querySelector('audio'), '플레이어를 그리지 않는다');
say(
  bodyText().includes('원본 오디오가 삭제되었습니다'),
  '안내 문구가 대신 표시된다',
  bodyText().match(/원본 오디오가 삭제되었습니다[^.]*\./)?.[0]
);
say(bodyText().includes('오디오 삭제됨'), '배지도 삭제됨으로 바뀐다');
say(!findButton('전체 재처리')?.disabled === false, '오디오 없으면 전체 재처리 버튼 잠금');
say(findButton('요약만 재시도')?.disabled === false, '전사본이 있으면 요약만 재시도는 살아 있다');
await unmount();

console.log('\n[3] 요약만 재시도 → force 없이 나간다');
await mount(Detail);
await click('요약만 재시도');
say(posts('/resummarize').length === 1, 'POST 1회', posts('/resummarize').join(' '));
say(
  posts('/resummarize')[0].includes('force=false'),
  '처음에는 force=false (서버가 판단하게 둔다)',
  posts('/resummarize')[0]
);
say(confirms.length === 0, '수정하지 않은 요약은 확인창 없이 진행');
await unmount();

console.log('\n[4] 사람이 수정한 요약 — 409 → 서버 문구로 확인 → 승낙 시에만 덮어쓴다');
await mount(Detail);
enqueue('POST /api/meetings/61/resummarize', 409, {
  detail: '이 회의의 요약은 사람이 수정한 내용입니다. 다시 요약하면 수정한 내용이 새 요약으로 대체됩니다. 그래도 진행하시겠습니까?',
});
confirmAnswer = true;
await click('요약만 재시도');
say(posts('/resummarize').length === 2, '409 후 정확히 한 번만 재전송', String(posts('/resummarize').length));
say(
  confirms.some((c) => c.includes('사람이 수정한 내용입니다')),
  '확인 문구가 **서버가 준 문구** 그대로다',
  confirms[0]?.slice(0, 30)
);
say(
  String(posts('/resummarize')[1] || '').includes('force=true'),
  '두 번째 요청만 force=true',
  posts('/resummarize')[1] || '(재전송 없음)'
);
await unmount();

console.log('\n[5] 확인을 거절하면 덮어쓰지 않는다');
await mount(Detail);
enqueue('POST /api/meetings/61/resummarize', 409, { detail: '사람이 수정한 요약입니다.' });
confirmAnswer = false;
await click('요약만 재시도');
say(posts('/resummarize').length === 1, '재전송 없음', String(posts('/resummarize').length));
say(bodyText().includes('사람이 수정한 요약입니다'), '거절 사유를 화면에 남긴다');
await unmount();

console.log('\n[6] 확인 완료 토글');
await mount(Detail);
// 버튼 라벨에도 "확인 완료"가 들어가므로 배지 엘리먼트로 판정한다.
say(!container.querySelector('.badge-reviewed'), '초기: 확인 배지 없음');
await click('확인 완료로 표시');
say(posts('/review').length === 1, 'POST /review 1회', posts('/review').join(''));
say(
  !!container.querySelector('.badge-reviewed'),
  '배지가 켜진다',
  container.querySelector('.badge-reviewed')?.textContent
);
await click('☑ 확인 완료');
say(posts('/review').length === 2, '다시 누르면 해제 요청');
await unmount();

console.log('\n[7] 오디오만 삭제 → 회의록 본문은 남고 플레이어만 사라진다');
await mount(Detail);
confirmAnswer = true;
await click('오디오 삭제');
say(confirms.some((c) => c.includes('되돌릴 수 없')), '삭제 전 확인을 받는다', confirms[0]?.slice(0, 24));
say(calls.some((c) => c === 'DELETE /api/meetings/61/audio'), 'DELETE /audio 로 나갔다');
say(!container.querySelector('audio'), '플레이어가 사라진다');
say(bodyText().includes('핵심 요약'), '회의록 본문은 그대로 남는다');
say(bodyText().includes('원본 오디오를 삭제했습니다'), '결과를 알린다');
await unmount();

console.log('\n[8] 회의 전체 삭제 → 목록으로 돌아간다');
await mount(Detail);
confirmAnswer = false;
await click('회의 삭제');
say(!calls.some((c) => c === 'DELETE /api/meetings/61'), '확인을 거절하면 요청이 나가지 않는다');
confirmAnswer = true;
await click('회의 삭제');
say(calls.some((c) => c === 'DELETE /api/meetings/61'), 'DELETE /api/meetings/61');
say(globalThis.__NAV_PUSHES.includes('/'), '삭제 후 목록으로 이동', JSON.stringify(globalThis.__NAV_PUSHES));
await unmount();

console.log('\n[9] 처리 중에는 재시도·삭제 버튼이 잠긴다 (워커와의 경합 방지)');
await mount(Detail, { status: 'TRANSCRIBING', progress_pct: 42 });
say(findButton('요약만 재시도')?.disabled === true, '요약만 재시도 잠금');
say(findButton('전체 재처리')?.disabled === true, '전체 재처리 잠금');
say(findButton('오디오 삭제')?.disabled === true, '오디오 삭제 잠금');
say(findButton('회의 삭제')?.disabled === true, '회의 삭제 잠금');
say(findButton('확인 완료로 표시')?.disabled === false, '확인 토글은 처리 중에도 가능(파괴적이지 않다)');
await unmount();

console.log('\n[10] 전사본이 없으면 요약만 재시도를 걸 수 없다');
await mount(Detail, { can_resummarize: false, transcript: null, summary: null });
say(findButton('요약만 재시도')?.disabled === true, '버튼 잠금');
say(findButton('전체 재처리')?.disabled === false, '오디오가 있으므로 전체 재처리는 가능');
await unmount();

console.log('\n[11] 목록 — D-n 배지 · 빈 전사 배지 · 확인 배지');
LIST = [
  {
    id: 61, title: '오늘 녹음', status: 'DONE', progress_pct: 100, chunk_total: 1,
    created_at: '2026-08-07T01:31:06Z', reviewed: false, tags: [],
    audio_available: true, audio_expires_at: '2026-08-14T01:31:06Z',
    audio_deleted_at: null, audio_days_left: 7, audio_bytes: 1,
  },
  {
    id: 60, title: '내일 만료', status: 'DONE', progress_pct: 100, chunk_total: 1,
    created_at: '2026-08-01T00:00:00Z', reviewed: true, tags: [],
    audio_available: true, audio_expires_at: '2026-08-08T00:00:00Z',
    audio_deleted_at: null, audio_days_left: 1, audio_bytes: 1,
  },
  {
    id: 59, title: '무음 녹음', status: 'DONE', progress_pct: 100, chunk_total: 0,
    created_at: '2026-08-01T00:00:00Z', reviewed: false, tags: [],
    audio_available: false, audio_expires_at: '2026-08-08T00:00:00Z',
    audio_deleted_at: '2026-08-06T00:00:00Z', audio_days_left: null, audio_bytes: 1,
  },
];
await mount(Home);
{
  const rows = [...container.querySelectorAll('.meeting-row')];
  say(rows.length === 3, '목록 3행', String(rows.length));
  say(rows[0].textContent.includes('오디오 D-7'), '목록에 잔여일 배지 (인수기준)', rows[0].textContent.match(/오디오 D-\d+/)?.[0]);
  say(
    !!rows[1].querySelector('.badge-audio-soon'),
    'D-1 은 경고색으로 구분한다',
    rows[1].querySelector('.badge-audio-soon')?.textContent
  );
  say(rows[1].textContent.includes('확인'), '확인 완료 배지');
  say(
    rows[2].textContent.includes('전사 없음'),
    '빈 전사 DONE 이 정상 요약과 구별된다 (7단계 이월)',
  );
  say(rows[2].textContent.includes('오디오 삭제됨'), '삭제된 오디오 배지');
  say(!rows[0].textContent.includes('전사 없음'), '정상 회의에는 빈 전사 배지가 없다');
}
await unmount();

console.log(`\n${fails === 0 ? '모두 통과' : fails + '건 실패'}`);
process.exit(fails === 0 ? 0 : 1);
