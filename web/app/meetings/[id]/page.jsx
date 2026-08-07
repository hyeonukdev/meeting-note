'use client';

// 회의 상세 (4단계) — 핵심 요약 / 주요 논의 / 결정사항 / 액션아이템(담당자·기한) /
// 다음 안건 / 기억해둘 점 / 전사본. 5단계에서 **태그**가 맨 위에 붙었고,
// 7단계에서 **원본 재생 · 잔여일 배지 · 재시도 2버튼 · 확인 토글 · 삭제**가 붙었다.
//
// 두 엔드포인트를 나눠 쓴다: 본문은 `GET /api/meetings/{id}` 를 한 번, 진행 상황은
// 경량 `GET /api/meetings/{id}/status` 를 2초마다(PRD 6.3). 전사본이 수백 KB 라
// 상세 응답을 2초마다 다시 내리면 처리 중 회의 하나가 DB·네트워크를 계속 때린다.
// 상태가 DONE/FAILED 가 되는 순간 본문을 한 번 더 받고 폴링을 멈춘다.

import Link from 'next/link';
import { useParams, useRouter } from 'next/navigation';
import { useCallback, useEffect, useMemo, useState } from 'react';

import {
  DETAIL_POLL_MS,
  STATUS_LABEL,
  audioBadge,
  deleteMeeting,
  deleteMeetingAudio,
  fetchMeeting,
  fetchMeetingStatus,
  isActive,
  isTerminal,
  listTagCategories,
  meetingAudioUrl,
  putMeetingTags,
  reprocessMeeting,
  resummarizeMeeting,
  reviewMeeting,
} from '../../../lib/api';

function badgeKind(status) {
  if (status === 'DONE') return 'done';
  if (status === 'FAILED') return 'failed';
  if (status === 'QUEUED') return 'queued';
  return 'active';
}

/** 진행 상황 한 줄 (PRD 6.2·6.3). 목록 화면과 같은 규칙. */
function progressText(live) {
  if (!live) return '';
  if (live.status === 'QUEUED') {
    return live.queue_pos ? `대기 ${live.queue_pos}번째` : '대기 중';
  }
  if (live.status === 'SUMMARIZING' && live.chunk_total) {
    return `청크 ${live.chunk_done ?? 0}/${live.chunk_total}`;
  }
  // 화자분리는 **진행률을 산출할 수 없다** (PRD 6.3 표) — 예상 소요시간만 보여 준다.
  // 전사에서 온 100% 를 그대로 두면 "끝났는데 안 끝났다"로 읽힌다.
  if (live.status === 'DIARIZING') return '';
  if (live.status === 'DONE' || live.status === 'FAILED') return '';
  return `${live.progress_pct ?? 0}%`;
}

function etaText(sec) {
  if (!sec || sec <= 0) return '';
  const min = Math.round(sec / 60);
  return min >= 1 ? `약 ${min}분 남음` : '1분 미만';
}

function formatDuration(sec) {
  if (!sec || sec <= 0) return '';
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return `${m}분 ${String(s).padStart(2, '0')}초`;
}

function timestamp(sec) {
  if (sec == null) return '';
  const total = Math.floor(sec);
  const m = String(Math.floor(total / 60)).padStart(2, '0');
  const s = String(total % 60).padStart(2, '0');
  return `${m}:${s}`;
}

/**
 * `summary_md` 최소 렌더러.
 *
 * 마크다운 라이브러리를 넣지 않는다 — 의존성 하나를 위해 얻는 것이 불릿과 굵은 글씨뿐이고,
 * 요약 본문은 LLM 출력이라 HTML 을 그대로 삽입하는 경로(dangerouslySetInnerHTML)를
 * 만들지 않는 것이 안전하다. 여기서는 불릿·제목·강조 기호만 걷어내고 텍스트로 그린다.
 * 표·링크가 필요해지면 Phase 2 에서 렌더러를 넣는다.
 */
function SummaryBody({ text }) {
  const lines = String(text || '')
    .split('\n')
    .map((line) => line.trimEnd());

  const blocks = [];
  let bullets = null;

  const strip = (s) => s.replace(/\*\*/g, '').replace(/^#+\s*/, '').trim();

  lines.forEach((raw, idx) => {
    const line = raw.trim();
    const bullet = line.match(/^([-*•]|\d+[.)])\s+(.*)$/);
    if (bullet) {
      if (!bullets) {
        bullets = [];
        blocks.push({ kind: 'ul', items: bullets });
      }
      bullets.push(strip(bullet[2]));
      return;
    }
    bullets = null;
    if (!line) return;
    blocks.push({ kind: 'p', text: strip(line), key: idx });
  });

  if (!blocks.length) return <p className="muted">요약 내용이 없습니다.</p>;

  return (
    <div className="summary-body">
      {blocks.map((block, i) =>
        block.kind === 'ul' ? (
          <ul key={`ul-${i}`}>
            {block.items.map((item, j) => (
              <li key={j}>{item}</li>
            ))}
          </ul>
        ) : (
          <p key={`p-${i}`}>{block.text}</p>
        ),
      )}
    </div>
  );
}

