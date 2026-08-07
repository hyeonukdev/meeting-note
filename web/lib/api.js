// API 호출 한 곳. 화면은 fetch/XHR 을 직접 쓰지 않고 이 모듈만 부른다.
//
// 동일 오리진이므로 절대 URL 이 없다 — Caddy 가 `/api/*` 를 api 컨테이너로 보낸다.
// NEXT_PUBLIC_* 는 빌드 시점에 번들로 박히는 값이라 compose 의 런타임 환경변수는
// 클라이언트 번들에 닿지 않는다. 그래서 기본값 '/api' 를 두고, 이 값이 곧 정답이다.
const API_BASE = process.env.NEXT_PUBLIC_API_BASE || '/api';

// 폴링 주기 (PRD 6.3). 목록 5초 / 상세 2초.
export const LIST_POLL_MS = 5000;
export const DETAIL_POLL_MS = 2000;

// 폴링을 멈춰도 되는 상태 (PRD 6.2·6.3). 서버 app/models.py 의 TERMINAL_STATUSES 와 같다.
const TERMINAL_STATUSES = ['DONE', 'FAILED'];

// 서버 상태값(PRD 6.2)의 한국어 라벨. 목록과 상세가 같은 말을 써야 하므로 화면마다
// 두지 않고 서버 계약이 모여 있는 이 모듈에 둔다.
export const STATUS_LABEL = {
  QUEUED: '대기 중',
  NORMALIZING: '변환 중',
  TRANSCRIBING: '전사 중',
  DIARIZING: '화자 분리 중',
  TRANSCRIBED: '전사 완료',
  SUMMARIZING: '요약 중',
  DONE: '완료',
  FAILED: '실패',
};

export function isTerminal(status) {
  return TERMINAL_STATUSES.includes(status);
}

/**
 * 오디오 잔여일 배지 문구 (PRD D9 · 16장 "목록·상세에 오디오 잔여일 배지").
 *
 * 남은 일수는 **서버가 계산해 내려 준다**(`audio_days_left`). 브라우저가 만료 시각으로
 * 직접 계산하면 PC 시계가 틀어진 만큼 어긋나는데, 이 배지는 "언제 사라지는가"를 알리는
 * 유일한 장치다. 두 화면이 같은 말을 쓰도록 문구도 여기 한 곳에 둔다.
 *
 * @returns {?{text: string, tone: string}} 오디오가 아예 없었던 회의면 null.
 */
export function audioBadge(m) {
  if (!m) return null;
  if (m.audio_deleted_at) return { text: '오디오 삭제됨', tone: 'gone' };
  if (!m.audio_available) return null;
  const left = m.audio_days_left;
  if (left == null) return { text: '오디오 있음', tone: 'ok' };
  // **`D-0` 에 "오늘 삭제"라고 쓰지 않는다** (8단계 이월 — 7단계 spec).
  //   만료 시각이 지나도 실제 삭제는 **다음 04:10 정리 beat** 이다. 07-14 05:00 에
  //   만료되는 오디오는 07-15 04:10 에 지워지므로 배지가 하루 앞서 말한다. 안전한
  //   방향의 오차이지만(있는데 없다고 하는 쪽) 문구가 사실보다 앞서면 사용자는
  //   재처리를 서두르거나, 다음 날 남아 있는 것을 보고 배지를 믿지 않게 된다.
  if (left <= 0) return { text: '오디오 삭제 예정', tone: 'soon' };
  return { text: `오디오 D-${left}`, tone: left <= 2 ? 'soon' : 'ok' };
}

export function isActive(status) {
  return !isTerminal(status);
}

/**
 * FastAPI 422 의 `detail` 은 **배열**이다 (`[{loc, msg, type}, …]`).
 * `new Error(배열)` 은 화면에 `[object Object]` 로 나와 사용자가 무엇이 틀렸는지 알 수 없다.
 */
function detailToText(detail) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((d) => {
        if (typeof d === 'string') return d;
        const where = Array.isArray(d?.loc) ? d.loc.slice(1).join('.') : '';
        const msg = d?.msg || JSON.stringify(d);
        return where ? `${where}: ${msg}` : msg;
      })
      .filter(Boolean)
      .join(' / ');
  }
  if (detail && typeof detail === 'object') return JSON.stringify(detail);
  return '';
}

/** 응답 본문에서 사람이 읽을 오류 메시지를 뽑는다. FastAPI 는 {detail}, Caddy 는 평문. */
async function errorMessage(res) {
  const fallback = `요청이 실패했습니다 (HTTP ${res.status})`;
  try {
    const text = await res.text();
    if (!text) return fallback;
    try {
      const body = JSON.parse(text);
      return detailToText(body.detail) || fallback;
    } catch {
      return text.slice(0, 200) || fallback;
    }
  } catch {
    return fallback;
  }
}

