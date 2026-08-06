"""회의 엔드포인트 — PRD 12장 중 2·4단계 5개.

  POST  /api/meetings                 업로드 → 레코드 생성 + 오디오 저장 + 큐잉 → 202
  GET   /api/meetings?limit&cursor    목록 (keyset 페이지네이션)
  GET   /api/meetings/{id}/status     경량 폴링
  GET   /api/meetings/{id}            상세 (요약 + 전사 + 액션아이템)      ← 4단계
  PATCH /api/meetings/{id}            제목·요약·액션아이템 수정(edited=true) ← 4단계

이 모듈에 인증 코드는 없다. Caddy Basic Auth 가 전담한다(PRD 12장). 동일 오리진이라
CORS 설정도 없다. 요약 LLM 호출은 워커만 한다 — api 는 Ollama 를 아예 부르지 않는다.

나머지 엔드포인트는 화면과 데이터가 생기는 단계에 함께 붙인다:
  5단계 PUT /{id}/tags
  7단계 POST /{id}/resummarize|reprocess|review, DELETE /{id}[/audio]
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.orm import Session

from app.celery_app import PROCESS_MEETING_TASK, celery_app
from app.config import AUDIO_DIR, AUDIO_RETENTION_DAYS, MAX_UPLOAD_BYTES, MAX_UPLOAD_MB
from app.db import get_session
from app.models import (
    STATUS_FAILED,
    STATUS_QUEUED,
    ActionItem,
    Meeting,
    Summary,
    Transcript,
    today_kst,
)
from app.schemas import (
    ActionItemOut,
    MeetingCreated,
    MeetingDetail,
    MeetingListItem,
    MeetingListPage,
    MeetingPatch,
    MeetingStatus,
    SummaryOut,
    TranscriptOut,
)

log = logging.getLogger("meetingnote.api.meetings")

router = APIRouter(prefix="/api/meetings", tags=["meetings"])

# 디스크에 쓰는 청크 크기. UploadFile 은 큰 파일을 스풀 파일로 흘리므로 300MB 를
# 메모리에 올리지 않기 위해 조금씩 읽어 옮긴다.
_COPY_CHUNK = 1024 * 1024

# 확장자는 파일시스템에 그대로 쓰이므로 화이트리스트 문자만 남긴다. 원본 파일명은
# 저장하지 않는다(경로 조작·한글 인코딩 문제를 애초에 만들지 않는다).
_EXT_RE = re.compile(r"^[a-z0-9]{1,8}$")

LIST_LIMIT_DEFAULT = 20
LIST_LIMIT_MAX = 100


# ── 내부 헬퍼 ────────────────────────────────────────────────────────────────


def _safe_ext(filename: str | None) -> str:
    """업로드 파일명에서 확장자만 뽑아 정규화한다. 판별 불가면 `.bin`.

    3단계 ffmpeg 는 컨테이너를 내용으로 판별하므로 확장자가 틀려도 처리에 지장이 없다.
    """
    ext = Path(filename or "").suffix.lstrip(".").lower()
    return f".{ext}" if _EXT_RE.match(ext) else ".bin"


def _queue_positions(session: Session) -> dict[int, int]:
    """QUEUED 레코드의 대기열 순번 (PRD 6.4).

    워커가 `--concurrency=1` 이므로 순번은 곧 앞에 남은 작업 수 + 1 이다.
    QUEUED 집합은 순차 처리 특성상 작게 유지되므로 전체를 읽어 인덱스로 매긴다.
    """
    ids = (
        session.execute(
            select(Meeting.id)
            .where(Meeting.status == STATUS_QUEUED)
            .order_by(Meeting.created_at, Meeting.id)
        )
        .scalars()
        .all()
    )
    return {mid: idx + 1 for idx, mid in enumerate(ids)}


def _list_item(meeting: Meeting, queue_pos: dict[int, int]) -> MeetingListItem:
    return MeetingListItem(
        id=meeting.id,
        title=meeting.title,
        meeting_date=meeting.meeting_date,
        status=meeting.status,
        progress_pct=meeting.progress_pct,
        eta_sec=meeting.eta_sec,
        chunk_done=meeting.chunk_done,
        chunk_total=meeting.chunk_total,
        duration_sec=meeting.duration_sec,
        queue_pos=queue_pos.get(meeting.id),
        error=meeting.error,
        created_at=meeting.created_at,
    )


def _queue_pos_of(session: Session, meeting: Meeting) -> int | None:
    """단건 조회용 대기열 순번. QUEUED 가 아니면 None (PRD 6.4).

    행 값 비교((a,b) < (x,y))는 PostgreSQL 이 지원한다 — created_at 이 같은 시각일 때
    id 로 결정론적 순서를 보장하기 위해 두 컬럼을 함께 비교한다.
    """
    if meeting.status != STATUS_QUEUED:
        return None
    ahead = session.scalar(
        select(func.count())
        .select_from(Meeting)
        .where(
            Meeting.status == STATUS_QUEUED,
            tuple_(Meeting.created_at, Meeting.id)
            < tuple_(meeting.created_at, meeting.id),
        )
    )
    return (ahead or 0) + 1


def _detail(session: Session, meeting: Meeting) -> MeetingDetail:
    """상세 응답 조립. 요약·전사가 없으면(처리 중이면) 해당 필드는 null 이다."""
    summary = session.scalar(select(Summary).where(Summary.meeting_id == meeting.id))
    transcript = session.scalar(
        select(Transcript).where(Transcript.meeting_id == meeting.id)
    )
    items = (
        session.execute(
            select(ActionItem)
            .where(ActionItem.meeting_id == meeting.id)
            .order_by(ActionItem.id)
        )
        .scalars()
        .all()
    )

    return MeetingDetail(
        id=meeting.id,
        title=meeting.title,
        meeting_date=meeting.meeting_date,
        status=meeting.status,
        progress_pct=meeting.progress_pct,
        eta_sec=meeting.eta_sec,
        chunk_done=meeting.chunk_done,
        chunk_total=meeting.chunk_total,
        duration_sec=meeting.duration_sec,
        queue_pos=_queue_pos_of(session, meeting),
        error=meeting.error,
        reviewed=meeting.reviewed,
        stt_model=meeting.stt_model,
        llm_model=meeting.llm_model,
        proc_sec=meeting.proc_sec,
        created_at=meeting.created_at,
        updated_at=meeting.updated_at,
        summary=(
            SummaryOut(
                summary_md=summary.summary_md,
                discussion=summary.discussion or [],
                decisions=summary.decisions or [],
                next_agenda=summary.next_agenda or [],
                project_notes=summary.project_notes or [],
                edited=summary.edited,
                updated_at=summary.updated_at,
            )
            if summary is not None
            else None
        ),
        transcript=(
            TranscriptOut(
                full_text=transcript.full_text,
                segments=transcript.segments or [],
            )
            if transcript is not None
            else None
        ),
        action_items=[
            ActionItemOut(
                id=item.id,
                content=item.content,
                owner=item.owner,
                due_date=item.due_date,
                done=item.done,
                source=item.source,
            )
            for item in items
        ],
    )


def _store_audio(upload: UploadFile, meeting_id: int) -> tuple[str, int]:
    """오디오를 AUDIO_DIR 에 스트리밍 저장하고 (키, 바이트수)를 돌려준다.

    상한 초과 시 부분 파일을 지우고 413 을 던진다. Caddy 가 이미 300MB 에서 요청을
    끊지만(`request_body max_size`), 개발용 127.0.0.1:8100 경로는 Caddy 를 우회하므로
    여기서도 센다.
    """
    key = f"{meeting_id:08d}{_safe_ext(upload.filename)}"
    os.makedirs(AUDIO_DIR, exist_ok=True)
    dest = Path(AUDIO_DIR) / key

    total = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = upload.file.read(_COPY_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"업로드 상한 {MAX_UPLOAD_MB}MB 를 초과했습니다.",
                    )
                out.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)  # 반쪽 파일을 남기지 않는다
        raise

    if total == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="빈 파일입니다.")

    return key, total


def _parse_tags_draft(raw: str | None) -> list[dict]:
    """태그 draft(PRD 10.3) 파싱.

    **5단계까지 저장할 곳이 없다.** 태그 3테이블이 5단계 산출물이므로 여기서는 형식만
    확인하고 버린다. 그래도 지금 필드를 받는 이유는 업로드 요청 형식을 2단계와
    6단계(녹음 UI)에서 두 번 바꾸지 않기 위해서다 — 녹음 중 입력한 draft 를 업로드
    multipart 에 실어 보내는 것이 고아 레코드를 만들지 않는 유일한 방식이다(PRD 10.3).

    형식: `[{"category": "제품", "value": "PathQuant"}, ...]` (PRD 9.4 tags_* 와 동일)
    깨진 draft 로 업로드를 실패시키지 않는다 — 90분 녹음을 태그 몇 개 때문에 잃는
    것이 훨씬 큰 사고다. 파싱 실패는 경고만 남기고 통과시킨다.
    """
    if not raw or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        log.warning("tags_draft 파싱 실패 — 무시하고 진행한다: %r", raw[:200])
        return []
    if not isinstance(parsed, list):
        log.warning("tags_draft 형식이 배열이 아니다 — 무시한다: %r", raw[:200])
        return []
    return [t for t in parsed if isinstance(t, dict)]


# ── 엔드포인트 ───────────────────────────────────────────────────────────────


@router.post("", status_code=202, response_model=MeetingCreated)
def create_meeting(
    audio: UploadFile = File(..., description="오디오 파일 (상한 300MB)"),
    title: str | None = Form(None, description="비우면 날짜 기반으로 자동 생성"),
    tags_draft: str | None = Form(None, description='[{"category":…,"value":…}] JSON'),
    session: Session = Depends(get_session),
) -> MeetingCreated:
    """업로드 → 레코드 생성 → 오디오 저장 → 큐잉. `202 {meeting_id, task_id}`.

    `async def` 가 아닌 이유: SQLAlchemy 세션과 파일 복사가 모두 동기 블로킹이다.
    동기 함수로 두면 FastAPI 가 스레드풀에서 돌려 이벤트 루프를 막지 않는다.

    오디오 길이 125분 상한(PRD 12장)은 **여기서 검사하지 않는다.** ffprobe 가 필요하고
    api 이미지에는 ffmpeg 가 없다(경량 유지). 3단계 worker/audio.py 가 정규화 직전에
    길이를 재서 초과 시 FAILED 로 떨군다.
    """
    draft = _parse_tags_draft(tags_draft)

    now = datetime.now(timezone.utc)
    meeting_date = today_kst()
    clean_title = (title or "").strip()
    if not clean_title:
        # PRD 10.3: 날짜 + 회의유형. 회의유형은 태그이므로 5단계 자동 태깅이 붙을 때
        # 제목 보강도 함께 온다. 2단계는 날짜까지만.
        clean_title = f"{meeting_date.isoformat()} 회의"

    meeting = Meeting(
        title=clean_title,
        meeting_date=meeting_date,
        status=STATUS_QUEUED,
        progress_pct=0,
        language="ko",
        audio_expires_at=now + timedelta(days=AUDIO_RETENTION_DAYS),
    )
    session.add(meeting)
    session.flush()  # id 확정 — 오디오 파일명에 쓴다

    try:
        key, size = _store_audio(audio, meeting.id)
    except HTTPException:
        session.rollback()  # 레코드를 만들지 않는다(고아 레코드 방지)
        raise
    except OSError as exc:
        session.rollback()
        log.exception("오디오 저장 실패")
        raise HTTPException(status_code=500, detail="오디오 저장에 실패했습니다.") from exc

    meeting.audio_key = key
    meeting.audio_bytes = size
    session.commit()

    # 커밋 이후에 큐잉한다. 순서를 뒤집으면 워커가 아직 없는 레코드를 조회할 수 있다.
    try:
        async_result = celery_app.send_task(PROCESS_MEETING_TASK, args=[meeting.id])
    except Exception as exc:  # 브로커 장애
        # PRD D11: 실패해도 이전 단계 산출물(레코드 + 업로드된 오디오)을 보존한다.
        # 사용자가 목록에서 실패를 보고 재처리(7단계)할 수 있어야 한다.
        meeting.status = STATUS_FAILED
        meeting.error = f"큐 등록 실패: {exc}"
        session.commit()
        log.exception("celery send_task 실패 meeting_id=%s", meeting.id)
        raise HTTPException(
            status_code=503, detail="처리 큐에 등록하지 못했습니다. 잠시 후 재시도하세요."
        ) from exc

    meeting.task_id = async_result.id
    session.commit()

    log.info(
        "업로드 완료 meeting_id=%s bytes=%s task_id=%s tags_draft=%d건(5단계 반영)",
        meeting.id,
        size,
        async_result.id,
        len(draft),
    )
    return MeetingCreated(meeting_id=meeting.id, task_id=async_result.id)


@router.get("", response_model=MeetingListPage)
def list_meetings(
    limit: int = Query(LIST_LIMIT_DEFAULT, ge=1, le=LIST_LIMIT_MAX),
    cursor: int | None = Query(None, description="이전 페이지 마지막 id (미포함)"),
    session: Session = Depends(get_session),
) -> MeetingListPage:
    """목록 — keyset 페이지네이션 (PRD 12장).

    커서는 id 하나다. id 가 BIGSERIAL 이라 삽입 순서와 단조 일치하므로
    `ORDER BY created_at DESC` 와 `ORDER BY id DESC` 가 같은 순서를 주고,
    OFFSET 과 달리 페이지 사이에 새 업로드가 끼어도 행이 밀리거나 중복되지 않는다.
    """
    stmt = select(Meeting).order_by(Meeting.id.desc()).limit(limit)
    if cursor is not None:
        stmt = stmt.where(Meeting.id < cursor)

    rows = session.execute(stmt).scalars().all()
    queue_pos = _queue_positions(session)

    return MeetingListPage(
        items=[_list_item(m, queue_pos) for m in rows],
        # 마지막 페이지에서는 null. 정확히 limit 개가 찼을 때만 다음 페이지가 있을 수 있다.
        next_cursor=rows[-1].id if len(rows) == limit else None,
    )


@router.get("/{meeting_id}/status", response_model=MeetingStatus)
def get_meeting_status(
    meeting_id: int, session: Session = Depends(get_session)
) -> MeetingStatus:
    """경량 폴링 (PRD 12장). 목록 5초 / 상세 2초가 이것만 반복 호출한다."""
    meeting = session.get(Meeting, meeting_id)
    if meeting is None:
        raise HTTPException(status_code=404, detail="회의를 찾을 수 없습니다.")

    return MeetingStatus(
        id=meeting.id,
        status=meeting.status,
        progress_pct=meeting.progress_pct,
        eta_sec=meeting.eta_sec,
        chunk_done=meeting.chunk_done,
        chunk_total=meeting.chunk_total,
        # 단건 조회이므로 전체 목록을 만들지 않고 앞선 QUEUED 수만 센다.
        queue_pos=_queue_pos_of(session, meeting),
        error=meeting.error,
    )


@router.get("/{meeting_id}", response_model=MeetingDetail)
def get_meeting(
    meeting_id: int, session: Session = Depends(get_session)
) -> MeetingDetail:
    """상세 — 요약 + 전사 + 액션아이템 (PRD 12장).

    처리 중에도 200 을 준다(요약·전사가 null). 상세 화면은 이 응답을 한 번 받고, 이후
    2초 폴링은 경량 `/status` 만 쓴다 — 전사본을 2초마다 다시 내리지 않기 위한 분리다.
    """
    meeting = session.get(Meeting, meeting_id)
    if meeting is None:
        raise HTTPException(status_code=404, detail="회의를 찾을 수 없습니다.")
    return _detail(session, meeting)


@router.patch("/{meeting_id}", response_model=MeetingDetail)
def patch_meeting(
    meeting_id: int,
    patch: MeetingPatch,
    session: Session = Depends(get_session),
) -> MeetingDetail:
    """제목·요약·액션아이템 수정 (PRD 12장). 요약을 손대면 `edited=true`.

    액션아이템은 **전체 교체**다(`source='human'`). 사람이 손댄 목록은 재요약이
    `source='llm'` 행만 지우므로 그대로 살아남는다(worker/tasks.py `_store_summary`).
    """
    meeting = session.get(Meeting, meeting_id)
    if meeting is None:
        raise HTTPException(status_code=404, detail="회의를 찾을 수 없습니다.")

    if patch.title is not None:
        title = patch.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="제목은 비울 수 없습니다.")
        meeting.title = title

    if patch.summary is not None:
        row = session.scalar(select(Summary).where(Summary.meeting_id == meeting.id))
        if row is None:
            # 요약이 아직 없는 회의(처리 중·실패)에도 사람이 직접 쓸 수 있게 만든다.
            row = Summary(meeting_id=meeting.id)
            session.add(row)
        data = patch.summary
        if data.summary_md is not None:
            row.summary_md = data.summary_md
        if data.discussion is not None:
            row.discussion = [item.model_dump() for item in data.discussion]
        if data.decisions is not None:
            row.decisions = data.decisions
        if data.next_agenda is not None:
            row.next_agenda = data.next_agenda
        if data.project_notes is not None:
            row.project_notes = data.project_notes
        row.edited = True

    if patch.action_items is not None:
        session.execute(delete(ActionItem).where(ActionItem.meeting_id == meeting.id))
        for item in patch.action_items:
            content = item.content.strip()
            if not content:
                continue
            session.add(
                ActionItem(
                    meeting_id=meeting.id,
                    content=content,
                    owner=(item.owner or "").strip() or None,
                    due_date=(item.due_date or "").strip() or None,
                    done=item.done,
                    source="human",
                )
            )
        # 액션아이템만 고친 경우에도 "사람이 손댔다"를 남긴다 — 재요약 경고의 근거다.
        row = session.scalar(select(Summary).where(Summary.meeting_id == meeting.id))
        if row is not None:
            row.edited = True

    session.commit()
    log.info(
        "회의 수정 meeting_id=%s title=%s summary=%s action_items=%s",
        meeting.id,
        patch.title is not None,
        patch.summary is not None,
        len(patch.action_items) if patch.action_items is not None else None,
    )
    session.refresh(meeting)
    return _detail(session, meeting)