/**
 * 태그 섹션 (5단계 · PRD 10.2).
 *
 * 표시 규칙 두 가지가 사양이다.
 *   - `suggested`(마스터에 없던 신규 값) → **점선 테두리** + 승인/거절 버튼
 *   - `source='human'` → 사람이 손댄 태그. 재처리해도 유지된다는 뜻이라 배지로 알린다
 *
 * 저장은 `PUT /api/meetings/{id}/tags` 하나이고 **주는 목록이 곧 최종 집합**이다.
 * 항목마다 status 를 실어 보내므로 제안 하나를 승인해도 **나머지 제안은 그대로 제안으로
 * 남는다** — 그러지 않으면 승인 한 번에 판단하지 않은 제안까지 확정되어 버린다.
 *
 * 편집기도 같은 성질을 지켜야 한다. 예전에는 `draft` 를 **현재 태그 전부**로 채우고
 * 저장 시 전부 `confirmed` 로 보냈다. 그러면 태그 하나를 추가하려고 편집기를 연 것만으로
 * 판단하지 않은 제안이 전부 승인되고, 제안 항목은 비활성이라 편집기 목록에 칩조차
 * 없어서 **사용자는 자기가 무엇을 승인했는지 볼 수 없었다.** 지금은 확정된 것만 draft 에
 * 넣고, 손대지 않은 제안은 원래 상태 그대로 다시 실어 보낸다.
 */
