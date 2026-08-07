// 8단계 프런트엔드 검증 — jsdom + **실물 모듈** (playwright/chromium 금지).
//
//   증명하려는 것
//     1. 전사본에 `화자 1/2/…` 라벨이 붙는다              (완료 기준 1)
//     2. 같은 화자가 이어 말하면 라벨을 되풀이하지 않는다
//     3. 화자분리가 없으면(`none`·실패) 라벨 칸이 아예 없다 (완료 기준 4·5)
//     3b. 그리고 **`none`(설정으로 끔)과 `failed`(실패)의 문구가 다르다** —
//         화면상 결과가 같으므로 이 한 줄이 유일한 구별 수단이다 (judge BLOCKER)
//     4. `DIARIZING` 이 상태로 화면에 나타난다             (완료 기준 2)
//     5. `DIARIZING` 에는 진행률 대신 **예상 소요시간만**  (PRD 6.3 표)
//     6. `D-0` 배지 문구가 실제 삭제 시각보다 앞서지 않는다 (8단계 이월 4)
//
//   스텁은 네트워크 경계(fetch)와 Next 런타임뿐이다. `lib/api.js` 와 두 페이지는
//   전부 실물이다 — `tests/build/stage7.mjs` 를 grep 하면 확인된다.

import { JSDOM, VirtualConsole } from 'jsdom';
import React from 'react';
import ReactDOMClient from 'react-dom/client';
import TestUtils from 'react-dom/test-utils';

const act = TestUtils.act;
const realSetTimeout = globalThis.setTimeout;

// jsdom 은 HTMLMediaElement 를 구현하지 않아 <audio> 마운트 시 jsdomError 를 낸다.
const vc = new VirtualConsole();
vc.on('jsdomError', () => {});
vc.on('error', () => {});

const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
  url: 'https://localhost:5150/meetings/62',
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
window.confirm = () => true;

const flush = () => new Promise((r) => realSetTimeout(r, 0));
const settle = async (n = 60) => {
  await act(async () => {
    for (let i = 0; i < n; i += 1) await flush();
  });
};

// ── 네트워크 경계 (유일한 스텁) ──────────────────────────────────────────────
let DETAIL = null;
let LIST = [];
const respond = (status, body) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
  text: async () => (body === undefined ? '' : JSON.stringify(body)),
});

globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  const method = (opts.method || 'GET').toUpperCase();
  if (u.includes('/tag-categories')) return respond(200, []);
  if (u.includes('/status')) {
    return respond(200, {
      id: DETAIL.id,
      status: DETAIL.status,
      progress_pct: DETAIL.progress_pct,
      eta_sec: DETAIL.eta_sec,
      chunk_done: DETAIL.chunk_done,
      chunk_total: DETAIL.chunk_total,
      queue_pos: null,
      error: null,
    });
  }
  if (u.match(/\/meetings\/\d+$/) && method === 'GET') return respond(200, DETAIL);
  if (u.includes('/meetings')) return respond(200, { items: LIST, next_cursor: null });
  return respond(200, {});
};

// ── 고정 데이터 ──────────────────────────────────────────────────────────────
const SEGMENTS = [
  { start: 0.0, end: 3.7, text: '새로 나온 최신 기술 얘기해도 되고요.', speaker: '화자 1' },
  { start: 3.7, end: 6.2, text: '어떤 회사 동향들 이런 거요.', speaker: '화자 1' },
  { start: 6.2, end: 10.7, text: '왜 그러세요.', speaker: '화자 2' },
  { start: 10.7, end: 21.7, text: '일단 정리를 계속 하죠.', speaker: '화자 3' },
];

const BASE = {
  id: 62,
  title: '2026-08-07 주간 정례',
  meeting_date: '2026-08-07',
  status: 'DONE',
  progress_pct: 100,
  eta_sec: null,
  chunk_done: 1,
  chunk_total: 1,
  duration_sec: 300,
  reviewed: false,
  stt_model: 'large-v3',
  llm_model: 'qwen3.6:27b-wiki',
  diarization_backend: 'speechbrain',
  proc_sec: 120,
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
  transcript: { full_text: '전사 전문', segments: SEGMENTS },
  action_items: [],
  tags: [],
};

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
  DETAIL = { ...BASE, ...(detail || {}) };
  container = document.createElement('div');
  document.body.appendChild(container);
  root = ReactDOMClient.createRoot(container);
  await act(async () => root.render(React.createElement(Component)));
  await settle();
}

