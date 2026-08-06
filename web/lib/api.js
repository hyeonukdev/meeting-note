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

export function isActive(status) {
  return !isTerminal(status);
}

/** 응답 본문에서 사람이 읽을 오류 메시지를 뽑는다. FastAPI 는 {detail}, Caddy 는 평문. */
async function errorMessage(res) {
  const fallback = `요청이 실패했습니다 (HTTP ${res.status})`;
  try {
    const text = await res.text();
    if (!text) return fallback;
    try {
      const body = JSON.parse(text);
      return body.detail || fallback;
    } catch {
      return text.slice(0, 200) || fallback;
    }
  } catch {
    return fallback;
  }
}

async function getJson(path) {
  const res = await fetch(`${API_BASE}${path}`, { cache: 'no-store' });
  if (!res.ok) throw new Error(await errorMessage(res));
  return res.json();
}

async function sendJson(path, method, body) {
  const res = await fetch(`${API_BASE}${path}`, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(await errorMessage(res));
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
        detail = JSON.parse(xhr.responseText).detail || '';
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