function TagSection({ tags, onSave, saving, error }) {
  const [editing, setEditing] = useState(false);
  const [master, setMaster] = useState(null);
  const [masterError, setMasterError] = useState('');
  const [draft, setDraft] = useState([]);

  // 편집기가 다루는 집합 = **확정된 태그만**. 제안은 아래 승인/거절 버튼의 몫이다.
  const confirmedIds = useMemo(
    () => (tags || []).filter((t) => t.status === 'confirmed').map((t) => t.option_id),
    [tags],
  );
  // 편집기에서 손대지 않은 제안(= draft 에 없는 비확정 태그). 저장할 때 **원래 상태
  // 그대로** 다시 실어 보내야 사라지지도, 승인되지도 않는다.
  const untouched = useMemo(
    () => (tags || []).filter((t) => t.status !== 'confirmed' && !draft.includes(t.option_id)),
    [tags, draft],
  );

  /** 현재 태그를 그대로 보내되 한 건만 바꾼다. `null` 이면 그 건을 뺀다(거절). */
  const withChange = useCallback(
    (optionId, status) =>
      (tags || [])
        .filter((t) => (status === null ? t.option_id !== optionId : true))
        .map((t) => ({
          option_id: t.option_id,
          status: t.option_id === optionId ? status : t.status,
        })),
    [tags],
  );

  const grouped = useMemo(() => {
    const map = new Map();
    (tags || []).forEach((tag) => {
      if (!map.has(tag.category)) map.set(tag.category, []);
      map.get(tag.category).push(tag);
    });
    return Array.from(map.entries());
  }, [tags]);

  async function openEditor() {
    setMasterError('');
    setDraft(confirmedIds);
    setEditing(true);
    if (master) return;
    try {
      // 고르는 화면이므로 비활성 항목은 숨긴다. 단 이미 붙어 있는 제안 항목은
      // 비활성이라 목록에 없다 — 그것은 아래 승인/거절 버튼으로 다룬다.
      setMaster(await listTagCategories({ includeInactive: false }));
    } catch (err) {
      setMasterError(err.message);
    }
  }

  /**
   * 같은 카테고리의 다른 항목 id 전부.
   *
   * **활성 항목 목록만으로는 부족하다.** 회의에 붙은 비활성 제안(single 카테고리)은
   * 편집기 칩으로 그려지지 않으므로 draft 에서 빠지지 않고, 저장하면 확정 2개가 되어
   * 서버가 400(하나만 지정 가능)으로 막는다. 화면에 없는 칩을 사용자가 뺄 방법이
   * 없으니 그 회의는 태그 편집이 영영 불가능해진다. 그래서 마스터 목록에 **현재 이
   * 회의에 붙어 있는 같은 카테고리 태그**를 합쳐 형제로 본다.
   */
  const siblingsOf = useCallback(
    (categoryId, masterOptionIds) =>
      new Set([
        ...masterOptionIds,
        ...(tags || []).filter((t) => t.category_id === categoryId).map((t) => t.option_id),
      ]),
    [tags],
  );

  function toggle(option, kind) {
    setDraft((prev) => {
      if (prev.includes(option.id)) return prev.filter((id) => id !== option.id);
      if (kind === 'single') {
        const siblings = option.__siblings;
        return [...prev.filter((id) => !siblings.has(id)), option.id];
      }
      return [...prev, option.id];
    });
  }

  return (
    <section className="card" aria-labelledby="sec-tags">
      <div className="tag-section-head">
        <h2 id="sec-tags" className="card-title">
          태그
        </h2>
        {editing ? null : (
          <button type="button" className="btn-mini" onClick={openEditor}>
            태그 편집
          </button>
        )}
      </div>

      {editing ? (
        <>
          {masterError ? <p className="msg-error">{masterError}</p> : null}
          {master ? (
            master.map((category) => (
              <div key={category.id} className="tag-edit-group">
                <p className="tag-edit-label">{category.name}</p>
                <div className="chip-row">
                  {category.options.length ? (
                    category.options.map((option) => {
                      const siblings = siblingsOf(
                        category.id,
                        category.options.map((o) => o.id),
                      );
                      const on = draft.includes(option.id);
                      return (
                        <button
                          key={option.id}
                          type="button"
                          className={`chip chip-button${on ? ' is-on' : ''}`}
                          aria-pressed={on}
                          onClick={() => toggle({ ...option, __siblings: siblings }, category.kind)}
                        >
                          {option.value}
                        </button>
                      );
                    })
                  ) : (
                    <span className="muted">
                      항목이 없습니다 — <Link href="/settings/tags">태그 관리</Link>에서 추가하세요.
                    </span>
                  )}
                </div>
              </div>
            ))
          ) : masterError ? null : (
            <p className="muted">태그 목록을 불러오는 중…</p>
          )}
          {untouched.length ? (
            <p className="hint">
              아직 판단하지 않은 제안 {untouched.length}건({untouched.map((t) => t.value).join(', ')})은
              그대로 제안으로 남습니다. 승인·거절은 편집을 마친 뒤 칩의 버튼으로 하세요.
            </p>
          ) : null}
          <div className="actions">
            <button
              type="button"
              className="btn-primary"
              disabled={saving}
              onClick={async () => {
                // 편집기에서 고른 것만 confirmed. 손대지 않은 제안은 **원래 상태 그대로**
                // 실어 보낸다 — 그러지 않으면 저장 한 번에 전부 승인되어 LLM 이 지어낸
                // 값이 마스터에 영구 등록된다.
                await onSave([
                  ...draft.map((option_id) => ({ option_id, status: 'confirmed' })),
                  ...untouched.map((t) => ({ option_id: t.option_id, status: t.status })),
                ]);
                setEditing(false);
              }}
            >
              {saving ? '저장 중…' : '저장'}
            </button>
            <button type="button" className="btn-mini" disabled={saving} onClick={() => setEditing(false)}>
              취소
            </button>
          </div>
        </>
      ) : grouped.length ? (
        grouped.map(([category, items]) => (
          <div key={category} className="tag-edit-group">
            <p className="tag-edit-label">{category}</p>
            <div className="chip-row">
              {items.map((tag) => (
                <span
                  key={tag.option_id}
                  className={`chip${tag.status === 'suggested' ? ' is-suggested' : ''}`}
                >
                  {tag.value}
                  {tag.source === 'human' ? <span className="chip-note">사람 지정</span> : null}
                  {tag.status === 'suggested' ? (
                    <>
                      <button
                        type="button"
                        className="btn-mini"
                        disabled={saving}
                        title="이 값을 마스터에 등록하고 이 회의의 태그로 확정합니다"
                        onClick={() => onSave(withChange(tag.option_id, 'confirmed'))}
                      >
                        승인
                      </button>
                      <button
                        type="button"
                        className="btn-mini btn-danger"
                        disabled={saving}
                        onClick={() => onSave(withChange(tag.option_id, null))}
                      >
                        거절
                      </button>
                    </>
                  ) : null}
                </span>
              ))}
            </div>
          </div>
        ))
      ) : (
        <p className="muted">태그가 없습니다.</p>
      )}

      {error ? <p className="msg-error">{error}</p> : null}
    </section>
  );
}

