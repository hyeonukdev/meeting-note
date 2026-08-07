// 녹음 — MediaRecorder + IndexedDB 청크 적재 + 상한·경고·연장·복구 (PRD 3장·6.1·D12).
//
// 이 모듈이 지키는 것 하나
// ─────────────────────────────────────────────────────────────────────────────
//   **90분 회의의 소멸은 되돌릴 수 없는 유일한 사고 유형이다**(PRD 3장). 그래서 녹음은
//   메모리에 모았다가 끝에 한 번 저장하지 않는다. `MediaRecorder` 를 5초 타임슬라이스로
//   돌려 **청크가 나올 때마다 IndexedDB 에 적재**한다. 탭이 크래시하거나 사용자가 탭을
//   닫거나 업로드가 실패해도, 다음 방문에서 `listRecoverable()` 이 그 조각들을 찾아내
//   복구 배너로 살릴 수 있다. 메모리 배열 하나에 담아 두면 탭이 죽는 순간 전부 사라진다.
//
// 화면(`app/page.jsx`)과의 역할 분담
// ─────────────────────────────────────────────────────────────────────────────
//   여기: 마이크·타이머·상한·IndexedDB·브라우저 알림 (DOM 을 만들지 않는다)
//   화면: 버튼·카운트다운·전체 화면 경고 오버레이·탭 제목·업로드 호출
//   상태는 `createRecorder({ onChange })` 콜백 한 곳으로만 흘려보낸다.
//
// 브라우저 요구사항
// ─────────────────────────────────────────────────────────────────────────────
//   `getUserMedia` 는 secure context 전용이다. 이 프로젝트가 Caddy `tls internal` +
//   CA 1회 설치로 HTTPS(:5150)를 세운 이유가 그것이다(PRD D1). http:// 로 열면
//   `navigator.mediaDevices` 자체가 없어 `isRecordingSupported()` 가 false 를 준다.

// ── 상한·경고 상수 (PRD 13 — 하드코딩하지 않는다) ────────────────────────────
//
//   `NEXT_PUBLIC_*` 는 **빌드 시점**에 클라이언트 번들로 박히는 값이다(`lib/api.js` 의
//   같은 주석 참조). 그래서 compose 의 `web.environment` 가 아니라 `build.args` 로
//   넘긴다 — `.env` 의 `MAX_RECORD_MINUTES` 를 바꾸면 `docker compose up -d --build web`
//   로 다시 빌드해야 반영된다. 값을 읽는 곳은 이 파일 한 곳뿐이다.
function envInt(raw, fallback) {
  const n = Number.parseInt(raw ?? '', 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

/** 자동 종료까지의 분. 연장하면 이 값만큼 늘어난다 (PRD D12). */
export const MAX_RECORD_MINUTES = envInt(process.env.NEXT_PUBLIC_MAX_RECORD_MINUTES, 60);
/** 연장 횟수. 1 이면 최대 120분 (PRD D12). */
export const MAX_EXTENSIONS = envInt(process.env.NEXT_PUBLIC_MAX_EXTENSIONS, 1);
/** 종료 몇 분 전에 경고할 것인가. 5 면 55분에 경고 (PRD 6.1). */
export const WARN_BEFORE_MINUTES = envInt(process.env.NEXT_PUBLIC_WARN_BEFORE_MINUTES, 5);

/**
 * 타임슬라이스(ms) — **5초**(PRD 3장). 이 값이 곧 "탭이 죽었을 때 잃는 최대 분량"이다.
 * 더 짧게 하면 IndexedDB 쓰기가 잦아지고, 길게 하면 유실 구간이 커진다.
 */
export const TIMESLICE_MS = 5000;

/** 카운트다운 갱신 주기(ms). 남은 시간 표시는 초 단위면 충분하다. */
export const TICK_MS = 1000;

const MINUTE_MS = 60 * 1000;
export const RECORD_LIMIT_MS = MAX_RECORD_MINUTES * MINUTE_MS;
export const WARN_BEFORE_MS = WARN_BEFORE_MINUTES * MINUTE_MS;

/** 클라이언트 상태 (PRD 6.1). UPLOADING 은 화면이 관리한다(업로드는 `lib/api.js`). */
export const REC_IDLE = 'IDLE';
export const REC_STARTING = 'STARTING';
export const REC_RECORDING = 'RECORDING';
export const REC_STOPPING = 'STOPPING';
export const REC_RECORDED = 'RECORDED';
export const REC_ERROR = 'ERROR';

// ── IndexedDB ────────────────────────────────────────────────────────────────
//
//   sessions: 녹음 1건의 메타 + 태그 draft(PRD 10.3)
//   chunks  : 5초마다 들어오는 Blob 조각. `sessionId` 인덱스로 한 녹음의 조각을 모은다.
//
//   조각을 `sessions` 안의 배열에 넣지 않는 이유: 배열에 넣으려면 매번 **전체를 읽어
//   다시 쓰는** 것이 되어 90분 녹음의 마지막 쓰기가 수백 MB 를 복사한다.

const DB_NAME = 'meetingnote-recorder';
const DB_VERSION = 1;
const STORE_SESSIONS = 'sessions';
const STORE_CHUNKS = 'chunks';

let dbPromise = null;

function openDb() {
  if (dbPromise) return dbPromise;
  dbPromise = new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') {
      reject(new Error('이 브라우저에서는 녹음 데이터를 안전하게 보관할 수 없습니다.'));
      return;
    }
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_SESSIONS)) {
        db.createObjectStore(STORE_SESSIONS, { keyPath: 'id' });
      }
      if (!db.objectStoreNames.contains(STORE_CHUNKS)) {
        const store = db.createObjectStore(STORE_CHUNKS, { keyPath: 'seq', autoIncrement: true });
        store.createIndex('sessionId', 'sessionId', { unique: false });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error || new Error('녹음 저장소를 열지 못했습니다.'));
  });
  // 실패한 promise 를 캐시에 남기면 이후 모든 호출이 같은 오류를 재사용한다.
  dbPromise.catch(() => {
    dbPromise = null;
  });
  return dbPromise;
}

