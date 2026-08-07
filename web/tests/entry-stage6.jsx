// 6단계 하네스가 **실물 모듈**을 그대로 쓴다는 것을 여기서 고정한다.
//
//   Home     = web/app/page.jsx     (검증 대상: 자동 종료 → 업로드 배선, 복구 배너)
//   recorder = web/lib/recorder.js  (검증 대상: onAutoStop 발화)
//
// `lib/api.js` 는 스텁하지 않는다 — `XMLHttpRequest` 를 가짜로 바꿔 **네트워크 경계**
// 에서만 센다. 번들(`build/stage6.mjs`)을 grep 하면 실물이 들어 있음을 확인할 수 있다.
export { default as Home } from '../app/page.jsx';
export * as recorder from '../lib/recorder.js';
