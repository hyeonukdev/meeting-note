"""Celery 엔트리포인트 — `celery -A worker.tasks worker -B` 가 이 모듈을 찾는다.

3단계가 담당하는 상태 전이 (PRD 6.2):

    QUEUED → NORMALIZING → TRANSCRIBING n% → TRANSCRIBED
                  ↘ FAILED (error 기록, 이전 단계 산출물 보존)

**DIARIZING(8단계)·SUMMARIZING·DONE(4단계)은 아직 없다.** 전사 결과를 커밋하고
`TRANSCRIBED` 에서 멈춘다. 이 상태가 PRD D11 의 재시도 분기점이다 — 전사(45~80분)와
요약(3~5분)의 비용 차가 20배 이상이라 한 트랜잭션으로 묶는 것은 설계 결함이다.
그래서 전사가 끝나는 즉시 커밋하고, 이후 단계가 실패해도 전사는 살아 있게 한다.

**자동 재시도를 하지 않는다** (PRD D11). celery `retry` 를 쓰지 않고 실패 이유를
`error` 에 남긴다. 같은 오디오는 같은 이유로 다시 실패하며 CPU 만 태운다. 재시도는
사람이 7단계의 재처리 버튼으로 지시한다.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from sqlalchemy import select

from app.celery_app import PROCESS_MEETING_TASK, celery_app
from app.config import AUDIO_DIR, WHISPER_MODEL
from app.db import SessionLocal
from app.models import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_NORMALIZING,
    STATUS_SUMMARIZING,
    STATUS_TRANSCRIBED,
    STATUS_TRANSCRIBING,
    Meeting,
    Transcript,
)
from worker.audio import AudioError, check_duration_limit, normalized_wav, probe_duration_sec
from worker.transcribe import TranscriptResult, transcribe

log = logging.getLogger(__name__)

# celery CLI 가 인식하는 이름으로 노출한다.
app = celery_app

# ETA = 남은 오디오 길이 × 계수 (PRD 6.3). **초기 상수**로 시작한다.
# 실측 계수 학습은 9단계다(이 태스크가 남기는 proc_sec 을 그때 누적한다 — 여기서는
# 값만 기록하고 학습 로직을 만들지 않는다). 화자분리 계수 0.25 는 8단계에 붙는다.
TRANSCRIBE_ETA_FACTOR = 1.0

# 이미 전사까지 끝난 레코드에 태스크가 다시 도착했을 때 재작업하지 않을 상태.
# `task_acks_late=True`(PRD 6.4) 이므로 워커가 크래시하면 같은 메시지가 다시 배달될 수
# 있다. 45~80분짜리 전사를 중복 수행하지 않기 위한 방어다. 재처리(7단계)는 상태를
# 되돌린 뒤 큐잉하므로 이 가드에 걸리지 않는다.
_ALREADY_TRANSCRIBED = (STATUS_TRANSCRIBED, STATUS_SUMMARIZING, STATUS_DONE)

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
    meeting.eta_sec = None  # 전사 기준 남은 시간 없음. 요약 ETA 는 4단계가 채운다
    meeting.proc_sec = proc_sec  # 9단계 ETA 계수 학습이 쓸 실측값 (누적은 9단계)
    meeting.error = None
    session.commit()


# ── 태스크 ───────────────────────────────────────────────────────────────────


@celery_app.task(name=PROCESS_MEETING_TASK, bind=True)
def process_meeting(self, meeting_id: int) -> dict:
    """정규화 → 전사 → TRANSCRIBED.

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

        if meeting.status in _ALREADY_TRANSCRIBED:
            log.warning(
                "process_meeting: 이미 전사된 레코드 — 건너뛴다 meeting_id=%s status=%s",
                meeting.id,
                meeting.status,
            )
            return {"meeting_id": meeting.id, "accepted": False, "reason": "already_transcribed"}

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

        # ── TRANSCRIBED (전사 결과 즉시 커밋) ────────────────────────────────
        proc_sec = int(time.monotonic() - task_started)
        _store_transcript(session, meeting, result, proc_sec)

        log.info(
            "TRANSCRIBED meeting_id=%s segments=%d chars=%d duration=%.1f초 proc=%d초 "
            "RTF=%.2f (4단계에서 SUMMARIZING 으로 이어진다)",
            meeting.id,
            len(result.segments),
            len(result.full_text),
            duration,
            proc_sec,
            (result.elapsed_sec / duration) if duration > 0 else 0.0,
        )
        return {
            "meeting_id": meeting.id,
            "status": STATUS_TRANSCRIBED,
            "duration_sec": meeting.duration_sec,
            "proc_sec": proc_sec,
            "segments": len(result.segments),
        }

    except AudioError as exc:
        # 길이 초과·변환 실패·손상 파일. 메시지가 이미 사용자용 한국어 문장이다.
        _fail(session, meeting_id, str(exc))
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "audio"}
    except Exception as exc:  # 전사 실패 등 예상 밖의 오류
        log.exception("process_meeting 실패 meeting_id=%s", meeting_id)
        _fail(session, meeting_id, f"전사 처리 중 오류가 발생했습니다: {exc}")
        return {"meeting_id": meeting_id, "status": STATUS_FAILED, "reason": "unexpected"}
    finally:
        session.close()