function asPromise(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function txDone(transaction) {
  return new Promise((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error);
    transaction.onabort = () => reject(transaction.error);
  });
}

function newSessionId() {
  const rand = Math.random().toString(36).slice(2, 8);
  return `rec-${Date.now()}-${rand}`;
}

/** 브라우저가 실제로 만들어 주는 컨테이너를 고른다. 순서 = 선호도. */
const MIME_CANDIDATES = [
  'audio/webm;codecs=opus',
  'audio/webm',
  'audio/ogg;codecs=opus',
  'audio/mp4', // Safari
];

const MIME_EXT = [
  ['audio/webm', 'webm'],
  ['audio/ogg', 'ogg'],
  ['audio/mp4', 'm4a'],
  ['audio/mpeg', 'mp3'],
  ['audio/wav', 'wav'],
];

export function pickMimeType() {
  if (typeof MediaRecorder === 'undefined') return '';
  for (const type of MIME_CANDIDATES) {
    if (MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(type)) return type;
  }
  return ''; // 브라우저 기본값에 맡긴다
}

/** 파일 확장자. 서버는 내용으로 컨테이너를 판별하지만(ffmpeg) 확장자가 맞아야 읽기 쉽다. */
export function extForMime(mimeType) {
  const base = (mimeType || '').split(';')[0].trim().toLowerCase();
  const hit = MIME_EXT.find(([prefix]) => base === prefix);
  return hit ? hit[1] : 'webm';
}