/**
 * 원본 오디오 재생 (7단계 · PRD 16장 수명주기).
 *
 * 기본 `<audio controls>` 하나다. 커스텀 플레이어를 만들지 않는다 — 재생·일시정지·
 * 구간 이동은 브라우저 기본 컨트롤이 이미 하고, 그 편이 키보드·스크린리더 지원까지
 * 공짜로 따라온다.
 *
 * **`src` 에 API URL 을 그대로 준다.** fetch 로 받아 Blob URL 을 만들면 120분 파일을
 * 통째로 메모리에 올리고, 무엇보다 브라우저의 Range 탐색이 사라진다. 지금처럼 두면
 * 브라우저가 `Range: bytes=…` 를 보내고 서버가 206 으로 필요한 구간만 준다.
 *
 * 오디오가 없으면 **플레이어 대신 안내 문구**다(인수기준). 없는 이유는 둘이라 문구를
 * 나눈다 — 7일 경과·수동 삭제는 사용자가 아는 사실이고, 처리 중은 기다리면 되는 일이다.
 */
function AudioSection({ detail }) {
  const badge = audioBadge(detail);
  return (
    <section className="card" aria-labelledby="sec-audio">
      <div className="tag-section-head">
        <h2 id="sec-audio" className="card-title">
          원본 오디오
        </h2>
        {badge ? <span className={`badge badge-audio-${badge.tone}`}>{badge.text}</span> : null}
      </div>

      {detail.audio_available ? (
        <>
          {/* eslint-disable-next-line jsx-a11y/media-has-caption */}
          <audio
            className="audio-player"
            controls
            preload="metadata"
            src={meetingAudioUrl(detail.id)}
          >
            이 브라우저는 오디오 재생을 지원하지 않습니다.
          </audio>
          <p className="hint">
            업로드 후 7일이 지나면 원본은 자동으로 삭제되고 회의록 본문만 남습니다.
            {detail.audio_days_left != null ? ` (${detail.audio_days_left}일 남음)` : ''}
          </p>
        </>
      ) : detail.audio_deleted_at ? (
        <p className="muted">
          원본 오디오가 삭제되었습니다(보관 기간 7일 경과 또는 수동 삭제). 회의록 본문은
          그대로 남아 있으며, 전사본이 있으면 &lsquo;요약만 재시도&rsquo;는 계속 쓸 수 있습니다.
        </p>
      ) : (
        <p className="muted">재생할 수 있는 원본 오디오가 없습니다.</p>
      )}
    </section>
  );
}

/**
 * 수명주기 조작 (7단계 · PRD D9·D11 · 12장).
 *
 * 버튼 다섯 개가 한 줄에 있고 파괴적인 것 셋은 확인을 받는다. 특히 **재시도 두 개는
 * 사람이 수정한 요약을 덮어쓸 수 있다** — 그 확인은 화면이 지어내지 않고 서버가 409 로
 * 돌려준 문구를 그대로 띄운다(보호 규칙과 안내 문구가 같은 자리에 있어야 한 쪽만
 * 낡지 않는다).
 */
function LifecycleActions({ detail, busy, message, error, onReview, onResummarize, onReprocess, onDeleteAudio, onDelete }) {
  const running = isActive(detail.status);
  return (
    <section className="card" aria-labelledby="sec-actions-bar">
      <h2 id="sec-actions-bar" className="card-title">
        회의 관리
      </h2>
      <div className="actions">
        <button
          type="button"
          className={detail.reviewed ? 'btn-mini is-on' : 'btn-mini'}
          disabled={busy}
          aria-pressed={detail.reviewed}
          onClick={onReview}
        >
          {detail.reviewed ? '☑ 확인 완료' : '☐ 확인 완료로 표시'}
        </button>

        {/* 전사본이 있으면 오디오가 사라진 뒤에도 가능하다 (PRD D11). */}
        <button
          type="button"
          className="btn-mini"
          disabled={busy || running || !detail.can_resummarize}
          title={
            detail.can_resummarize
              ? '저장된 전사본으로 요약만 다시 만듭니다 (3~5분)'
              : '전사본이 없어 쓸 수 없습니다'
          }
          onClick={onResummarize}
        >
          요약만 재시도
        </button>

        <button
          type="button"
          className="btn-mini"
          disabled={busy || running || !detail.audio_available}
          title={
            detail.audio_available
              ? '원본부터 다시 처리합니다 (전사 포함 · 45~80분)'
              : '원본 오디오가 없어 쓸 수 없습니다'
          }
          onClick={onReprocess}
        >
          전체 재처리
        </button>

        <button
          type="button"
          className="btn-mini btn-danger"
          disabled={busy || running || !detail.audio_available}
          onClick={onDeleteAudio}
        >
          오디오 삭제
        </button>

        <button
          type="button"
          className="btn-mini btn-danger"
          disabled={busy || running}
          onClick={onDelete}
        >
          회의 삭제
        </button>
      </div>

      <p className="hint">
        &lsquo;요약만 재시도&rsquo;는 전사(45~80분)를 재사용해 요약만 3~5분에 다시 만듭니다.
        &lsquo;전체 재처리&rsquo;는 원본부터 다시 돌리므로 오래 걸립니다.
        {running ? ' 처리가 끝난 뒤에 쓸 수 있습니다.' : ''}
      </p>
      {message ? <p className="hint">{message}</p> : null}
      {error ? <p className="msg-error">{error}</p> : null}
    </section>
  );
}

