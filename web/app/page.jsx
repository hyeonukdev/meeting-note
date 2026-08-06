'use client';

// 파일 업로드 + 목록 + 상태 폴링 (2단계) + 상세 링크 (4단계) + 태그 draft·칩 (5단계).
// 녹음 버튼(MediaRecorder + IndexedDB + 60분 자동 종료)은 6단계에서 업로드 카드 위에 붙는다.

import Link from 'next/link';
import { useCallback, useEffect, useRef, useState } from 'react';

import {
  LIST_POLL_MS,
  STATUS_LABEL,
  isActive,
  listMeetings,
  listTagCategories,
  uploadMeeting,
} from '../lib/api';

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
const PROGRESS_BAR_STATUSES = [
  'NORMALIZING',
  'TRANSCRIBING',
  'DIARIZING',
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

// 한 페이지 크기 (keyset 페이지네이션 — PRD 12장 `GET /api/meetings?limit&cursor`).
const PAGE_SIZE = 20;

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

  function draftPayload() {
    const out = [];
    Object.entries(draft).forEach(([category, values]) => {
      (values || []).forEach((value) => out.push({ category, value }));
    });
    return out;
  }

  // 처리 중인 회의가 하나라도 있을 때만 5초 폴링한다.
  // 전부 DONE/FAILED 면 폴링을 멈춘다 (PRD 6.3) — 아무도 안 보는 화면이 DB 를 때리지 않게.
  const hasActive = meetings.some((m) => isActive(m.status));
  useEffect(() => {
    if (!hasActive) return undefined;
    const timer = setInterval(refresh, LIST_POLL_MS);
    return () => clearInterval(timer);
  }, [hasActive, refresh]);

  async function onSubmit(event) {
    event.preventDefault();
    setFormError('');
    if (!file) {
      setFormError('오디오 파일을 선택하세요.');
      return;
    }

    setUploading(true);
    setUploadPct(0);
    try {
      await uploadMeeting({ file, title, tagsDraft: draftPayload(), onProgress: setUploadPct });
      setFile(null);
      setTitle('');
      setDraft({});
      if (fileInputRef.current) fileInputRef.current.value = '';
      await refresh();
    } catch (err) {
      setFormError(err.message);
    } finally {
      setUploading(false);
    }
  }

  return (
    <>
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
          </div>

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

          <div className="actions">
            <button type="submit" className="btn-primary" disabled={uploading || !file}>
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
    </>
  );
}