/**
 * HTTP 상태를 실은 Error. 호출자가 404 를 다른 실패와 구분해야 하기 때문이다 —
 * 삭제된 회의를 계속 2초마다 폴링하는 화면을 만들지 않으려면 상태 코드가 필요하다.
 */
async function httpError(res) {
  const err = new Error(await errorMessage(res));
  err.status = res.status;
  return err;
}

async function getJson(path) {
  const res = await fetch(`${API_BASE}${path}`, { cache: 'no-store' });
  if (!res.ok) throw await httpError(res);
  return res.json();
}

async function sendJson(path, method, body) {
  const res = await fetch(`${API_BASE}${path}`, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw await httpError(res);
  // 204(삭제)는 본문이 없다. res.json() 을 부르면 던진다.
  if (res.status === 204) return null;
  return res.json();
}

async function del(path) {
  const res = await fetch(`${API_BASE}${path}`, { method: 'DELETE' });
  if (!res.ok) throw await httpError(res);
  // 204(본문 없음)와 200(갱신된 상태를 돌려주는 삭제)이 섞여 있다.
  if (res.status === 204) return null;
  const text = await res.text();
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

/** 본문 없는 POST (재시도·토글). 쿼리스트링으로만 인자를 받는 엔드포인트용. */
async function post(path, body) {
  const res = await fetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) throw await httpError(res);
  if (res.status === 204) return null;
  return res.json();
}

/**
 * 오디오 업로드 → 202 {meeting_id, task_id}.
 *
 * fetch 가 아니라 XHR 을 쓰는 이유는 하나뿐이다: 업로드 진행률(PRD 6.3 UPLOADING)은
 * XHR 의 `upload.progress` 이벤트로만 얻을 수 있다. 90분 녹음이 수백 MB 라
 * 진행률이 없으면 사용자가 멈춘 줄 알고 재업로드해 큐를 막는다(PRD D10).
 *
 * @param {File|Blob} file      오디오 파일
 * @param {string} [title]      비우면 서버가 날짜 기반으로 자동 생성
 * @param {Array}  [tagsDraft]  [{category, value}] — 저장은 5단계, 지금은 형식만 전달
 * @param {(pct:number)=>void} [onProgress]
 */
export function uploadMeeting({ file, title, tagsDraft, onProgress }) {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    form.append('audio', file, file.name || 'recording.webm');
    if (title) form.append('title', title);
    if (tagsDraft && tagsDraft.length) {
      form.append('tags_draft', JSON.stringify(tagsDraft));
    }

    const xhr = new XMLHttpRequest();
    xhr.open('POST', `${API_BASE}/meetings`);

    xhr.upload.addEventListener('progress', (e) => {
      if (!onProgress || !e.lengthComputable) return;
      onProgress(Math.round((e.loaded / e.total) * 100));
    });

    xhr.addEventListener('load', () => {
      if (xhr.status === 202) {
        try {
          resolve(JSON.parse(xhr.responseText));
        } catch {
          reject(new Error('서버 응답을 해석할 수 없습니다.'));
        }
        return;
      }
      // 413 은 Caddy(request_body 300MB)나 api 어느 쪽에서도 올 수 있다.
      let detail = '';
      try {
        detail = detailToText(JSON.parse(xhr.responseText).detail);
      } catch {
        detail = (xhr.responseText || '').slice(0, 200);
      }
      reject(new Error(detail || `업로드가 실패했습니다 (HTTP ${xhr.status})`));
    });

    xhr.addEventListener('error', () => reject(new Error('네트워크 오류로 업로드에 실패했습니다.')));
    xhr.addEventListener('abort', () => reject(new Error('업로드가 취소되었습니다.')));

    xhr.send(form);
  });
}

/** 목록 (keyset 페이지네이션) → {items, next_cursor} */
export function listMeetings({ limit = 20, cursor } = {}) {
  const qs = new URLSearchParams({ limit: String(limit) });
  if (cursor != null) qs.set('cursor', String(cursor));
  return getJson(`/meetings?${qs.toString()}`);
}

/**
 * 경량 상태 폴링 → {status, progress_pct, eta_sec, chunk_done, chunk_total, queue_pos}
 *
 * 목록 화면은 목록 응답에 진행률이 들어 있어 이것을 쓰지 않는다. 상세 화면(4단계)이
 * 2초 주기로 이 엔드포인트만 호출한다.
 */
export function fetchMeetingStatus(id) {
  return getJson(`/meetings/${id}/status`);
}

/**
 * 상세 → {..., summary, transcript, action_items}
 *
 * 전사본이 수백 KB 라 2초 폴링에 쓰지 않는다. 상세 화면은 이것을 처음 한 번,
 * 그리고 상태가 DONE/FAILED 로 바뀐 순간에 한 번 더 부른다.
 */
export function fetchMeeting(id) {
  return getJson(`/meetings/${id}`);
}