/** 문자열 배열 섹션 (결정사항 / 다음 안건 / 기억해둘 점). */
function ListSection({ title, items }) {
  return (
    <section className="card" aria-labelledby={`sec-${title}`}>
      <h2 id={`sec-${title}`} className="card-title">
        {title}
      </h2>
      {items && items.length ? (
        <ul className="bullet-list">
          {items.map((item, i) => (
            <li key={i}>{item}</li>
          ))}
        </ul>
      ) : (
        <p className="muted">해당 내용이 없습니다.</p>
      )}
    </section>
  );
}

export default function MeetingDetail() {
  const params = useParams();
  const router = useRouter();
  const id = params?.id;

  const [detail, setDetail] = useState(null);
  // 폴링으로 갱신되는 진행 상황. 처음에는 상세 응답에서 복사해 채운다.
  const [live, setLive] = useState(null);
  const [error, setError] = useState('');
  const [loaded, setLoaded] = useState(false);
  const [tagSaving, setTagSaving] = useState(false);
  const [tagError, setTagError] = useState('');
  // 수명주기 조작(재시도·삭제·확인 토글) 진행 중 표시. 버튼을 한꺼번에 잠근다 —
  // 삭제와 재시도가 겹치면 없는 회의에 큐잉하는 요청이 나간다.
  const [actionBusy, setActionBusy] = useState(false);
  const [actionMessage, setActionMessage] = useState('');
  const [actionError, setActionError] = useState('');
  // 404 = 이 회의가 사라졌다. 폴링을 멈추는 유일한 비종단 사유다 — 그러지 않으면
  // 삭제된 회의를 2초마다 영원히 조회하면서 화면에는 옛 상태를 계속 보여 준다.
  const [gone, setGone] = useState(false);

  const load = useCallback(async () => {
    try {
      const data = await fetchMeeting(id);
      setDetail(data);
      setLive({
        status: data.status,
        progress_pct: data.progress_pct,
        eta_sec: data.eta_sec,
        chunk_done: data.chunk_done,
        chunk_total: data.chunk_total,
        queue_pos: data.queue_pos,
        error: data.error,
      });
      setError('');
    } catch (err) {
      if (err.status === 404) setGone(true);
      setError(err.message);
    } finally {
      setLoaded(true);
    }
  }, [id]);

  useEffect(() => {
    if (id) load();
  }, [id, load]);

  /**
   * 수명주기 조작 한 곳 (7단계). 재시도·삭제·토글이 전부 이 함수를 지난다.
   *
   * **409 를 특별 취급한다.** 서버는 사람이 수정한 요약을 덮어쓰기 전에 409 + 확인
   * 문구를 돌려준다. 그 문구로 확인 창을 띄우고, 승낙하면 `force` 를 실어 한 번만
   * 다시 보낸다(무한 재시도로 번지지 않게 재귀하지 않는다).
   */
  const runAction = useCallback(
    async (fn, { confirmText, after } = {}) => {
      if (confirmText && typeof window !== 'undefined' && !window.confirm(confirmText)) return;
      setActionBusy(true);
      setActionError('');
      setActionMessage('');
      try {
        let done = false;
        try {
          await fn(false);
          done = true;
        } catch (err) {
          // 409 = 사람이 수정한 요약을 덮어쓰려 함. 서버 문구로 한 번 더 묻는다.
          if (err.status !== 409 || typeof window === 'undefined' || !window.confirm(err.message)) {
            throw err;
          }
        }
        if (!done) await fn(true);
        if (after) await after();
      } catch (err) {
        setActionError(err.message);
      } finally {
        setActionBusy(false);
      }
    },
    [],
  );

  const onReview = useCallback(
    () =>
      runAction(async () => {
        const next = await reviewMeeting(id);
        setDetail((prev) => (prev ? { ...prev, reviewed: next.reviewed } : prev));
        setActionMessage(next.reviewed ? '확인 완료로 표시했습니다.' : '확인 표시를 해제했습니다.');
      }),
    [id, runAction],
  );

  const onResummarize = useCallback(
    () =>
      runAction((force) => resummarizeMeeting(id, { force }), {
        after: async () => {
          setActionMessage('요약만 다시 만들고 있습니다. 보통 3~5분 걸립니다.');
          await load();
        },
      }),
    [id, load, runAction],
  );

  const onReprocess = useCallback(
    () =>
      runAction((force) => reprocessMeeting(id, { force }), {
        confirmText:
          '원본부터 다시 처리합니다. 전사가 포함되어 45~80분 걸릴 수 있습니다. 진행할까요?',
        after: async () => {
          setActionMessage('전체 재처리를 시작했습니다.');
          await load();
        },
      }),
    [id, load, runAction],
  );

  const onDeleteAudio = useCallback(
    () =>
      runAction(
        async () => {
          const next = await deleteMeetingAudio(id);
          setDetail((prev) => (prev ? { ...prev, ...next } : prev));
          setActionMessage('원본 오디오를 삭제했습니다. 회의록 본문은 그대로 남아 있습니다.');
        },
        {
          confirmText:
            '원본 오디오를 지웁니다. 되돌릴 수 없고, 이후에는 전체 재처리를 할 수 없습니다. 회의록 본문은 남습니다. 진행할까요?',
        },
      ),
    [id, runAction],
  );

  const onDelete = useCallback(
    () =>
      runAction(
        async () => {
          await deleteMeeting(id);
          router.push('/');
        },
        {
          confirmText:
            '이 회의를 통째로 지웁니다. 요약·전사본·오디오가 모두 사라지며 되돌릴 수 없습니다. 진행할까요?',
        },
      ),
    [id, router, runAction],
  );

  // 태그 저장은 갱신된 상세를 그대로 돌려받으므로 다시 조회하지 않는다.
  const saveTags = useCallback(
    async (tags) => {
      setTagSaving(true);
      setTagError('');
      try {
        setDetail(await putMeetingTags(id, tags));
      } catch (err) {
        setTagError(err.message);
      } finally {
        setTagSaving(false);
      }
    },
    [id],
  );

  const status = live?.status;
  const running = status ? isActive(status) : false;

  useEffect(() => {
    if (!running || gone) return undefined;
    const timer = setInterval(async () => {
      try {
        const next = await fetchMeetingStatus(id);
        setLive(next);
        // 요약까지 끝났으면 본문을 다시 받는다. 그러면 running 이 false 가 되어
        // 이 인터벌도 정리된다 (PRD 6.3 "DONE/FAILED 면 폴링 중단").
        if (isTerminal(next.status)) load();
      } catch (err) {
        // 일시적 실패로 화면을 깨뜨리지 않는다. 다음 주기에 다시 시도한다.
        // 단 404 는 다시 시도해도 살아나지 않는다 — 멈추고 사실을 알린다.
        if (err.status === 404) {
          setGone(true);
          setError('삭제된 회의입니다.');
        }
      }
    }, DETAIL_POLL_MS);
    return () => clearInterval(timer);
  }, [running, gone, id, load]);

  if (!loaded) {
    return <p className="muted">불러오는 중…</p>;
  }
  if (gone) {
    return (
      <>
        <p className="msg-error">삭제된 회의입니다.</p>
        <p>
          <Link href="/">← 목록으로</Link>
        </p>
      </>
    );
  }
  if (!detail) {
    return (
      <>
        <p className="msg-error">{error || '회의를 찾을 수 없습니다.'}</p>
        <p>
          <Link href="/">← 목록으로</Link>
        </p>
      </>
    );
  }

  const summary = detail.summary;
  const transcript = detail.transcript;
  const segments = transcript?.segments || [];

  return (
    <>
      <p className="back-link">
        <Link href="/">← 목록으로</Link>
      </p>

      <section className="card" aria-labelledby="detail-heading">
        <h2 id="detail-heading" className="detail-title">
          {detail.title || `회의 #${detail.id}`}
        </h2>
        <div className="meeting-state detail-state">
          <span className={`badge badge-${badgeKind(status)}`}>
            {STATUS_LABEL[status] || status}
          </span>
          {detail.reviewed ? <span className="badge badge-reviewed">확인 완료</span> : null}
          {/* 오디오 잔여일 (PRD 16장). 목록과 같은 문구·같은 계산을 쓴다. */}
          {audioBadge(detail) ? (
            <span className={`badge badge-audio-${audioBadge(detail).tone}`}>
              {audioBadge(detail).text}
            </span>
          ) : null}
          {progressText(live) ? (
            <span className="meeting-progress">{progressText(live)}</span>
          ) : null}
          {etaText(live?.eta_sec) ? (
            <span className="meeting-meta">{etaText(live.eta_sec)}</span>
          ) : null}
        </div>

        {/* 화자분리 구간에는 막대를 그리지 않는다 — 채울 근거가 없다(PRD 6.3).
            대신 위 줄의 `약 N분 남음`(ETA 계수 0.25)이 유일한 안내가 된다. */}
        {running && status !== 'DIARIZING' ? (
          <div
            className="progress"
            role="progressbar"
            aria-valuenow={live?.progress_pct ?? 0}
            aria-valuemin={0}
            aria-valuemax={100}
          >
            <span style={{ width: `${live?.progress_pct ?? 0}%` }} />
          </div>
        ) : null}

        <dl className="kv">
          {detail.meeting_date ? (
            <>
              <dt>회의일</dt>
              <dd>{detail.meeting_date}</dd>
            </>
          ) : null}
          {detail.duration_sec ? (
            <>
              <dt>길이</dt>
              <dd>{formatDuration(detail.duration_sec)}</dd>
            </>
          ) : null}
          {detail.proc_sec ? (
            <>
              <dt>처리 시간</dt>
              <dd>{formatDuration(detail.proc_sec)}</dd>
            </>
          ) : null}
          {detail.stt_model ? (
            <>
              <dt>전사 모델</dt>
              <dd>{detail.stt_model}</dd>
            </>
          ) : null}
          {detail.llm_model ? (
            <>
              <dt>요약 모델</dt>
              <dd>{detail.llm_model}</dd>
            </>
          ) : null}
          {/* 화자분리 (8단계). 라벨이 없을 때 그것이 **실패인지 설정인지** 알려 주는
              유일한 자리다. 실패는 PRD 6.2 에 따라 `error` 없이 통과하므로 여기서
              말하지 않으면 사용자는 기능이 꺼져 있다고 믿는다.
              `none`/`failed` 둘 다 전사본에 화자 칸이 아예 없다 — 화면상 구별되는 것은
              이 한 줄뿐이다. 라벨은 "여부"를 묻는 작업명이라 백엔드 식별자를 그대로
              쓰지 않는다(`전사 모델: large-v3` 와 달리 범주가 어긋난다). */}
          {detail.diarization_backend ? (
            <>
              <dt>화자분리</dt>
              <dd>
                {detail.diarization_backend === 'none'
                  ? '설정으로 끔'
                  : detail.diarization_backend === 'failed'
                    ? '실패 (라벨 없이 진행)'
                    : `적용함 (${detail.diarization_backend})`}
              </dd>
            </>
          ) : null}
        </dl>

        {live?.error ? <p className="msg-error">{live.error}</p> : null}
        {error ? <p className="msg-error">{error}</p> : null}
      </section>

      <AudioSection detail={detail} />

      <LifecycleActions
        detail={detail}
        busy={actionBusy}
        message={actionMessage}
        error={actionError}
        onReview={onReview}
        onResummarize={onResummarize}
        onReprocess={onReprocess}
        onDeleteAudio={onDeleteAudio}
        onDelete={onDelete}
      />

      <TagSection
        tags={detail.tags}
        onSave={saveTags}
        saving={tagSaving}
        error={tagError}
      />

      {summary ? (
        <>
          <section className="card" aria-labelledby="sec-summary">
            <h2 id="sec-summary" className="card-title">
              핵심 요약
            </h2>
            <SummaryBody text={summary.summary_md} />
            {summary.edited ? <p className="hint">사람이 수정한 요약입니다.</p> : null}
          </section>

          <section className="card" aria-labelledby="sec-discussion">
            <h2 id="sec-discussion" className="card-title">
              주요 논의
            </h2>
            {summary.discussion && summary.discussion.length ? (
              <ul className="discussion-list">
                {summary.discussion.map((item, i) => (
                  <li key={i}>
                    <p className="discussion-topic">{item.topic}</p>
                    <p className="discussion-detail">{item.detail}</p>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted">해당 내용이 없습니다.</p>
            )}
          </section>

          <ListSection title="결정 사항" items={summary.decisions} />

          <section className="card" aria-labelledby="sec-actions">
            <h2 id="sec-actions" className="card-title">
              액션 아이템
            </h2>
            {detail.action_items && detail.action_items.length ? (
              <table className="action-table">
                <thead>
                  <tr>
                    <th scope="col">할 일</th>
                    <th scope="col">담당자</th>
                    <th scope="col">기한</th>
                  </tr>
                </thead>
                <tbody>
                  {detail.action_items.map((item) => (
                    <tr key={item.id}>
                      <td>{item.content}</td>
                      {/* 담당자·기한은 전사에 근거가 없으면 비어 있다(PRD 9.4).
                          빈 칸을 추측으로 채우지 않는 것이 회의록의 신뢰다. */}
                      <td>{item.owner || <span className="muted">—</span>}</td>
                      <td>{item.due_date || <span className="muted">—</span>}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="muted">액션 아이템이 없습니다.</p>
            )}

            {/* 이름 유실 가시화 (5·7단계). 비워진 이름을 조용히 버리지 않는다 —
                그러면 사용자는 회의록에 담당자가 원래 없었다고 믿는다. 제외 사유는
                셋이다: 참석자 마스터에 없거나(5단계), 녹취록에 이름이 나오지
                않거나(6단계 최소 근거 검사), **참석자 태그가 근거를 찾지 못해
                폐기됐거나**(7단계 이월 — 제품·프로젝트는 `suggested` 로 남는데
                참석자만 로그 한 줄로 사라지고 있었다).
                첫째는 위 태그 섹션에 참석자 `suggested` 로도 올라와 승인 한 번이면
                다음 재요약부터 붙는다. 나머지 둘은 근거가 없어 제안으로 올리지
                않으므로 **여기가 유일한 노출 지점**이다. */}
            {summary.owner_dropped && summary.owner_dropped.length ? (
              <p className="msg-warn">
                이름 {summary.owner_dropped.length}건이 제외되었습니다(참석자 목록에 없거나
                녹취록에 이름이 나오지 않음):{' '}
                {summary.owner_dropped.join(', ')}. 위 태그에서 승인하거나{' '}
                <Link href="/settings/tags">태그 관리</Link>에서 참석자로 등록한 뒤{' '}
                &lsquo;요약만 재시도&rsquo;를 누르면 담당자·참석자가 채워집니다.
              </p>
            ) : null}
          </section>

          <ListSection title="다음 안건" items={summary.next_agenda} />
          <ListSection title="기억해둘 점" items={summary.project_notes} />
        </>
      ) : (
        <section className="card">
          <h2 className="card-title">요약</h2>
          <p className="muted">
            {running ? '요약이 끝나면 이 자리에 표시됩니다.' : '요약이 없습니다.'}
          </p>
        </section>
      )}

      <section className="card" aria-labelledby="sec-transcript">
        <h2 id="sec-transcript" className="card-title">
          전사본
        </h2>
        {segments.length ? (
          // 화자 라벨 (8단계 · PRD 11장 `segments.speaker`). **없을 수 있다** —
          // `DIARIZATION=none` 이거나 화자분리가 실패했으면 이 칸이 비고 시각만 남는다.
          // 라벨이 앞 줄과 같으면 다시 쓰지 않는다: 한 사람이 이어 말하는 구간에서
          // 같은 이름이 열 줄씩 반복되면 오히려 읽기 어렵다.
          <ol className="transcript">
            {segments.map((seg, i) => (
              <li key={i}>
                <span className="seg-time">{timestamp(seg.start)}</span>
                {seg.speaker ? (
                  <span
                    className={
                      i > 0 && segments[i - 1].speaker === seg.speaker
                        ? 'seg-speaker is-same'
                        : 'seg-speaker'
                    }
                  >
                    {seg.speaker}
                  </span>
                ) : null}
                <span className="seg-text">{seg.text}</span>
              </li>
            ))}
          </ol>
        ) : transcript?.full_text ? (
          <p className="transcript-plain">{transcript.full_text}</p>
        ) : (
          <p className="muted">
            {running ? '전사가 끝나면 이 자리에 표시됩니다.' : '전사본이 없습니다.'}
          </p>
        )}
      </section>
    </>
  );
}
