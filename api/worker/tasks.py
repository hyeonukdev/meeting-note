"""Celery 엔트리포인트 — `celery -A worker.tasks worker -B` 가 이 모듈을 찾는다.

태스크 본체는 단계별로 붙는다:
  3단계 process_meeting 실제 처리 (정규화 + 전사 + 진행률 → TRANSCRIBED)
  4단계 요약 (refine → DONE), 7단계 resummarize / cleanup(beat)
"""

import logging

from app.celery_app import PROCESS_MEETING_TASK, celery_app
from app.db import SessionLocal
from app.models import Meeting

log = logging.getLogger(__name__)

# celery CLI 가 인식하는 이름으로 노출한다.
app = celery_app


@celery_app.task(name=PROCESS_MEETING_TASK, bind=True)
def process_meeting(self, meeting_id: int) -> dict:
    """오디오 처리 파이프라인 — **2단계에서는 수신 확인만 한다.**

    2단계의 완료 기준은 "오디오 파일을 올리면 목록에 QUEUED 로 뜬다"다. 그래서 이
    태스크는 레코드를 읽어 로그만 남기고 곧바로 반환하며, **상태를 바꾸지 않는다.**

    상태를 지금 NORMALIZING 으로 바꾸면 실제 처리가 없으므로 목록에 NORMALIZING 으로
    영구히 멈춘 레코드가 남아 완료 기준과 어긋난다. 상태 전이는 그 전이를 끝까지
    책임지는 코드와 함께 와야 한다 — 정규화·전사와 진행률 커밋(5초 주기), 실패 시
    FAILED + error 기록 및 이전 단계 산출물 보존(PRD D11)이 3단계 산출물이다.

    반환값은 celery result backend 에만 남는다. UI 는 DB 만 읽는다(단일 진실 공급원).
    """
    session = SessionLocal()
    try:
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            # 레코드 커밋 후에 큐잉하므로 정상 흐름에서는 발생하지 않는다.
            # 예외 상황(수동 삭제 등)에서 재시도해도 살아나지 않으므로 조용히 끝낸다.
            log.warning("process_meeting: 레코드 없음 meeting_id=%s", meeting_id)
            return {"meeting_id": meeting_id, "accepted": False, "reason": "not_found"}

        log.info(
            "process_meeting 수신 meeting_id=%s status=%s audio_key=%s bytes=%s "
            "(2단계: 상태 전이 없음 — 실제 처리는 3단계)",
            meeting.id,
            meeting.status,
            meeting.audio_key,
            meeting.audio_bytes,
        )
        return {
            "meeting_id": meeting.id,
            "accepted": True,
            "status": meeting.status,
        }
    finally:
        session.close()
