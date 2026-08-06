'use client';

// 파일 업로드 + 목록 + 상태 폴링 (2단계) + 상세 링크 (4단계).
// 녹음 버튼(MediaRecorder + IndexedDB + 60분 자동 종료)은 6단계에서 업로드 카드 위에 붙는다.

import Link from 'next/link';
import { useCallback, useEffect, useRef, useState } from 'react';

import { LIST_POLL_MS, STATUS_LABEL, isActive, listMeetings, uploadMeeting } from '../lib/api';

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

export default function Home() {
  const [meetings, setMeetings] = useState([]);
  const [loaded, setLoaded] = useState(false);
  const [listError, setListError] = useState('');

  const [file, setFile] = useState(null);
  const [title, setTitle] = useState('');
  const [uploading, setUploading] = useState(false);
  const [uploadPct, setUploadPct] = useState(0);
  const [formError, setFormError] = useState('');
  const fileInputRef = useRef(null);

  const refresh = useCallback(async () => {
    try {
      const page = await listMeetings({ limit: 20 });
      setMeetings(page.items || []);
      setListError('');
    } catch (err) {
      setListError(err.message);
    } finally {
      setLoaded(true);
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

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
      // tagsDraft 는 6단계 녹음 UI 가 채운다(PRD 10.3). 서버 저장은 5단계.
      await uploadMeeting({ file, title, onProgress: setUploadPct });
      setFile(null);
      setTitle('');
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
              placeholder="비우면 날짜로 자동 생성됩니다"
              disabled={uploading}
              onChange={(e) => setTitle(e.target.value)}
            />
          </div>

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
              {m.status === 'FAILED' && m.error ? <p className="msg-error">{m.error}</p> : null}
            </li>
          ))}
        </ul>
      </section>
    </>
  );
}