/**
 * 제목·요약·액션아이템 수정 → 갱신된 상세 (`edited=true`).
 *
 * @param {number} id
 * @param {{title?: string, summary?: object, action_items?: Array}} patch
 *   준 필드만 덮는다. `action_items` 는 전체 교체이며 `source='human'` 으로 기록된다.
 */
export function patchMeeting(id, patch) {
  return sendJson(`/meetings/${id}`, 'PATCH', patch);
}

// ── 수명주기·재시도 (7단계 · PRD D9·D11) ──────────────────────────────────
//
// 재시도 두 개는 **사람이 수정한 요약을 덮어쓰기 전에 서버가 409 로 한 번 막는다.**
// 화면은 그 409 의 문구로 확인 창을 띄우고, 승낙하면 `force=true` 로 다시 보낸다.
// 확인 문구를 화면이 아니라 서버가 갖는 이유: 보호 규칙과 안내 문구가 같은 자리에
// 있어야 한 쪽만 낡지 않는다.

/** 요약만 재시도 (전사 재사용) → 202 {meeting_id, task_id}. `force` 없으면 409 가능. */
export function resummarizeMeeting(id, { force = false } = {}) {
  return post(`/meetings/${id}/resummarize?force=${force ? 'true' : 'false'}`);
}

/** 전체 재처리 (오디오 존재 시에만) → 202. 오디오가 없으면 409. */
export function reprocessMeeting(id, { force = false } = {}) {
  return post(`/meetings/${id}/reprocess?force=${force ? 'true' : 'false'}`);
}

/**
 * 확인 완료 토글 → {id, reviewed}.
 * @param {boolean} [reviewed] 주면 그 값으로, 비우면 서버가 뒤집는다.
 */
export function reviewMeeting(id, reviewed) {
  return post(`/meetings/${id}/review`, reviewed === undefined ? {} : { reviewed });
}

/**
 * 원본 오디오 URL (상세 화면 `<audio src>`).
 *
 * fetch 로 받아 Blob 을 만들지 않는다 — 그러면 120분 파일을 통째로 메모리에 올리고
 * Range 탐색을 브라우저가 쓸 수 없게 된다. 엘리먼트에 URL 을 그대로 주면 브라우저가
 * `Range` 로 필요한 구간만 받는다(서버가 206 으로 응답한다).
 */
export function meetingAudioUrl(id) {
  return `${API_BASE}/meetings/${id}/audio`;
}

/** 오디오만 삭제 → 갱신된 수명주기 상태. 회의록 본문은 남는다. */
export function deleteMeetingAudio(id) {
  return del(`/meetings/${id}/audio`);
}

/** 회의 전체 삭제 → 204. 되돌릴 수 없다. */
export function deleteMeeting(id) {
  return del(`/meetings/${id}`);
}

// ── 태그 (5단계) ───────────────────────────────────────────────────────────
//
// 태그 마스터 CRUD 는 `/settings/tags` 한 페이지가 전부 쓴다(PRD 10.2). 목록 응답에
// 항목까지 함께 오므로 카테고리 수만큼 요청을 더 보내지 않는다.

/**
 * 카테고리 + 항목 전부 → [{id, name, kind, sort, active, options: [...]}]
 *
 * @param {{includeInactive?: boolean}} [opts]
 *   기본 true(관리 화면). 태그를 **고르는** 화면은 false 로 불러 비활성 항목을 숨긴다.
 */
export function listTagCategories({ includeInactive = true } = {}) {
  const qs = new URLSearchParams({ include_inactive: String(includeInactive) });
  return getJson(`/tag-categories?${qs.toString()}`);
}

export function createTagCategory(body) {
  return sendJson('/tag-categories', 'POST', body);
}

export function patchTagCategory(id, body) {
  return sendJson(`/tag-categories/${id}`, 'PATCH', body);
}

export function deleteTagCategory(id) {
  return del(`/tag-categories/${id}`);
}

export function createTagOption(body) {
  return sendJson('/tag-options', 'POST', body);
}

export function patchTagOption(id, body) {
  return sendJson(`/tag-options/${id}`, 'PATCH', body);
}

export function deleteTagOption(id) {
  return del(`/tag-options/${id}`);
}

/**
 * 회의 태그 지정·승인·거절 → 갱신된 상세.
 *
 * **주는 목록이 곧 최종 집합**이다.
 *   - 지정·승인 → `{option_id, status:'confirmed'}` 로 포함 (서버가 `source='human'`)
 *   - 거절     → 목록에서 뺀다
 *   - 아직 판단 안 한 제안 → `{option_id, status:'suggested'}` 로 그대로 포함
 *
 * 확정한 것만 `human` 이 되므로 제안 하나를 승인해도 나머지 제안이 함께 확정되지 않는다.
 *
 * @param {number} id
 * @param {{option_id: number, status?: string}[]} tags
 */
export function putMeetingTags(id, tags) {
  return sendJson(`/meetings/${id}/tags`, 'PUT', { tags });
}