function stamp(ms) {
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}`;
}

function filenameFor(session) {
  return `recording-${stamp(session.startedAt)}.${extForMime(session.mimeType)}`;
}

/** `01:02:03` / `04:59`. 카운트다운과 녹음 길이 표시가 함께 쓴다. */
export function formatClock(ms) {
  const total = Math.max(0, Math.round((ms || 0) / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const p = (n) => String(n).padStart(2, '0');
  return h > 0 ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
}

export function isRecordingSupported() {
  return (
    typeof window !== 'undefined' &&
    typeof indexedDB !== 'undefined' &&
    typeof MediaRecorder !== 'undefined' &&
    !!navigator.mediaDevices &&
    typeof navigator.mediaDevices.getUserMedia === 'function'
  );
}

// ── 세션 저장소 API ──────────────────────────────────────────────────────────

async function putSession(session) {
  const db = await openDb();
  const transaction = db.transaction(STORE_SESSIONS, 'readwrite');
  transaction.objectStore(STORE_SESSIONS).put(session);
  await txDone(transaction);
  return session;
}

async function getSession(sessionId) {
  const db = await openDb();
  const transaction = db.transaction(STORE_SESSIONS, 'readonly');
  const row = await asPromise(transaction.objectStore(STORE_SESSIONS).get(sessionId));
  await txDone(transaction);
  return row || null;
}

/** 녹음 시작 시점에 세션 행을 먼저 만든다 — 첫 청크보다 메타가 먼저 있어야 복구가 된다. */
export async function createSession({ mimeType, draft } = {}) {
  const session = {
    id: newSessionId(),
    startedAt: Date.now(),
    updatedAt: Date.now(),
    endedAt: null,
    mimeType: mimeType || '',
    state: REC_RECORDING,
    chunkCount: 0,
    bytes: 0,
    durationMs: 0,
    extensions: 0,
    draft: draft || { title: '', tags: [] },
  };
  return putSession(session);
}

/**
 * 청크 1개 적재. **세션 메타 갱신과 같은 트랜잭션**으로 넣는다 — 조각은 저장됐는데
 * 개수·크기가 어긋나 복구 배너가 "0건"으로 보이는 상태를 만들지 않기 위해서다.
 */
export async function appendChunk(sessionId, blob, { durationMs } = {}) {
  const db = await openDb();
  const transaction = db.transaction([STORE_CHUNKS, STORE_SESSIONS], 'readwrite');
  transaction.objectStore(STORE_CHUNKS).add({ sessionId, blob, at: Date.now() });
  const sessions = transaction.objectStore(STORE_SESSIONS);
  const row = await asPromise(sessions.get(sessionId));
  if (row) {
    row.chunkCount = (row.chunkCount || 0) + 1;
    row.bytes = (row.bytes || 0) + (blob.size || 0);
    row.updatedAt = Date.now();
    if (typeof durationMs === 'number') row.durationMs = durationMs;
    sessions.put(row);
  }
  await txDone(transaction);
}

/** 녹음 종료 표시. 여기까지 왔으면 조각은 전부 디스크에 있다. */
export async function finishSession(sessionId, { durationMs } = {}) {
  const row = await getSession(sessionId);
  if (!row) return null;
  row.state = REC_RECORDED;
  row.endedAt = Date.now();
  row.updatedAt = Date.now();
  if (typeof durationMs === 'number') row.durationMs = durationMs;
  return putSession(row);
}

/**
 * 태그·제목 draft 를 세션에 붙여 둔다 (PRD 10.3).
 *
 * 녹음 중 입력한 값은 업로드 multipart 에 함께 실려 나가는데, 탭이 죽으면 그 값도 함께
 * 사라진다. 조각과 같은 자리에 적어 두면 복구 업로드가 draft 까지 그대로 살린다.
 */
export async function saveDraft(sessionId, draft) {
  const row = await getSession(sessionId);
  if (!row) return null;
  row.draft = draft || { title: '', tags: [] };
  row.updatedAt = Date.now();
  return putSession(row);
}

/**
 * 살릴 수 있는 녹음 목록 (최근 순).
 *
 * 조각이 하나도 없는 세션은 내보내지 않는다 — 마이크 권한 거부처럼 시작 직후 끝난
 * 껍데기까지 배너에 띄우면 사용자는 지울 것만 늘어난다. 그런 껍데기는 여기서 청소한다.
 */
export async function listRecoverable() {
  const db = await openDb();
  const transaction = db.transaction(STORE_SESSIONS, 'readonly');
  const rows = await asPromise(transaction.objectStore(STORE_SESSIONS).getAll());
  await txDone(transaction);

  const alive = (rows || []).filter((row) => (row.chunkCount || 0) > 0);
  const empty = (rows || []).filter((row) => !(row.chunkCount || 0));
  await Promise.all(empty.map((row) => discardSession(row.id).catch(() => {})));
  return alive.sort((a, b) => b.startedAt - a.startedAt);
}

/**
 * 조각을 이어 붙여 업로드할 파일 하나로 만든다.
 *
 * MediaRecorder 의 타임슬라이스 조각은 **첫 조각에 컨테이너 헤더가 들어 있고 순서대로
 * 이어 붙이면 그대로 재생 가능한 파일**이 된다. autoIncrement 키가 삽입 순서를
 * 보장하므로 인덱스 순회 결과가 곧 시간 순서다.
 */
export async function loadRecording(sessionId) {
  const session = await getSession(sessionId);
  if (!session) return null;

  const db = await openDb();
  const transaction = db.transaction(STORE_CHUNKS, 'readonly');
  const rows = await asPromise(
    transaction.objectStore(STORE_CHUNKS).index('sessionId').getAll(sessionId)
  );
  await txDone(transaction);

  const parts = (rows || []).map((row) => row.blob).filter(Boolean);
  if (!parts.length) return null;

  const type = session.mimeType || 'audio/webm';
  const blob = new Blob(parts, { type });
  const name = filenameFor(session);
  return {
    session,
    blob,
    name,
    // File 로 감싸 두면 `lib/api.js::uploadMeeting` 이 파일 업로드와 완전히 같은
    // 경로를 탄다 — 녹음 전용 업로드 코드를 따로 만들지 않는다.
    file: new File([blob], name, { type }),
    draft: session.draft || { title: '', tags: [] },
  };
}

/** 세션과 그 조각을 지운다. 업로드 성공 후 · 사용자가 버릴 때. */
export async function discardSession(sessionId) {
  const db = await openDb();
  const transaction = db.transaction([STORE_CHUNKS, STORE_SESSIONS], 'readwrite');
  const index = transaction.objectStore(STORE_CHUNKS).index('sessionId');
  const keys = await asPromise(index.getAllKeys(sessionId));
  const chunks = transaction.objectStore(STORE_CHUNKS);
  (keys || []).forEach((key) => chunks.delete(key));
  transaction.objectStore(STORE_SESSIONS).delete(sessionId);
  await txDone(transaction);
}

// ── 브라우저 알림 (PRD 6.1) ──────────────────────────────────────────────────

/** 녹음 시작 시 한 번 물어 둔다. 55분 경고 시점에 물으면 이미 늦다(회의 중이다). */
export function requestNotificationPermission() {
  try {
    if (typeof Notification === 'undefined') return;
    if (Notification.permission === 'default') Notification.requestPermission();
  } catch {
    // 권한 API 가 막혀 있어도 녹음 자체에는 영향이 없다.
  }
}

function notifyWarning(minutes) {
  try {
    if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return;
    // 회의 중에는 탭이 뒤에 있다. 오버레이만으로는 보이지 않으므로 알림을 함께 띄운다.
    new Notification('녹음이 곧 종료됩니다', {
      body: `${minutes}분 후 자동 종료됩니다. 회의록 탭에서 연장할 수 있습니다.`,
      tag: 'meetingnote-record-warning',
    });
  } catch {
    // 알림 실패는 녹음에 영향을 주지 않는다.
  }
}

// ── 레코더 ───────────────────────────────────────────────────────────────────

/**
 * 녹음 컨트롤러.
 *
 * @param {{onChange?: (state: object) => void, onAutoStop?: (result: object) => void}} opts
 *   `onChange`   상태가 바뀔 때마다(카운트다운 1초 포함) 불린다.
 *   `onAutoStop` **상한 도달로 스스로 멈춘 뒤** 한 번 불린다. 자동 종료에는 사용자의
 *                클릭이 없으므로 화면이 업로드로 이어갈 유일한 통로다(PRD 6.1
 *                "자동 종료 → 즉시 업로드"). 인자는 `stop()` 의 결과와 같다:
 *                `{sessionId, durationMs, limitMs, reachedMax}`.
 *
 * 상태 객체
 *   state        IDLE|STARTING|RECORDING|STOPPING|RECORDED|ERROR
 *   sessionId    IndexedDB 세션 id (복구·삭제에 쓴다)
 *   elapsedMs    경과 시간 (벽시계 기준)
 *   remainingMs  자동 종료까지 남은 시간
 *   limitMs      현재 상한 (연장하면 늘어난다)
 *   extensions   사용한 연장 횟수
 *   canExtend    연장 버튼을 살릴 것인가
 *   warning      경고 시점을 지났는가 (화면이 오버레이를 띄운다)
 *   reachedMax   연장까지 모두 소진하고 자동 종료됐는가 (PRD 6.1 "이어서 시작" 배너)
 *   error        사용자에게 보여 줄 한국어 문장
 */
export function createRecorder({ onChange, onAutoStop } = {}) {
  let state = REC_IDLE;
  let sessionId = null;
  let stream = null;
  let recorder = null;
  let startedAt = 0;
  let limitMs = RECORD_LIMIT_MS;
  let extensions = 0;
  let warned = false;
  let warning = false;
  let reachedMax = false;
  let error = '';
  let ticker = null;
  let autoStopping = false;
  // IndexedDB 쓰기를 직렬화한다. `stop()` 은 이 사슬이 끝난 뒤에야 "저장 완료"라고
  // 말할 수 있다 — 마지막 조각이 쓰이기 전에 파일을 만들면 끝부분이 잘린다.
  let writes = Promise.resolve();
  let stopResolve = null;

  function elapsed() {
    return startedAt ? Date.now() - startedAt : 0;
  }

  function snapshot() {
    const ms = elapsed();
    return {
      state,
      sessionId,
      elapsedMs: ms,
      remainingMs: Math.max(0, limitMs - ms),
      limitMs,
      extensions,
      canExtend: state === REC_RECORDING && extensions < MAX_EXTENSIONS,
      warning,
      reachedMax,
      error,
    };
  }

  function emit() {
    if (onChange) onChange(snapshot());
  }

  function clearTicker() {
    if (ticker !== null) {
      clearInterval(ticker);
      ticker = null;
    }
  }

  /**
   * 1초마다 경과·남은 시간을 다시 계산한다.
   *
   * **`setTimeout` 으로 종료 시각을 예약하지 않고 벽시계로 매번 비교한다.** 배경 탭의
   * 타이머는 브라우저가 크게 늦추고, 절전·화면 잠금에서는 아예 멈춘다. 예약형이면
   * 60분에 끝나야 할 녹음이 70분까지 계속될 수 있다.
   */
  function tick() {
    if (state !== REC_RECORDING) return;
    const ms = elapsed();

    if (!warned && ms >= limitMs - WARN_BEFORE_MS) {
      warned = true;
      warning = true;
      notifyWarning(WARN_BEFORE_MINUTES);
    }
    if (ms >= limitMs && !autoStopping) {
      autoStopping = true;
      // 연장이 남아 있어도 상한에 닿으면 종료한다 — 연장은 사용자의 명시적 행동이며,
      // 자동으로 늘리면 D12 의 상한이 상한이 아니게 된다.
      reachedMax = extensions >= MAX_EXTENSIONS;
      // **`stop()` 의 결과를 버리지 않는다.** 여기서 promise 를 흘려보내면 녹음은
      // RECORDED 로 끝나지만 아무도 업로드를 걸지 않는다 — 사용자 화면에서는 60분
      // 녹음이 그냥 사라진 것처럼 보인다(PRD 6.1 "자동 종료 → 즉시 업로드", 16장 인수기준).
      stop().then(
        (result) => {
          if (!result || !onAutoStop) return;
          try {
            onAutoStop(result);
          } catch (err) {
            // 화면 쪽 후처리가 던져도 레코더 상태는 이미 RECORDED 로 확정돼 있고
            // 조각은 IndexedDB 에 남는다 — 복구 배너가 마지막 방어선이다.
            // eslint-disable-next-line no-console
            console.error('자동 종료 후처리 실패', err);
          }
        },
        (err) => {
          error = `자동 종료에 실패했습니다: ${err?.message || err}`;
          emit();
        }
      );
      return;
    }
    emit();
  }

  async function start({ draft } = {}) {
    if (state === REC_RECORDING || state === REC_STARTING) return snapshot();
    if (!isRecordingSupported()) {
      state = REC_ERROR;
      error =
        '이 브라우저에서는 녹음을 쓸 수 없습니다. HTTPS(https://…:5150)로 접속했는지 확인해 주세요.';
      emit();
      return snapshot();
    }

    state = REC_STARTING;
    error = '';
    warning = false;
    warned = false;
    reachedMax = false;
    autoStopping = false;
    extensions = 0;
    limitMs = RECORD_LIMIT_MS;
    emit();

    requestNotificationPermission();

    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      state = REC_ERROR;
      error =
        err && err.name === 'NotAllowedError'
          ? '마이크 권한이 거부되었습니다. 브라우저 주소창의 권한 설정에서 허용해 주세요.'
          : `마이크를 열지 못했습니다: ${err?.message || err}`;
      emit();
      return snapshot();
    }

    const mimeType = pickMimeType();
    try {
      recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
      const session = await createSession({ mimeType: recorder.mimeType || mimeType, draft });
      sessionId = session.id;
    } catch (err) {
      releaseStream();
      state = REC_ERROR;
      error = `녹음을 시작하지 못했습니다: ${err?.message || err}`;
      emit();
      return snapshot();
    }

    recorder.ondataavailable = (event) => {
      if (!event.data || !event.data.size) return;
      const id = sessionId;
      const at = elapsed();
      // 쓰기를 직렬화한다. 병렬로 던지면 트랜잭션 순서가 뒤섞여 조각 순서를 잃는다.
      writes = writes.then(() =>
        appendChunk(id, event.data, { durationMs: at }).catch((err) => {
          // 여기서 던지면 사슬 전체가 끊긴다. 한 조각을 잃더라도 녹음은 계속한다.
          // eslint-disable-next-line no-console
          console.error('녹음 조각 저장 실패', err);
        })
      );
    };

    recorder.onerror = (event) => {
      error = `녹음 중 오류가 발생했습니다: ${event?.error?.message || '알 수 없음'}`;
      emit();
    };

    recorder.onstop = () => {
      const durationMs = elapsed();
      const id = sessionId;
      // 마지막 `dataavailable` 까지 쓰인 뒤에 "저장 완료"로 표시한다.
      writes = writes
        .then(() => finishSession(id, { durationMs }))
        .catch((err) => {
          // eslint-disable-next-line no-console
          console.error('녹음 종료 기록 실패', err);
        })
        .then(() => {
          releaseStream();
          clearTicker();
          state = REC_RECORDED;
          warning = false;
          emit();
          if (stopResolve) {
            const resolve = stopResolve;
            stopResolve = null;
            // `limitMs` 를 함께 준다 — 자동 종료 안내가 "60분"인지 "120분"인지는
            // 연장 여부에 달려 있고, 그 값을 아는 곳은 여기뿐이다.
            resolve({ sessionId: id, durationMs, limitMs, reachedMax });
          }
        });
    };

    startedAt = Date.now();
    recorder.start(TIMESLICE_MS);
    state = REC_RECORDING;
    clearTicker();
    ticker = setInterval(tick, TICK_MS);
    emit();
    return snapshot();
  }

  function releaseStream() {
    if (stream) {
      stream.getTracks().forEach((track) => track.stop()); // 마이크 표시등을 끈다
      stream = null;
    }
    recorder = null;
  }

  /** 녹음을 끝내고 IndexedDB 기록이 끝날 때까지 기다린다. */
  function stop() {
    if (state !== REC_RECORDING && state !== REC_STOPPING) {
      return Promise.resolve(
        sessionId ? { sessionId, durationMs: elapsed(), limitMs, reachedMax } : null
      );
    }
    if (state === REC_STOPPING && stopResolve) {
      return new Promise((resolve) => {
        const prev = stopResolve;
        stopResolve = (value) => {
          prev(value);
          resolve(value);
        };
      });
    }
    state = REC_STOPPING;
    warning = false;
    emit();
    return new Promise((resolve) => {
      stopResolve = resolve;
      try {
        recorder.stop(); // 마지막 dataavailable → onstop
      } catch (err) {
        // 이미 inactive 인 경우. 조각은 이미 저장돼 있으므로 복구 경로로 넘긴다.
        releaseStream();
        clearTicker();
        state = REC_RECORDED;
        emit();
        stopResolve = null;
        resolve({ sessionId, durationMs: elapsed(), limitMs, reachedMax });
      }
    });
  }

  /** 연장 1회 (PRD D12). 상한을 `MAX_RECORD_MINUTES` 만큼 늘리고 경고를 되돌린다. */
  function extend() {
    if (state !== REC_RECORDING || extensions >= MAX_EXTENSIONS) return snapshot();
    extensions += 1;
    limitMs += RECORD_LIMIT_MS;
    warned = false;
    warning = false;
    emit();
    return snapshot();
  }

  /** 경고 오버레이만 닫는다(녹음은 계속). 연장이 남아 있지 않을 때 쓰는 길이다. */
  function dismissWarning() {
    warning = false;
    emit();
    return snapshot();
  }

  /** 화면이 상태를 다 소비한 뒤 IDLE 로 되돌린다(업로드 완료·버림). */
  function reset() {
    clearTicker();
    releaseStream();
    state = REC_IDLE;
    sessionId = null;
    startedAt = 0;
    limitMs = RECORD_LIMIT_MS;
    extensions = 0;
    warned = false;
    warning = false;
    reachedMax = false;
    error = '';
    autoStopping = false;
    emit();
    return snapshot();
  }

  return {
    start,
    stop,
    extend,
    dismissWarning,
    reset,
    getState: snapshot,
    /** 녹음 중 draft 가 바뀌면 세션에 적어 둔다(탭 크래시 대비). */
    saveDraft: (draft) => (sessionId ? saveDraft(sessionId, draft) : Promise.resolve(null)),
  };
}
