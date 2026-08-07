// 7·8단계 하네스가 **실물 모듈**을 그대로 쓴다는 것을 여기서 고정한다.
//
//   Detail = web/app/meetings/[id]/page.jsx  (오디오 재생 · 재시도 · 삭제 · 배지 · 화자 라벨)
//   Home   = web/app/page.jsx                (목록 D-n 배지 · 빈 전사 배지 · 진행률)
//
// `lib/api.js` 는 스텁하지 않는다 — `fetch` 경계에서만 가로챈다.
export { default as Detail } from '../app/meetings/[id]/page.jsx';
export { default as Home } from '../app/page.jsx';
