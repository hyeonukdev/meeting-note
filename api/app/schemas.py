"""Pydantic 응답 스키마.

2단계가 실제로 쓰는 3개 응답만 둔다. 태그 필드(PRD 12장 "목록 … 태그 포함")는
태그 테이블이 생기는 5단계에서 추가한다 — 지금 넣으면 항상 빈 배열이라 UI 가
"태그가 없다"와 "태그 기능이 없다"를 구분할 수 없다.
상세(`GET /api/meetings/{id}`) 응답은 요약·전사가 생기는 4단계 산출물이다.
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field


class MeetingCreated(BaseModel):
    """POST /api/meetings → 202 (PRD 12장)."""

    meeting_id: int
    task_id: str | None = None


class MeetingListItem(BaseModel):
    """목록 1행. 상태·진행률 표시에 필요한 값만."""

    id: int
    title: str | None = None
    meeting_date: date | None = None
    status: str
    progress_pct: int | None = None
    eta_sec: int | None = None
    chunk_done: int | None = None
    chunk_total: int | None = None
    duration_sec: int | None = None
    # QUEUED 일 때만 값이 있다 (PRD 6.2 "대기 n번째").
    queue_pos: int | None = None
    error: str | None = None
    created_at: datetime


class MeetingListPage(BaseModel):
    """keyset 페이지네이션 결과 (PRD 12장).

    next_cursor 가 null 이면 마지막 페이지다.
    """

    items: list[MeetingListItem]
    next_cursor: int | None = None


class MeetingStatus(BaseModel):
    """GET /api/meetings/{id}/status — 경량 폴링 응답 (PRD 12장).

    목록 폴링 5초 / 상세 폴링 2초가 이 응답만 반복해서 읽는다. 그래서 제목·요약
    같은 큰 필드를 넣지 않는다.
    """

    id: int
    status: str
    progress_pct: int | None = None
    eta_sec: int | None = None
    chunk_done: int | None = None
    chunk_total: int | None = None
    queue_pos: int | None = None
    # FAILED 면 폴링이 멈추므로 실패 이유를 이 응답으로 함께 내린다 (PRD 6.2).
    error: str | None = None


class ErrorDetail(BaseModel):
    """FastAPI HTTPException 의 기본 형태. 문서화 목적."""

    detail: str = Field(examples=["오디오 파일이 필요합니다."])