async function unmount() {
  await act(async () => root.unmount());
  container.remove();
}

const bodyText = () => container.textContent;
const rows = () => [...container.querySelectorAll('.transcript > li')];

// 메타데이터 `<dl class="kv">` 에서 한 항목의 **값만** 떼어 온다. `화자분리` 줄은
// "설정으로 끔"과 "실패"를 가르는 화면상 유일한 자리라, 본문 전체 검색이 아니라
// 이 줄을 정확히 집어서 본다.
const metaLine = (label = '화자분리') => {
  const kids = [...(container.querySelector('dl.kv')?.children || [])];
  const i = kids.findIndex((el) => el.tagName === 'DT' && el.textContent === label);
  return i >= 0 && kids[i + 1] ? kids[i + 1].textContent : '';
};

// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[1] 전사본에 화자 라벨이 붙는다 (완료 기준 1)');
await mount(Detail);
{
  const items = rows();
  say(items.length === 4, `전사본 ${items.length}줄`, `${items.length}`);
  const labels = items.map((li) => li.querySelector('.seg-speaker')?.textContent || '');
  say(
    JSON.stringify(labels) === JSON.stringify(['화자 1', '화자 1', '화자 2', '화자 3']),
    '줄마다 화자 라벨이 있다',
    labels.join(' | ')
  );
  say(bodyText().includes('화자 1'), '`화자 1` 문구가 화면에 있다');
  say(bodyText().includes('화자 3'), '`화자 3` 문구가 화면에 있다');
  say(
    items[0].querySelector('.seg-time')?.textContent === '00:00',
    '시각 표시가 그대로 남아 있다',
    items[0].querySelector('.seg-time')?.textContent
  );
  say(
    items[2].querySelector('.seg-text')?.textContent === '왜 그러세요.',
    '본문이 라벨에 밀려나지 않는다'
  );
}
{
  // 같은 화자가 이어 말하는 줄은 라벨을 되풀이하지 않는다(자리는 지킨다).
  const items = rows();
  say(
    !items[0].querySelector('.seg-speaker').className.includes('is-same'),
    '첫 줄은 라벨을 보여 준다'
  );
  say(
    items[1].querySelector('.seg-speaker').className.includes('is-same'),
    '같은 화자가 이어지면 라벨을 감춘다'
  );
  say(
    !items[2].querySelector('.seg-speaker').className.includes('is-same'),
    '화자가 바뀌면 다시 보여 준다'
  );
}
say(bodyText().includes('화자분리'), '메타데이터에 화자분리 백엔드 표시');
// `화자분리: speechbrain` 은 범주가 어긋난 답이다 — 작업명에 대한 답은 여부여야 한다.
say(bodyText().includes('적용함 (speechbrain)'), '적용 여부 + 백엔드', metaLine());
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[2] 화자분리를 하지 않았으면 라벨 칸이 없다 (완료 기준 4·5)');
const NO_LABELS = {
  full_text: '전사 전문',
  segments: SEGMENTS.map(({ speaker, ...rest }) => rest),
};
await mount(Detail, { diarization_backend: 'none', transcript: NO_LABELS });
let offText = '';
{
  const items = rows();
  say(items.length === 4, '전사본은 그대로 4줄', `${items.length}`);
  say(
    items.every((li) => !li.querySelector('.seg-speaker')),
    '라벨 엘리먼트가 아예 없다 (빈 화자를 그리지 않는다)'
  );
  say(!bodyText().includes('화자 1'), '`화자 1` 문구가 없다');
  say(items[0].querySelector('.seg-time')?.textContent === '00:00', '시각은 그대로');
  offText = metaLine();
  say(offText === '설정으로 끔', '설정으로 껐다고 알려 준다', offText);
}
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
// 8단계 judge BLOCKER: `none`(설정으로 끔)과 `failed`(실패)가 같은 화면을 만들면
// 안 된다. 라벨이 없다는 결과는 둘이 똑같으므로 **이 한 줄이 유일한 구별 수단**이다.
// PRD 6.2 에 따라 실패는 `error` 없이 통과한다 — 여기서 말하지 않으면 사용자는
// 기능이 꺼져 있다고 믿는다.
console.log('\n[2b] 화자분리 "실패"를 "하지 않음"으로 말하지 않는다 (judge BLOCKER)');
await mount(Detail, { diarization_backend: 'failed', transcript: NO_LABELS });
{
  const failText = metaLine();
  say(failText.includes('실패'), '실패했다는 사실이 화면에 남는다', failText);
  say(!failText.includes('설정으로 끔'), '설정으로 껐다고 단정하지 않는다', failText);
  say(!failText.includes('하지 않음'), '"하지 않음"으로 뭉뚱그리지 않는다', failText);
  say(failText !== offText, '설정 끔과 실패의 문구가 서로 다르다', `${offText} ≠ ${failText}`);
  say(
    rows().every((li) => !li.querySelector('.seg-speaker')),
    '실패해도 전사본은 남는다 (라벨 칸만 없다 — PRD 6.2 통과)'
  );
  say(!bodyText().includes('오류') && !container.querySelector('.msg-error'), '오류 배너는 뜨지 않는다');
}
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[3] DIARIZING 상태가 화면에 반영된다 (완료 기준 2)');
await mount(Detail, {
  status: 'DIARIZING',
  progress_pct: 100,
  eta_sec: 75,
  chunk_done: null,
  chunk_total: null,
  summary: null,
  diarization_backend: null,
});
{
  say(bodyText().includes('화자 분리 중'), '상태 배지가 `화자 분리 중`');
  // PRD 6.3: 진행률 산출 불가 → 예상 소요시간만.
  say(!bodyText().includes('100%'), '전사에서 온 100% 를 그대로 두지 않는다');
  say(
    container.querySelector('.progress') === null,
    '채울 근거가 없으므로 진행률 막대를 그리지 않는다'
  );
  say(bodyText().includes('약 1분 남음'), '예상 소요시간만 표시', bodyText().match(/약 \d+분 남음/)?.[0]);
}
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[4] 목록에서도 DIARIZING 은 진행률을 말하지 않는다');
LIST = [
  {
    id: 62,
    title: '화자 분리 중인 회의',
    status: 'DIARIZING',
    progress_pct: 100,
    eta_sec: 900,
    chunk_done: null,
    chunk_total: null,
    duration_sec: 3600,
    reviewed: false,
    created_at: '2026-08-07T01:31:06Z',
    audio_available: true,
    audio_expires_at: '2026-08-14T01:31:06Z',
    audio_deleted_at: null,
    audio_days_left: 7,
    audio_bytes: 1,
    tags: [],
  },
];
await mount(Home);
{
  say(bodyText().includes('화자 분리 중'), '목록 배지도 `화자 분리 중`');
  say(!bodyText().includes('100%'), '목록에 100% 를 띄우지 않는다');
  say(
    container.querySelector('.progress-row') === null,
    '목록 막대도 그리지 않는다 (PRD 6.3 산출 불가)'
  );
  say(bodyText().includes('약 15분 남음'), 'ETA 만 남는다 (60분 × 0.25)', bodyText().match(/약 \d+분 남음/)?.[0]);
}
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
console.log('\n[5] D-0 배지 문구가 실제 삭제 시각보다 앞서지 않는다 (8단계 이월 4)');
LIST = [
  {
    id: 63,
    title: '만료 당일 회의',
    status: 'DONE',
    progress_pct: 100,
    chunk_done: 1,
    chunk_total: 1,
    duration_sec: 300,
    reviewed: false,
    created_at: '2026-07-31T01:31:06Z',
    audio_available: true,
    audio_expires_at: '2026-08-07T01:31:06Z',
    audio_deleted_at: null,
    audio_days_left: 0,
    audio_bytes: 1,
    tags: [],
  },
];
await mount(Home);
{
  say(
    !bodyText().includes('오디오 오늘 삭제'),
    '"오늘 삭제"라고 단정하지 않는다 — 실제 삭제는 다음 04:10 beat 이다'
  );
  say(bodyText().includes('오디오 삭제 예정'), '대신 `오디오 삭제 예정`', container.querySelector('.badge-audio-soon')?.textContent);
  say(
    !!container.querySelector('.badge-audio-soon'),
    '급함을 알리는 색(soon)은 그대로 유지한다'
  );
}
await unmount();

// D-1 이상은 문구가 바뀌지 않았는지 (회귀)
LIST[0] = { ...LIST[0], audio_days_left: 3 };
await mount(Home);
say(bodyText().includes('오디오 D-3'), 'D-n 문구는 그대로', bodyText().match(/오디오 D-\d+/)?.[0]);
await unmount();

// ─────────────────────────────────────────────────────────────────────────────
console.log(`\n결과: ${fails === 0 ? '전부 PASS' : `${fails}건 FAIL`}`);
process.exit(fails === 0 ? 0 : 1);
