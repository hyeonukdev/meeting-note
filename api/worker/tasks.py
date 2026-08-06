"""Celery 엔트리포인트 — `celery -A worker.tasks worker -B` 가 이 모듈을 찾는다.

3·4단계가 담당하는 상태 전이 (PRD 6.2):

    QUEUED → NORMALIZING → TRANSCRIBING n% → TRANSCRIBED → SUMMARIZING k/m → DONE
                  ↘ FAILED (error 기록, 이전 단계 산출물 보존)

**DIARIZING(8단계)만 아직 없다.** `TRANSCRIBED` 는 종단 상태가 아니라 **PRD D11 의 재시도
분기점**이다 — 전사(45~80분)와 요약(3~5분)의 비용 차가 20배 이상이라 한 트랜잭션으로
묶는 것은 설계 결함이다. 그래서 전사가 끝나는 즉시 커밋하고(`TRANSCRIBED`), 요약이
실패해도 전사는 살아 있게 한다. 요약만 다시 돌리는 버튼은 7단계다.

**자동 재시도를 하지 않는다** (PRD D11). celery `retry` 를 쓰지 않고 실패 이유를
`error` 에 남긴다. 같은 오디오는 같은 이유로 다시 실패하며 CPU/GPU 만 태운다. 재시도는
사람이 7단계의 재처리 버튼으로 지시한다.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from sqlalchemy import delete, select

from app.celery_app import PROCESS_MEETING_TASK, celery_app
from app.config import AUDIO_DIR, LLM_MODEL, WHISPER_MODEL
from app.db import SessionLocal
from app.models import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_NORMALIZING,
    STATUS_SUMMARIZING,
    STATUS_TRANSCRIBED,
    STATUS_TRANSCRIBING,
    ActionItem,
    Meeting,
    Summary,
    Transcript,
)
from worker.audio import AudioError, check_duration_limit, normalized_wav, probe_duration_sec
from worker.summarize import SummarizeError, SummaryResult, chunk, refine
from worker.transcribe import TranscriptResult, transcribe

log = logging.getLogger(__name__)

# celery CLI 가 인식하는 이름으로 노출한다.
app = celery_app

# ETA = 남은 오디오 길이 × 계수 (PRD 6.3). **초기 상수**로 시작한다.
# 실측 계수 학습은 9단계다(이 태스크가 남기는 proc_sec 을 그때 누적한다 — 여기서는
# 값만 기록하고 학습 로직을 만들지 않는다). 화자분리 계수 0.25 는 8단계에 붙는다.
TRANSCRIBE_ETA_FACTOR = 1.0

# 이미 전사까지 끝난 레코드에 태스크가 다시 도착했을 때 전사를 건너뛸 상태.
# `task_acks_late=True`(PRD 6.4) 이므로 워커가 크래시하면 같은 메시지가 다시 배달될 수
# 있다. 45~80분짜리 전사를 중복 수행하지 않기 위한 방어다. **건너뛰는 것은 전사뿐이고,
# 요약은 이어서 수행한다** — 요약 도중 크래시했을 때 `TRANSCRIBED`/`SUMMARIZING` 에
# 영구히 머무르면 사용자는 진행 막대만 보게 된다. 요약은 3~5분이라 중복 비용이 작다.
# 재처리(7단계)는 상태를 되돌린 뒤 큐잉하므로 이 가드에 걸리지 않는다.
_TRANSCRIBE_DONE_STATUSES = (STATUS_TRANSCRIBED, STATUS_SUMMARIZING)

# error 컬럼에 남길 메시지 상한. 트레이스백 전체가 UI 로 흘러나가지 않게 자른다.
_ERROR_MAX_CHARS = 1000


# ── 상태 전이 헬퍼 ───────────────────────────────────────────────────────────


def _fail(session, meeting_id: int, message: str) -> None:
    """FAILED + error 기록 (PRD 6.2·D11).

    **이전 단계 산출물을 지우지 않는다.** 원본 오디오와 (있다면) 전사 레코드는 그대로
    남긴다 — 재처리·요약만 재시도(7단계)가 그것을 재사용한다. 세션이 깨진 트랜잭션에
    있을 수 있으므로 rollback 후 레코드를 다시 읽는다.
    """
    log.error("meeting_id=%s FAILED — %s", meeting_id, message)
    try:
        session.rollback()
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            return
        meeting.status = STATUS_FAILED
        meeting.error = message[:_ERROR_MAX_CHARS]
        meeting.eta_sec = None  # 실패한 작업의 남은 시간은 의미가 없다
        session.commit()
    except Exception:  # DB 자체가 죽은 경우 — 로그가 유일한 기록이다
        log.exception("FAILED 기록마저 실패했다 meeting_id=%s", meeting_id)
        session.rollback()


def _store_transcript(session, meeting: Meeting, result: TranscriptResult, proc_sec: int) -> None:
    """전사 결과를 즉시 커밋하고 TRANSCRIBED 로 전이한다 (PRD D11).

    `transcripts` 는 회의 1건당 1행(UNIQUE)이므로 재처리 시 새 행을 만들지 않고 덮는다.
    """
    row = session.scalar(select(Transcript).where(Transcript.meeting_id == meeting.id))
    if row is None:
        row = Transcript(meeting_id=meeting.id)
        session.add(row)
    row.full_text = result.full_text
    row.segments = result.segments  # [{start, end, text}] — speaker 는 8단계

    meeting.status = STATUS_TRANSCRIBED
    meeting.progress_pct = 100
    meeting.eta_sec = None  # 전사 기준 남은 시간 없음. 요약 ETA 는 아래 요약 루프가 채운다
    meeting.proc_sec = proc_sec  # 9단계 ETA 계수 학습이 쓸 실측값 (누적은 9단계)
    meeting.error = None
    session.commit()


def _summarize_meeting(session, meeting: Meeting, full_text: str) -> SummaryResult:
    """TRANSCRIBED → SUMMARIZING k/m → (호출자가 DONE) (PRD 6.2·9장).

    청킹은 여기서 먼저 한다 — `chunk_total` 을 알아야 `청크 k/m` 진행률을 낼 수 있고,
    청크 20개 초과(PRD 9.1 안전장치)는 LLM 을 한 번도 부르지 않고 걸러야 한다.

    진행률은 **청크가 끝날 때마다** 커밋한다. 요약 진행률의 단위가 `청크 k/m` 이므로
    (PRD 6.3) 전사처럼 5초 스로틀을 걸 이유가 없다 — 청크당 수십 초~수 분이라 커밋
    빈도가 이미 그 수준이다.
    """
    chunks = chunk(full_text)  # 청크 20개 초과면 SummarizeError → 호출자가 FAILED
    total = len(chunks)

    meeting.status = STATUS_SUMMARIZING
    meeting.progress_pct = 0
    meeting.chunk_done = 0
    meeting.chunk_total = total
    meeting.eta_sec = None  # 첫 청크가 끝나야 청크당 소요시간을 알 수 있다
    meeting.llm_model = LLM_MODEL
    meeting.error = None
    session.commit()
    log.info(
        "SUMMARIZING meeting_id=%s chunks=%d chars=%d model=%s",
        meeting.id,
        total,
        len(full_text),
        LLM_MODEL,
    )

    def on_chunk(done: int, chunk_total: int, elapsed: float) -> None:
        """refine() 이 청크 하나를 끝낼 때마다 부른다. 여기서만 DB 를 갱신한다."""
        meeting.chunk_done = done
        # 99% 로 묶는다 — 100% 는 DONE 커밋과 함께여야 사용자가 "100%인데 안 끝났다"로
        # 오해하지 않는다(전사 진행률과 같은 규칙).
        meeting.progress_pct = min(99, int(done / chunk_total * 100))
        remaining = chunk_total - done
        # 남은 청크 × 지금까지의 청크당 평균. 상수 계수가 아니라 이 회의의 실측이다.
        # 9단계의 "계수 학습"(회의 간 누적)과는 별개이며, 여기서는 아무것도 누적하지 않는다.
        meeting.eta_sec = int(elapsed * remaining) if remaining > 0 else None
        session.commit()
        log.info(
            "SUMMARIZING meeting_id=%s 청크 %d/%d (%.1f초) eta=%s초",
            meeting.id,
            done,
            chunk_total,
            elapsed,
            meeting.eta_sec,
        )

    # 참석자 목록(owners)은 태그 마스터가 생기는 5단계에서 주입한다. 그때부터
    # `/api/generate` 의 동적 enum 이 담당자 환각을 구조적으로 차단한다(PRD 9.4).
    # 4단계는 마스터가 없으므로 None — 프롬프트가 "이름이 명시된 경우만" 으로 억제한다.
    return refine(chunks, owners=None, on_chunk=on_chunk)


def _store_summary(
    session, meeting: Meeting, result: SummaryResult, proc_sec: int | None
) -> None:
    """요약 결과를 커밋하고 DONE 으로 전이한다 (PRD 6.2·11장).

    `summaries` 는 회의 1건당 1행(UNIQUE)이므로 재요약 시 새 행을 만들지 않고 덮는다.
    `action_items` 는 여러 행이라 **`source='llm'` 행만 지우고 새로 넣는다** — 사람이
    추가·수정한 행(`source='human'`, 7단계 이후)을 재요약이 지우면 수정이 한 번에
    사라진다. PRD 10.2 가 태그에 대해 정한 "`source=human` 우선" 규칙과 같은 원칙이다.

    `tags_existing`/`tags_new` 는 **저장하지 않는다** — 저장할 테이블(`meeting_tags`)이
    5단계 산출물이다. 수집된 값은 로그로만 남긴다.
    """
    row = session.scalar(select(Summary).where(Summary.meeting_id == meeting.id))
    if row is None:
        row = Summary(meeting_id=meeting.id)
        session.add(row)
    row.summary_md = result.summary_md
    row.discussion = result.discussion
    row.decisions = result.decisions
    row.next_agenda = result.next_agenda
    row.project_notes = result.project_notes
    row.edited = False  # LLM 이 새로 쓴 내용이므로 "사람이 수정함" 표시를 되돌린다

    session.execute(
        delete(ActionItem).where(
            ActionItem.meeting_id == meeting.id, ActionItem.source == "llm"
        )
    )
    for item in result.action_items:
        session.add(
            ActionItem(
                meeting_id=meeting.id,
                content=item.get("content"),
                owner=item.get("owner") or None,
                due_date=item.get("due_date") or None,
                source="llm",
            )
        )

    meeting.status = STATUS_DONE
    meeting.progress_pct = 100
    meeting.eta_sec = None
    meeting.chunk_done = result.chunk_total
    meeting.chunk_total = result.chunk_total
    meeting.llm_model = LLM_MODEL
    if proc_sec is not None:
        meeting.proc_sec = proc_sec  # 9단계 ETA 계수 학습이 쓸 실측값 (누적은 9단계)
    meeting.error = None
    session.commit()

    if result.tags_existing or result.tags_new:
        log.info(
            "자동 태깅 후보(5단계에서 저장) meeting_id=%s existing=%s new=%s",
            meeting.id,
            result.tags_existing,
            result.tags_new,
        )


# ── 태스크 ───────────────────────────────────────────────────────────────────


@celery_app.task(name=PROCESS_MEETING_TASK, bind=True)
def process_meeting(self, meeting_id: int) -> dict:
    """정규화 → 전사 → TRANSCRIBED → 요약 → DONE.

    반환값은 celery result backend 에만 남는다. UI 는 DB 만 읽는다(단일 진실 공급원).
    예외를 다시 던지지 않는 이유: 실패는 DB 의 `status=FAILED` + `error` 가 정본이고,
    celery 쪽 FAILURE 상태는 아무도 읽지 않는다. 조용히 끝내 로그를 한 곳으로 모은다.
    """
    session = SessionLocal()
    task_started = time.monotonic()
    try:
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            # 레코드 커밋 후에 큐잉하므로 정상 흐름에서는 발생하지 않는다.
            # 예외 상황(수동 삭제 등)에서 재시도해도 살아나지 않으므로 조용히 끝낸다.
            log.warning("process_meeting: 레코드 없음 meeting_id=%s", meeting_id)
            return {"meeting_id": meeting_id, "accepted": False, "reason": "not_found"}

        if meeting.status == STATUS_DONE:
            log.warning(
                "process_meeting: 이미 완료된 레코드 — 건너뛴다 meeting_id=%s", meeting.id
            )
            return {"meeting_id": meeting.id, "accepted": False, "reason": "already_done"}

        # 전사를 다시 하지 않아도 되는 경우: 재배달(acks_late) 또는 요약 도중 크래시.
        # 전사본이 실제로 남아 있을 때만 건너뛴다 — 상태만 믿고 건너뛰면 빈 요약을 만든다.
        resumed_text: str | None = None
        if meeting.status in _TRANSCRIBE_DONE_STATUSES:
            row = session.scalar(
                select(Transcript).where(Transcript.meeting_id == meeting.id)
            )
            if row is not None and (row.full_text or "").strip():
                resumed_text = row.full_text
                log.warning(
                    "process_meeting: 전사본이 이미 있다 — 전사를 건너뛰고 요약부터 "
                    "진행한다 meeting_id=%s status=%s chars=%d",
                    meeting.id,
                    meeting.status,
                    len(resumed_text),
                )

        if resumed_text is not None:
            # ── SUMMARIZING → DONE (전사 재사용) ─────────────────────────────
            # **proc_sec 을 건드리지 않는다(None).** 이미 들어 있는 값은 전사 실측이고,
            # 요약 시간을 더하면 재요약을 반복할 때마다 값이 부풀어(98초 → 308초 → …)
            # 9단계 ETA 계수 학습이 쓸 데이터가 망가진다. 새로 재는 것도 답이 아니다 —
            # 전사 45~80분이 통계에서 사라진다. 지배항인 전사 실측을 그대로 남긴다.
            summary = _summarize_meeting(session, meeting, resumed_text)
            _store_summary(session, meeting, summary, None)
            log.info(
                "DONE meeting_id=%s (전사 재사용) 청크=%d 요약=%.1f초",
                meeting.id,
                summary.chunk_total,
                summary.elapsed_sec,
            )
            return {
                "meeting_id": meeting.id,
                "status": STATUS_DONE,
                "resumed": True,
                "chunks": summary.chunk_total,
            }

        if not meeting.audio_key:
            _fail(session, meeting_id, "오디오 파일 정보가 없습니다.")
            return {"meeting_id": meeting_id, "status": STATUS_FAILED}

        src = Path(AUDIO_DIR) / meeting.audio_key
        if not src.exists():
            # 7일 보관 만료(D9) 후 재처리를 시도한 경우가 대표적이다.
            _fail(session, meeting_id, "오디오 파일이 서버에 없습니다(보관 기간 만료 또는 삭제).")
            return {"meeting_id": meeting_id, "status": STATUS_FAILED}

        # ── NORMALIZING ──────────────────────────────────────────────────────
        meeting.status = STATUS_NORMALIZING
        meeting.progress_pct = 0
        meeting.error = None
        meeting.stt_model = WHISPER_MODEL
        session.commit()
        log.info("NORMALIZING meeting_id=%s audio=%s", meeting.id, meeting.audio_key)

        duration = probe_duration_sec(src)
        # 125분 초과는 정규화·전사 CPU 를 쓰기 전에 거른다 (PRD 12장).
        check_duration_limit(duration)

        meeting.duration_sec = int(round(duration))
        meeting.eta_sec = int(duration * TRANSCRIBE_ETA_FACTOR)
        session.commit()

        last_commit = time.monotonic()

        def on_progress(processed_sec: float, total_sec: float) -> None:
            """transcribe() 가 5초 주기로 부른다 (PRD 6.3). 여기서만 DB 를 갱신한다."""
            nonlocal last_commit
            # 99% 로 묶는다 — 100% 는 TRANSCRIBED 커밋과 함께여야 사용자가 "100%인데
            # 안 끝났다"로 오해하지 않는다.
            pct = min(99, int(processed_sec / total_sec * 100))
            remaining = max(0.0, total_sec - processed_sec)
            meeting.progress_pct = pct
            meeting.eta_sec = int(remaining * TRANSCRIBE_ETA_FACTOR)
            session.commit()
            log.info(
                "TRANSCRIBING meeting_id=%s %d%% (%.0f/%.0f초) eta=%s초 interval=%.1f초",
                meeting.id,
                pct,
                processed_sec,
                total_sec,
                meeting.eta_sec,
                time.monotonic() - last_commit,
            )
            last_commit = time.monotonic()

        # wav 중간파일은 이 with 블록을 벗어나는 순간 삭제된다 — 예외 경로 포함 (PRD D9).
        with normalized_wav(src) as wav:
            meeting.status = STATUS_TRANSCRIBING
            meeting.progress_pct = 0
            session.commit()
            log.info(
                "TRANSCRIBING 시작 meeting_id=%s duration=%.1f초 wav=%s",
                meeting.id,
                duration,
                wav.name,
            )
            result = transcribe(
                wav,
                language=meeting.language or "ko",
                duration_sec=duration,
                on_progress=on_progress,
                # PRD 9.5 의 태그 마스터 기반 initial_prompt 는 태그 3테이블이 생기는
                # 5단계에서 여기로 주입한다. 지금은 마스터가 없으므로 None 이다.
                initial_prompt=None,
            )

        # ── TRANSCRIBED (전사 결과 즉시 커밋 — D11 의 재시도 분기점) ─────────
        transcribe_sec = int(time.monotonic() - task_started)
        _store_transcript(session, meeting, result, transcribe_sec)

        log.info(
            "TRANSCRIBED meeting_id=%s segments=%d chars=%d duration=%.1f초 proc=%d초 "
            "RTF=%.2f (이어서 SUMMARIZING)",
            meeting.id,
            len(result.segments),
            len(result.full_text),
            duration,
            transcribe_sec,
            (result.elapsed_sec / duration) if duration > 0 else 0.0,
        )

        # ── SUMMARIZING k/m → DONE ───────────────────────────────────────────
        # 여기서 실패해도 위에서 커밋한 전사본은 그대로 남는다(PRD D11). 상태만
        # FAILED 로 바뀌고, 7단계의 "요약만 재시도" 가 그 전사본을 재사용한다.
        summary = _summarize_meeting(session, meeting, result.full_text)
        proc_sec = int(time.monotonic() - task_started)
        _store_summary(session, meeting, summary, proc_sec)

        log.info(
            "DONE meeting_id=%s 청크=%d 요약=%.1f초 전체=%d초 (오디오 %.0f초)",
            meeting.id,
            summary.chunk_total,
            summary.elapsed_sec,
            proc_sec,
            duration,
        )
        return {
            "meeting_id": meeting.id,
            "status": STATUS_DONE,
            "duration_sec": meeting.duration_sec,
            "transcribe_sec": transcribe_sec,
            "proc_sec": proc_sec,
            "segments": len(result.segments),
            "chunks": summary.chunk_total,
        }

    except AudioError as exc:
        # 길이 초과·변환 실패·손상 파일. 메시지가 이미 사용자용 한국어 문장이다.
        _fail(session, meeting_id, str(exc))
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "audio"}
    except SummarizeError as exc:
        # 청크 상한 초과·Ollama 타임아웃·JSON 파싱 실패. 메시지가 사용자용 한국어 문장이다.
        # **전사본은 보존된다**(PRD D11) — _fail 은 아무 산출물도 지우지 않는다.
        _fail(session, meeting_id, str(exc))
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "summarize"}
    except Exception as exc:  # 전사·요약 실패 등 예상 밖의 오류
        log.exception("process_meeting 실패 meeting_id=%s", meeting_id)
        _fail(session, meeting_id, f"처리 중 오류가 발생했습니다: {exc}")
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "unexpected"}
    finally:
        session.close()
