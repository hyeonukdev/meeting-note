'use client';

// 회의 상세 (4단계) — 핵심 요약 / 주요 논의 / 결정사항 / 액션아이템(담당자·기한) /
// 다음 안건 / 기억해둘 점 / 전사본.
//
// 두 엔드포인트를 나눠 쓴다: 본문은 `GET /api/meetings/{id}` 를 한 번, 진행 상황은
// 경량 `GET /api/meetings/{id}/status` 를 2초마다(PRD 6.3). 전사본이 수백 KB 라
// 상세 응답을 2초마다 다시 내리면 처리 중 회의 하나가 DB·네트워크를 계속 때린다.
// 상태가 DONE/FAILED 가 되는 순간 본문을 한 번 더 받고 폴링을 멈춘다.
//
// 태그 표시는 5단계, 재시도·삭제·확인 버튼은 7단계에 이 화면에 붙는다.

import Link from 'next/link';
import { useParams } from 'next/navigation';
import { useCallback, useEffect, useState } from 'react';

import {
  DETAIL_POLL_MS,
  STATUS_LABEL,
  fetchMeeting,
  fetchMeetingStatus,
  isActive,
  isTerminal,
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
  const id = params?.id;

  const [detail, setDetail] = useState(null);
  // 폴링으로 갱신되는 진행 상황. 처음에는 상세 응답에서 복사해 채운다.
  const [live, setLive] = useState(null);
  const [error, setError] = useState('');
  const [loaded, setLoaded] = useState(false);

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
      setError(err.message);
    } finally {
      setLoaded(true);
    }
  }, [id]);

  useEffect(() => {
    if (id) load();
  }, [id, load]);

  const status = live?.status;
  const running = status ? isActive(status) : false;

  useEffect(() => {
    if (!running) return undefined;
    const timer = setInterval(async () => {
      try {
        const next = await fetchMeetingStatus(id);
        setLive(next);
        // 요약까지 끝났으면 본문을 다시 받는다. 그러면 running 이 false 가 되어
        // 이 인터벌도 정리된다 (PRD 6.3 "DONE/FAILED 면 폴링 중단").
        if (isTerminal(next.status)) load();
      } catch {
        // 폴링 실패로 화면을 깨뜨리지 않는다. 다음 주기에 다시 시도한다.
      }
    }, DETAIL_POLL_MS);
    return () => clearInterval(timer);
  }, [running, id, load]);

  if (!loaded) {
    return <p className="muted">불러오는 중…</p>;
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
          {progressText(live) ? (
            <span className="meeting-progress">{progressText(live)}</span>
          ) : null}
          {etaText(live?.eta_sec) ? (
            <span className="meeting-meta">{etaText(live.eta_sec)}</span>
          ) : null}
        </div>

        {running ? (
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
        </dl>

        {live?.error ? <p className="msg-error">{live.error}</p> : null}
        {error ? <p className="msg-error">{error}</p> : null}
      </section>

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
          // 화자 라벨은 8단계 화자분리가 붙은 뒤에 이 자리에 들어간다(PRD 11장의
          // segments.speaker). 지금은 null 이므로 시각만 표시한다.
          <ol className="transcript">
            {segments.map((seg, i) => (
              <li key={i}>
                <span className="seg-time">{timestamp(seg.start)}</span>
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
