'use client';

// 녹음(6단계) + 파일 업로드 + 목록 + 상태 폴링 (2단계) + 상세 링크 (4단계) + 태그 draft (5단계).
//
// 화면 순서: 복구 배너 → 녹음 → 회의 정보(제목·태그 draft) → 파일 업로드 → 목록.
// 제목·태그는 **녹음과 파일 업로드가 같은 draft 를 쓴다**(PRD 10.3). 두 벌로 두면 어느
// 쪽에 입력했는지에 따라 결과가 달라지고, 사용자는 그 차이를 화면에서 알 수 없다.

import Link from 'next/link';
import { useCallback, useEffect, useRef, useState } from 'react';

import {
  LIST_POLL_MS,
  STATUS_LABEL,
  audioBadge,
  isActive,
  listMeetings,
  listTagCategories,
  uploadMeeting,
} from '../lib/api';
import {
  MAX_EXTENSIONS,
  MAX_RECORD_MINUTES,
  REC_IDLE,
  REC_RECORDING,
  REC_STARTING,
  REC_STOPPING,
  WARN_BEFORE_MINUTES,
  createRecorder,
  discardSession,
  formatClock,
  isRecordingSupported,
  listRecoverable,
  loadRecording,
} from '../lib/recorder';

// 배지 색 그룹. 상태마다 색을 만들지 않고 4가지로 묶는다.
function badgeKind(status) {
  if (status === 'DONE') return 'done';
  if (status === 'FAILED') return 'failed';
  if (status === 'QUEUED') return 'queued';
  return 'active';
}

// 진행률 막대를 그릴 상태. 숫자만으로는 "값이 오르고 있다"가 잘 읽히지 않는다 —
// 전사는 최장 80분이고, 그 사이 화면이 살아 있음을 보여 주는 것이 진행률의 목적이다(PRD D10).
// TRANSCRIBED·SUMMARIZING 도 포함한다: TRANSCRIBED 는 종단 상태가 아니라 요약으로 넘어가는
// 통과 지점이고(PRD 6.2), 요약 중 막대가 사라지면 사용자에게는 처리가 멈춘 것처럼 보인다.
// **DIARIZING 은 뺀다** (8단계 · PRD 6.3 표: "산출 불가 → 예상 소요시간만 표시").
// 전사에서 넘어온 100% 막대를 그대로 두면 "다 됐는데 안 끝났다"로 읽히고, 0% 로
// 되돌리면 진행이 후퇴한 것처럼 보인다. 그 구간에는 상태 배지(`화자 분리 중`)와
// ETA(`약 N분 남음`)만 남긴다.
const PROGRESS_BAR_STATUSES = [
  'NORMALIZING',
  'TRANSCRIBING',
  'TRANSCRIBED',
  'SUMMARIZING',
];

/** 목록에 한 줄로 보여줄 진행 상황 (PRD 6.2·6.3). */
function progressText(m) {
  if (m.status === 'QUEUED') {
    return m.queue_pos ? `대기 ${m.queue_pos}번째` : '대기 중';
  }
  if (m.status === 'SUMMARIZING' && m.chunk_total) {
    return `청크 ${m.chunk_done ?? 0}/${m.chunk_total}`;
  }
  if (PROGRESS_BAR_STATUSES.includes(m.status)) {
    // TRANSCRIBED 는 전사 진행률 100% 이며 곧 요약(청크 k/m)으로 이어진다.
    return `${m.progress_pct ?? 0}%`;
  }
  return '';
}

function etaText(sec) {
  if (!sec || sec <= 0) return '';
  const min = Math.round(sec / 60);
  return min >= 1 ? `약 ${min}분 남음` : '1분 미만';
}

function formatDateTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function formatEpoch(ms) {
  if (!ms) return '';
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function formatBytes(bytes) {
  if (!bytes) return '0MB';
  const mb = bytes / (1024 * 1024);
  return mb >= 1 ? `${mb.toFixed(1)}MB` : `${Math.max(1, Math.round(bytes / 1024))}KB`;
}

/**
 * 자동 종료 안내에 쓸 상한(분). 연장했으면 늘어난 상한이 그대로 나온다.
 * `limitMs` 가 없는 옛 경로(예외 분기)에서는 기본 상한으로 떨어진다.
 */
function autoStopMinutes(stopped) {
  const ms = stopped?.limitMs;
  return Number.isFinite(ms) && ms > 0 ? Math.round(ms / 60000) : MAX_RECORD_MINUTES;
}

// 한 페이지 크기 (keyset 페이지네이션 — PRD 12장 `GET /api/meetings?limit&cursor`).
const PAGE_SIZE = 20;

// 탭 제목 (PRD 6.1). 회의 중에는 탭이 뒤에 있으므로 제목이 유일하게 보이는 경고다.
const BASE_TITLE = '회의록';
const WARN_TITLE = `⏱ ${WARN_BEFORE_MINUTES}분 후 종료`;

export default function Home() {
  const [meetings, setMeetings] = useState([]);
  const [loaded, setLoaded] = useState(false);
  const [listError, setListError] = useState('');
  // 다음 페이지 커서. null 이면 마지막 페이지다.
  const [nextCursor, setNextCursor] = useState(null);
  const [loadingMore, setLoadingMore] = useState(false);
  // "더 보기"를 한 번이라도 눌렀는가. 5초 폴링이 목록을 첫 페이지로 되돌려
  // **더 보기가 5초마다 접히는** 것을 막기 위한 구분이다.
  const pagedRef = useRef(false);

  const [file, setFile] = useState(null);
  const [title, setTitle] = useState('');
  const [uploading, setUploading] = useState(false);
  const [uploadPct, setUploadPct] = useState(0);
  const [formError, setFormError] = useState('');
  const fileInputRef = useRef(null);

  // 태그 draft (PRD 10.3) — 분석 전에 미리 지정하는 값. `{카테고리명: [값…]}` 로 들고
  // 있다가 업로드 multipart 에 함께 보낸다. 고아 레코드를 만들지 않는 가장 단순한 방식이다.
  const [tagMaster, setTagMaster] = useState([]);
  const [draft, setDraft] = useState({});

  // ── 녹음 (6단계) ─────────────────────────────────────────────────────────
  const [recSupported, setRecSupported] = useState(true);
  const [rec, setRec] = useState({ state: REC_IDLE, remainingMs: 0, elapsedMs: 0 });
  const [recMessage, setRecMessage] = useState('');
  const [recovery, setRecovery] = useState([]);
  const [recoverBusy, setRecoverBusy] = useState(null);
  const recorderRef = useRef(null);
  const extendBtnRef = useRef(null);
  // 상한(120분) 자동 종료 뒤 "이어서 시작" 배너 (PRD 6.1).
  // 레코더의 `reachedMax` 는 업로드 후 `reset()` 에서 지워지므로 그것만으로는 배너가
  // 업로드와 동시에 사라진다. 화면 쪽에 한 번 더 붙잡아 둔다.
  const [resumePrompt, setResumePrompt] = useState(false);
  /**
   * 이미 마무리(업로드)에 들어간 세션 id. **이중 업로드 자물쇠**다.
   *
   * 자동 종료와 '종료하고 업로드' 버튼은 같은 세션에 동시에 도달할 수 있다 — 경고
   * 오버레이에서 사용자가 버튼을 누르는 순간 상한이 지나면 두 경로가 모두 살아난다.
   * `recorder.stop()` 은 두 호출 모두에 같은 결과를 돌려주므로 막는 자리는 여기다.
   */
  const finalizedRef = useRef(new Set());
  // 자동 종료 콜백은 레코더 **생성 시점**에 한 번만 등록된다. 그때의 클로저는 제목·태그가
  // 비어 있던 첫 렌더의 값을 붙잡고 있으므로, 렌더마다 갱신되는 ref 를 한 번 더 거친다.
  const autoStopRef = useRef(null);

  /**
   * **첫 페이지만** 다시 읽는다 (초기 로드 + 5초 폴링).
   *
   * 이미 "더 보기"로 뒤 페이지를 펼쳐 두었다면 그 뒤쪽은 건드리지 않고 앞부분만
   * 갈아 끼운다. 통째로 교체하면 폴링이 5초마다 목록을 접어 버린다.
   */
  const refresh = useCallback(async () => {
    try {
      const page = await listMeetings({ limit: PAGE_SIZE });
      const fresh = page.items || [];
      if (!pagedRef.current) {
        setMeetings(fresh);
        setNextCursor(page.next_cursor ?? null);
      } else {
        const oldest = fresh.length ? fresh[fresh.length - 1].id : null;
        setMeetings((prev) => [
          ...fresh,
          ...(oldest === null ? prev : prev.filter((m) => m.id < oldest)),
        ]);
      }
      setListError('');
    } catch (err) {
      setListError(err.message);
    } finally {
      setLoaded(true);
    }
  }, []);

  /** 다음 페이지를 이어 붙인다. 커서는 마지막으로 받은 행의 id 다(keyset). */
  const loadMore = useCallback(async () => {
    if (nextCursor == null || loadingMore) return;
    setLoadingMore(true);
    try {
      const page = await listMeetings({ limit: PAGE_SIZE, cursor: nextCursor });
      pagedRef.current = true;
      setMeetings((prev) => {
        const seen = new Set(prev.map((m) => m.id));
        return [...prev, ...(page.items || []).filter((m) => !seen.has(m.id))];
      });
      setNextCursor(page.next_cursor ?? null);
      setListError('');
    } catch (err) {
      setListError(err.message);
    } finally {
      setLoadingMore(false);
    }
  }, [nextCursor, loadingMore]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  // 태그 마스터는 한 번만 읽는다. 고르는 화면이므로 비활성 항목은 숨긴다.
  // 실패해도 업로드는 막지 않는다 — 태그는 분석 후 상세에서도 지정할 수 있다(PRD 10.3).
  useEffect(() => {
    listTagCategories({ includeInactive: false })
      .then((data) => setTagMaster(data || []))
      .catch(() => setTagMaster([]));
  }, []);

  function toggleDraft(category, value) {
    setDraft((prev) => {
      const current = prev[category.name] || [];
      if (current.includes(value)) {
        return { ...prev, [category.name]: current.filter((v) => v !== value) };
      }
      // 단일 선택 카테고리는 마지막에 고른 것 하나만 남긴다 (PRD 10.2 kind).
      return { ...prev, [category.name]: category.kind === 'single' ? [value] : [...current, value] };
    });
  }

  const draftPayload = useCallback(() => {
    const out = [];
    Object.entries(draft).forEach(([category, values]) => {
      (values || []).forEach((value) => out.push({ category, value }));
    });
    return out;
  }, [draft]);

  // 처리 중인 회의가 하나라도 있을 때만 5초 폴링한다.
  // 전부 DONE/FAILED 면 폴링을 멈춘다 (PRD 6.3) — 아무도 안 보는 화면이 DB 를 때리지 않게.
  const hasActive = meetings.some((m) => isActive(m.status));
  useEffect(() => {
    if (!hasActive) return undefined;
    const timer = setInterval(refresh, LIST_POLL_MS);
    return () => clearInterval(timer);
  }, [hasActive, refresh]);

  /** 업로드 한 곳. 녹음·파일·복구가 모두 이 함수를 지난다(경로를 늘리지 않는다). */
  const upload = useCallback(
    async ({ file: target, title: withTitle, tags }) => {
      setUploading(true);
      setUploadPct(0);
      try {
        await uploadMeeting({
          file: target,
          title: withTitle,
          tagsDraft: tags,
          onProgress: setUploadPct,
        });
        await refresh();
        return true;
      } finally {
        setUploading(false);
      }
    },
    [refresh]
  );

  // ── 녹음 배선 ────────────────────────────────────────────────────────────

  useEffect(() => {
    setRecSupported(isRecordingSupported());
    // 복구 배너 (PRD 3장). 지난 방문에서 살아남은 조각이 있으면 여기서 드러난다.
    listRecoverable()
      .then((rows) => setRecovery(rows))
      .catch(() => setRecovery([]));
  }, []);

  // 녹음 중 탭 제목 (PRD 6.1). 경고 시점부터 `⏱ 5분 후 종료`.
  useEffect(() => {
    if (typeof document === 'undefined') return undefined;
    document.title = rec.warning ? WARN_TITLE : BASE_TITLE;
    return () => {
      document.title = BASE_TITLE;
    };
  }, [rec.warning]);

  // 경고 오버레이의 기본 포커스를 '연장'에 둔다 — **Enter 만으로 연장**(PRD 6.1).
  // 회의 중 조작을 최소화하는 것이 이 요구사항의 목적이다.
  useEffect(() => {
    if (rec.warning && extendBtnRef.current) extendBtnRef.current.focus();
  }, [rec.warning, rec.canExtend]);

  // 포커스가 어딘가로 빠져나갔을 때의 안전망. 버튼이 포커스를 쥐고 있으면 **손대지
  // 않는다** — 버튼은 Enter 를 스스로 click 으로 바꾸므로, 여기서 또 처리하면 한 번의
  // Enter 가 연장을 두 번 소비하거나 '지금 종료'와 연장이 함께 실행된다.
  useEffect(() => {
    if (!rec.warning || typeof document === 'undefined') return undefined;
    const onKeyDown = (event) => {
      if (event.key !== 'Enter') return;
      if (document.activeElement && document.activeElement.tagName === 'BUTTON') return;
      event.preventDefault();
      if (rec.canExtend) recorderRef.current?.extend();
      else recorderRef.current?.dismissWarning();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [rec.warning, rec.canExtend]);

  // 녹음 중 제목·태그를 세션에 적어 둔다 — 탭이 죽어도 복구 업로드가 draft 를 살린다.
  useEffect(() => {
    if (rec.state !== REC_RECORDING || !recorderRef.current) return undefined;
    const timer = setTimeout(() => {
      recorderRef.current?.saveDraft({ title, tags: draftPayload() }).catch(() => {});
    }, 500);
    return () => clearTimeout(timer);
  }, [rec.state, title, draftPayload]);

  function ensureRecorder() {
    if (!recorderRef.current) {
      recorderRef.current = createRecorder({
        onChange: setRec,
        // 상한 도달 자동 종료. 클릭이 없는 유일한 종료 경로이므로 여기서 업로드로
        // 잇지 않으면 60분·120분 녹음이 화면에서 조용히 사라진다(PRD 6.1).
        onAutoStop: (stopped) => {
          autoStopRef.current?.(stopped);
        },
      });
    }
    return recorderRef.current;
  }

  async function startRecording() {
    setRecMessage('');
    setFormError('');
    setResumePrompt(false);
    const recorder = ensureRecorder();
    await recorder.start({ draft: { title, tags: draftPayload() } });
  }

  /**
   * 종료 이후의 공통 경로 — **즉시 업로드** (PRD 6.1).
   *
   * 수동('종료하고 업로드' 버튼)과 자동(상한 도달)이 같은 코드를 지난다. 두 경로가
   * 갈라지면 자동 종료만 조용히 업로드를 빠뜨리는 일이 다시 생긴다.
   *
   * 업로드가 성공해야 IndexedDB 조각을 지운다. 실패하면 세션이 남아 복구 배너로 다시
   * 올릴 수 있다 — 여기서 지우면 녹음이 사라진다.
   */
  async function finishAndUpload(stopped, { auto = false } = {}) {
    const recorder = recorderRef.current;
    if (!recorder || !stopped || !stopped.sessionId) return;
    // 같은 세션을 두 번 올리지 않는다. 먼저 도착한 쪽이 표시하고, 뒤에 온 쪽은 돌아간다.
    if (finalizedRef.current.has(stopped.sessionId)) return;
    finalizedRef.current.add(stopped.sessionId);

    setRecMessage('');
    // 상한 도달은 업로드 성패와 무관하게 "이어서 시작" 배너를 남긴다(PRD 6.1).
    if (stopped.reachedMax) setResumePrompt(true);

    const tags = draftPayload();
    try {
      const saved = await loadRecording(stopped.sessionId);
      if (!saved) {
        setRecMessage('녹음된 오디오가 없습니다. 마이크 입력을 확인해 주세요.');
        await discardSession(stopped.sessionId).catch(() => {});
        recorder.reset();
        return;
      }
      await upload({ file: saved.file, title, tags });
      await discardSession(stopped.sessionId).catch(() => {});
      setTitle('');
      setDraft({});
      setRecMessage(
        auto
          ? `${autoStopMinutes(stopped)}분 상한에 도달해 자동으로 종료하고 업로드했습니다.`
          : '녹음을 업로드했습니다.'
      );
      recorder.reset();
    } catch (err) {
      // 업로드 실패. 조각은 그대로 남겨 두고 복구 배너로 보낸다(PRD 3장).
      setRecMessage(
        auto
          ? `${autoStopMinutes(stopped)}분 상한에 도달해 자동 종료했지만 업로드에 실패했습니다: ${err.message} 아래 복구 목록에서 다시 올릴 수 있습니다.`
          : `업로드에 실패했습니다: ${err.message} 아래 복구 목록에서 다시 올릴 수 있습니다.`
      );
      recorder.reset();
    } finally {
      await listRecoverable()
        .then(setRecovery)
        .catch(() => {});
    }
  }

  // 자동 종료 콜백을 **최신 렌더의 클로저**로 갈아 끼운다(제목·태그가 낡지 않도록).
  useEffect(() => {
    autoStopRef.current = (stopped) => {
      // 콜백 호출자(레코더의 tick)는 이 promise 를 기다리지 않는다 — 여기서 받지 않으면
      // 예기치 못한 실패가 unhandled rejection 으로 새어 나간다.
      finishAndUpload(stopped, { auto: true }).catch((err) => {
        setRecMessage(
          `자동 종료 후 업로드 처리에 실패했습니다: ${err?.message || err} 아래 복구 목록에서 다시 올릴 수 있습니다.`
        );
      });
    };
  });

  /** 버튼으로 끝낼 때. 종료를 기다린 뒤 위 공통 경로로 넘긴다. */
  async function stopAndUpload() {
    const recorder = recorderRef.current;
    if (!recorder) return;
    const stopped = await recorder.stop();
    if (!stopped) return;
    await finishAndUpload(stopped, { auto: false });
  }

  /** 복구 배너에서 다시 업로드. 세션에 적어 둔 draft(제목·태그)를 그대로 쓴다. */
  async function uploadRecovered(session) {
    setRecoverBusy(session.id);
    setRecMessage('');
    try {
      const saved = await loadRecording(session.id);
      if (!saved) {
        await discardSession(session.id);
        setRecMessage('조각이 남아 있지 않아 목록에서 지웠습니다.');
        return;
      }
      await upload({
        file: saved.file,
        title: saved.draft?.title || '',
        tags: saved.draft?.tags || [],
      });
      await discardSession(session.id);
      setRecMessage('복구한 녹음을 업로드했습니다.');
    } catch (err) {
      setRecMessage(`복구 업로드에 실패했습니다: ${err.message}`);
    } finally {
      setRecoverBusy(null);
      await listRecoverable()
        .then(setRecovery)
        .catch(() => {});
    }
  }

  async function dropRecovered(session) {
    setRecoverBusy(session.id);
    try {
      await discardSession(session.id);
    } finally {
      setRecoverBusy(null);
      await listRecoverable()
        .then(setRecovery)
        .catch(() => {});
    }
  }

  async function onSubmit(event) {
    event.preventDefault();
    setFormError('');
    if (!file) {
      setFormError('오디오 파일을 선택하세요.');
      return;
    }

    try {
      await upload({ file, title, tags: draftPayload() });
      setFile(null);
      setTitle('');
      setDraft({});
      if (fileInputRef.current) fileInputRef.current.value = '';
    } catch (err) {
      setFormError(err.message);
    }
  }

  const recording = rec.state === REC_RECORDING || rec.state === REC_STOPPING;
  const busy = uploading || recording || rec.state === REC_STARTING;

  return (
    <>
      {/* 복구 배너 (PRD 3장). 탭 크래시·오조작·업로드 실패 뒤에도 녹음을 살린다. */}
      {recovery.length ? (
        <section className="card rec-recovery" aria-labelledby="recovery-heading">
          <h2 id="recovery-heading" className="card-title">
            저장된 녹음 {recovery.length}건이 아직 업로드되지 않았습니다
          </h2>
          <ul className="rec-recovery-list">
            {recovery.map((session) => (
              <li key={session.id}>
                <span>
                  {formatEpoch(session.startedAt)} · {formatClock(session.durationMs)} ·{' '}
                  {formatBytes(session.bytes)}
                  {session.draft?.title ? ` · ${session.draft.title}` : ''}
                </span>
                {/* **녹음 중에도 잠그지 않는다** (7단계 이월 · 6단계 spec 지적).
                    예전에는 `busy`(= uploading || recording || starting)로 막아
                    녹음 중 최대 120분간 복구 조작이 불가능했다. 파일 업로드를 막는
                    것은 타당하지만(아래 폼과 draft 를 공유하는 배타적 활동), 복구는
                    이미 저장된 다른 세션을 올리는 **녹음과 무관한 조작**이다.
                    업로드 중(`uploading`)만 막는다 — 동시 업로드는 진행률 표시가
                    하나뿐이라 어느 것의 진행인지 알 수 없게 된다. */}
                <span className="tag-option-actions">
                  <button
                    type="button"
                    className="btn-mini"
                    disabled={uploading || recoverBusy === session.id}
                    onClick={() => uploadRecovered(session)}
                  >
                    {recoverBusy === session.id ? '올리는 중…' : '업로드'}
                  </button>
                  <button
                    type="button"
                    className="btn-mini btn-danger"
                    disabled={uploading || recoverBusy === session.id}
                    onClick={() => dropRecovered(session)}
                  >
                    삭제
                  </button>
                </span>
              </li>
            ))}
          </ul>
          <p className="hint">
            브라우저에만 저장된 녹음입니다. 업로드하면 서버에서 전사·요약이 시작되고, 삭제하면
            되돌릴 수 없습니다.
          </p>
        </section>
      ) : null}

      {/* 녹음 (PRD 6.1 · D12) */}
      <section className="card" aria-labelledby="record-heading">
        <h2 id="record-heading" className="card-title">
          녹음
        </h2>

        {!recSupported ? (
          <p className="msg-warn">
            이 브라우저에서는 녹음을 쓸 수 없습니다. 마이크 권한은 HTTPS 접속에서만 열리므로
            CA 인증서를 설치한 뒤 <code>https://…:5150</code> 으로 접속해 주세요. 그동안에는
            아래 파일 업로드를 쓰면 됩니다.
          </p>
        ) : (
          <>
            {/* 종료 버튼을 **업로드 중이라고 잠그지 않는다** (8단계 이월 — 7단계 spec).
                녹음 중에 `uploading` 이 켜지는 경로는 **복구 배너의 업로드** 하나뿐이다
                (파일 업로드 폼은 `busy` 로 이미 막혀 있다). 7단계가 복구 버튼의 잠금을
                풀면서 생긴 새 조합인데, 그 대가로 **녹음을 끝낼 수 없는 상태**가 생겼다 —
                남의 업로드 때문에 내 회의를 못 끝내는 것은 어떤 진행률 표시 혼동보다
                나쁘다. 자동 종료 경로에는 애초에 이 잠금이 없어 비대칭이기도 했다. */}
            <div className="rec-row">
              {recording ? (
                <button
                  type="button"
                  className="btn-rec is-on"
                  disabled={rec.state === REC_STOPPING}
                  onClick={stopAndUpload}
                >
                  {rec.state === REC_STOPPING ? '마무리 중…' : '■ 종료하고 업로드'}
                </button>
              ) : (
                <button
                  type="button"
                  className="btn-rec"
                  disabled={busy || rec.state === REC_STARTING}
                  onClick={startRecording}
                >
                  {rec.state === REC_STARTING ? '마이크 여는 중…' : '● 녹음 시작'}
                </button>
              )}

              {recording ? (
                <span className="rec-clock" role="timer" aria-live="off">
                  <strong>{formatClock(rec.remainingMs)}</strong> 남음
                  <span className="rec-elapsed">{formatClock(rec.elapsedMs)} 녹음 중</span>
                </span>
              ) : null}

              {recording && rec.canExtend ? (
                <button type="button" className="btn-mini" onClick={() => recorderRef.current?.extend()}>
                  +{MAX_RECORD_MINUTES}분 연장
                </button>
              ) : null}
            </div>

            {!recording ? (
              <p className="hint">
                최대 {MAX_RECORD_MINUTES}분에 자동 종료되고 즉시 업로드됩니다.{' '}
                종료 {WARN_BEFORE_MINUTES}분 전에 경고가 뜨며 {MAX_EXTENSIONS}회 연장할 수 있습니다
                (최대 {MAX_RECORD_MINUTES * (MAX_EXTENSIONS + 1)}분). 녹음은 5초마다
                브라우저에 저장되어 탭이 닫혀도 복구할 수 있습니다.
              </p>
            ) : null}

            {/* 상한 소진 후 자동 종료 — 이어서 녹음하려면 **별개 회의**로 시작한다(PRD 6.1).
                `resumePrompt` 를 함께 보는 이유: 업로드가 끝나면 `reset()` 이 레코더의
                `reachedMax` 를 지우므로, 그것만 보면 배너가 업로드와 동시에 사라진다. */}
            {(rec.reachedMax || resumePrompt) && !recording ? (
              <p className="msg-warn">
                {MAX_RECORD_MINUTES * (MAX_EXTENSIONS + 1)}분 상한에 도달했습니다. 새 녹음을
                이어서 시작할까요? 별개 회의로 기록됩니다.{' '}
                <button type="button" className="btn-mini" disabled={busy} onClick={startRecording}>
                  새 녹음 시작
                </button>
              </p>
            ) : null}

            {rec.error ? <p className="msg-error">{rec.error}</p> : null}
            {recMessage ? <p className="hint">{recMessage}</p> : null}
            {uploading ? (
              <div
                className="progress"
                role="progressbar"
                aria-valuenow={uploadPct}
                aria-valuemin={0}
                aria-valuemax={100}
              >
                <span style={{ width: `${uploadPct}%` }} />
              </div>
            ) : null}
          </>
        )}
      </section>

      {/* 회의 정보 — 녹음·파일 업로드가 공유하는 draft (PRD 10.3).
          녹음 전/녹음 중 자유롭게 편집할 수 있고, 업로드 multipart 에 함께 실린다. */}
      <section className="card" aria-labelledby="draft-heading">
        <h2 id="draft-heading" className="card-title">
          회의 정보
        </h2>

        <div className="field">
          <label htmlFor="meeting-title">제목</label>
          <input
            id="meeting-title"
            type="text"
            value={title}
            placeholder="비우면 날짜 + 회의 유형으로 자동 생성됩니다"
            disabled={uploading}
            onChange={(e) => setTitle(e.target.value)}
          />
        </div>

        {/* 태그 draft (PRD 10.3). 항목이 등록된 카테고리만 보여 준다 — 비어 있는
            카테고리(참석자·제품 등 첫 사용 시)까지 그리면 고를 것 없는 줄만 늘어난다. */}
        {tagMaster.some((c) => c.options && c.options.length) ? (
          <div className="field">
            <label>태그</label>
            {tagMaster
              .filter((category) => category.options && category.options.length)
              .map((category) => (
                <div key={category.id} className="tag-edit-group">
                  <p className="tag-edit-label">{category.name}</p>
                  <div className="chip-row">
                    {category.options.map((option) => {
                      const on = (draft[category.name] || []).includes(option.value);
                      return (
                        <button
                          key={option.id}
                          type="button"
                          className={`chip chip-button${on ? ' is-on' : ''}`}
                          aria-pressed={on}
                          disabled={uploading}
                          onClick={() => toggleDraft(category, option.value)}
                        >
                          {option.value}
                        </button>
                      );
                    })}
                  </div>
                </div>
              ))}
            <p className="hint">
              여기서 고른 값은 사람이 지정한 태그로 저장되어 자동 태깅이 덮어쓰지 않습니다.
            </p>
          </div>
        ) : (
          <p className="hint">
            <Link href="/settings/tags">태그 관리</Link>에서 항목을 등록하면 업로드 전에
            태그를 지정할 수 있습니다.
          </p>
        )}
      </section>

      <section className="card" aria-labelledby="upload-heading">
        <h2 id="upload-heading" className="card-title">
          오디오 업로드
        </h2>
        <form onSubmit={onSubmit}>
          <div className="field">
            <label htmlFor="audio-file">오디오 파일</label>
            <input
              id="audio-file"
              ref={fileInputRef}
              type="file"
              accept="audio/*,video/*"
              disabled={uploading}
              onChange={(e) => {
                setFile(e.target.files?.[0] || null);
                setFormError('');
              }}
            />
            <p className="hint">최대 300MB · 최대 125분</p>
            {/* 녹음 중 파일 업로드를 막는다. 위 "회의 정보"는 두 경로가 공유하는
                draft 인데, 업로드가 성공하면 그 값을 비우므로 녹음의 제목·태그까지
                함께 사라진다. 순서를 지키게 하는 편이 안전하다. */}
            {recording ? (
              <p className="hint">녹음 중에는 파일 업로드를 쓸 수 없습니다. 녹음을 먼저 끝내 주세요.</p>
            ) : null}
          </div>

          <div className="actions">
            <button type="submit" className="btn-primary" disabled={busy || !file}>
              {uploading ? `업로드 중 ${uploadPct}%` : '업로드'}
            </button>
          </div>

          {uploading ? (
            <div className="progress" role="progressbar" aria-valuenow={uploadPct} aria-valuemin={0} aria-valuemax={100}>
              <span style={{ width: `${uploadPct}%` }} />
            </div>
          ) : null}

          {formError ? <p className="msg-error">{formError}</p> : null}
        </form>
      </section>

      <section aria-labelledby="list-heading">
        <h2 id="list-heading" className="card-title">
          회의 목록
        </h2>

        {listError ? <p className="msg-error">{listError}</p> : null}

        {loaded && meetings.length === 0 && !listError ? (
          <p className="muted">아직 회의가 없습니다.</p>
        ) : null}

        <ul className="meeting-list">
          {meetings.map((m) => (
            <li key={m.id} className="meeting-row">
              <div className="meeting-main">
                {/* 상세 화면(4단계)으로 이동. 처리 중에도 열린다 — 요약이 붙을 자리가
                    비어 있을 뿐이고, 상세에서 2초 폴링으로 진행 상황을 본다(PRD 6.3). */}
                <Link href={`/meetings/${m.id}`} className="meeting-title">
                  {m.title || `회의 #${m.id}`}
                </Link>
                <span className="meeting-meta">{formatDateTime(m.created_at)}</span>
              </div>
              <div className="meeting-state">
                <span className={`badge badge-${badgeKind(m.status)}`}>
                  {STATUS_LABEL[m.status] || m.status}
                </span>
                {/* 전사가 비어 정상 종료한 회의 (7단계 이월).
                    `DONE` 인데 청크가 0개라는 것은 요약할 발화가 없었다는 뜻이다
                    (worker/tasks.py `EMPTY_TRANSCRIPT_SUMMARY`). 배지가 없으면
                    목록에서 정상 요약과 구별되지 않아, 사용자는 마이크가 꺼져 있던
                    회의를 회의록이 있는 회의로 착각한다. */}
                {m.status === 'DONE' && m.chunk_total === 0 ? (
                  <span className="badge badge-empty" title="녹음에 말소리가 없어 요약할 내용이 없습니다">
                    전사 없음
                  </span>
                ) : null}
                {m.reviewed ? <span className="badge badge-reviewed">확인</span> : null}
                {/* 오디오 잔여일 (PRD 16장 "목록·상세에 오디오 잔여일 배지"). */}
                {audioBadge(m) ? (
                  <span className={`badge badge-audio-${audioBadge(m).tone}`}>{audioBadge(m).text}</span>
                ) : null}
                {progressText(m) ? <span className="meeting-progress">{progressText(m)}</span> : null}
                {etaText(m.eta_sec) ? <span className="meeting-meta">{etaText(m.eta_sec)}</span> : null}
              </div>
              {PROGRESS_BAR_STATUSES.includes(m.status) ? (
                <div
                  className="progress progress-row"
                  role="progressbar"
                  aria-valuenow={m.progress_pct ?? 0}
                  aria-valuemin={0}
                  aria-valuemax={100}
                >
                  <span style={{ width: `${m.progress_pct ?? 0}%` }} />
                </div>
              ) : null}
              {/* 태그 (PRD 12장 "목록 … 태그 포함"). 목록은 읽기 전용이며 제안
                  (suggested)은 점선으로 구분만 한다 — 승인·거절은 상세에서 한다. */}
              {m.tags && m.tags.length ? (
                <div className="chip-row meeting-tags">
                  {m.tags.map((tag) => (
                    <span
                      key={tag.option_id}
                      className={`chip chip-sm${tag.status === 'suggested' ? ' is-suggested' : ''}`}
                      title={`${tag.category}${tag.status === 'suggested' ? ' (제안)' : ''}`}
                    >
                      {tag.value}
                    </span>
                  ))}
                </div>
              ) : null}
              {m.status === 'FAILED' && m.error ? <p className="msg-error">{m.error}</p> : null}
            </li>
          ))}
        </ul>

        {/* keyset 페이지네이션. 이것이 없으면 21번째 회의부터 화면에서 접근할 수
            없다 — API 는 커서를 주는데 화면이 쓰지 않았다. */}
        {nextCursor != null ? (
          <div className="actions">
            <button type="button" className="btn-mini" disabled={loadingMore} onClick={loadMore}>
              {loadingMore ? '불러오는 중…' : '더 보기'}
            </button>
          </div>
        ) : null}
      </section>

      {/* 55분 경고 — 전체 화면 오버레이 (PRD 6.1).
          **기본 포커스가 '연장'이라 Enter 만으로 연장된다.** 포커스가 빠져나간 경우는
          위 document keydown 안전망이 받는다. */}
      {rec.warning ? (
        <div
          className="rec-overlay"
          role="alertdialog"
          aria-modal="true"
          aria-labelledby="rec-warn-title"
        >
          <div className="rec-overlay-box">
            <h2 id="rec-warn-title" className="rec-overlay-title">
              {WARN_BEFORE_MINUTES}분 후 녹음이 자동 종료됩니다
            </h2>
            <p className="rec-overlay-clock">{formatClock(rec.remainingMs)}</p>
            <div className="actions">
              {rec.canExtend ? (
                <button
                  type="button"
                  ref={extendBtnRef}
                  className="btn-primary"
                  onClick={() => recorderRef.current?.extend()}
                >
                  Enter — {MAX_RECORD_MINUTES}분 연장
                </button>
              ) : (
                <button
                  type="button"
                  ref={extendBtnRef}
                  className="btn-primary"
                  onClick={() => recorderRef.current?.dismissWarning()}
                >
                  Enter — 확인 (연장 소진)
                </button>
              )}
              <button type="button" className="btn-mini" onClick={stopAndUpload}>
                지금 종료하고 업로드
              </button>
            </div>
            <p className="hint">
              {rec.canExtend
                ? `연장은 ${MAX_EXTENSIONS}회까지이며 상한은 ${MAX_RECORD_MINUTES * (MAX_EXTENSIONS + 1)}분입니다.`
                : '연장을 모두 사용했습니다. 상한에 도달하면 자동으로 종료·업로드됩니다.'}
            </p>
          </div>
        </div>
      ) : null}
    </>
  );
}
