"""Pydantic 응답 스키마.

2단계의 3개 응답 + 4단계의 상세(`GET /api/meetings/{id}`)·수정(`PATCH`)을 둔다.
태그 필드(PRD 12장 "목록·상세 … 태그 포함")는 태그 테이블이 생기는 5단계에서 추가한다 —
지금 넣으면 항상 빈 배열이라 UI 가 "태그가 없다"와 "태그 기능이 없다"를 구분할 수 없다.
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


# ── 상세 (4단계) ─────────────────────────────────────────────────────────────


class DiscussionItem(BaseModel):
    """주요 논의 1건 (PRD 9.4 discussion)."""

    topic: str = ""
    detail: str = ""


class ActionItemOut(BaseModel):
    """액션 아이템 1건. `owner`/`due_date` 는 전사에 근거가 없으면 비어 있다(PRD 9.4)."""

    id: int
    content: str | None = None
    owner: str | None = None
    due_date: str | None = None
    done: bool = False
    # 'llm' | 'human' — 사람이 손댄 행은 재요약이 지우지 않는다.
    source: str = "llm"


class SummaryOut(BaseModel):
    """요약 본문 (PRD 11장 summaries)."""

    summary_md: str | None = None
    discussion: list[DiscussionItem] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    next_agenda: list[str] = Field(default_factory=list)
    project_notes: list[str] = Field(default_factory=list)
    edited: bool = False
    updated_at: datetime | None = None


class TranscriptSegment(BaseModel):
    """전사 세그먼트. `speaker` 는 화자분리(8단계) 전까지 항상 null 이다(PRD 11장)."""

    start: float | None = None
    end: float | None = None
    text: str = ""
    speaker: str | None = None


class TranscriptOut(BaseModel):
    full_text: str | None = None
    segments: list[TranscriptSegment] = Field(default_factory=list)


class MeetingDetail(BaseModel):
    """GET /api/meetings/{id} — 요약 + 전사 + 액션아이템 (PRD 12장).

    처리 중인 회의도 이 응답으로 열린다(`summary`/`transcript` 가 null). 상세 화면은
    2초마다 경량 `/status` 만 폴링하고, 상태가 끝나면 이 응답을 한 번 더 받는다 —
    수 MB 전사본을 2초마다 다시 내리지 않기 위한 분리다(PRD 6.3).
    """

    id: int
    title: str | None = None
    meeting_date: date | None = None
    status: str
    progress_pct: int | None = None
    eta_sec: int | None = None
    chunk_done: int | None = None
    chunk_total: int | None = None
    duration_sec: int | None = None
    queue_pos: int | None = None
    error: str | None = None
    reviewed: bool = False
    stt_model: str | None = None
    llm_model: str | None = None
    proc_sec: int | None = None
    created_at: datetime
    updated_at: datetime | None = None

    summary: SummaryOut | None = None
    transcript: TranscriptOut | None = None
    action_items: list[ActionItemOut] = Field(default_factory=list)


# ── 수정 (PATCH · 4단계) ─────────────────────────────────────────────────────


class SummaryPatch(BaseModel):
    """요약 수정 본문. 준 필드만 덮는다(부분 수정)."""

    summary_md: str | None = None
    discussion: list[DiscussionItem] | None = None
    decisions: list[str] | None = None
    next_agenda: list[str] | None = None
    project_notes: list[str] | None = None


class ActionItemPatch(BaseModel):
    """액션 아이템 1건(수정 요청). id 가 없으므로 목록 전체를 사람 기준으로 갈아낀다."""

    content: str
    owner: str | None = None
    due_date: str | None = None
    done: bool = False


class MeetingPatch(BaseModel):
    """PATCH /api/meetings/{id} — 제목·요약·액션아이템 수정 (PRD 12장).

    `summary` 나 `action_items` 를 주면 `summaries.edited = true` 가 된다. 이 표시가
    있어야 7단계의 "요약만 재시도"가 사람이 손본 회의를 덮어쓰기 전에 경고할 수 있다.
    """

    title: str | None = None
    summary: SummaryPatch | None = None
    # 주면 **전체를 교체**한다(`source='human'`). 부분 수정용 id 기반 API 는 액션아이템
    # 체크박스가 붙는 Phase 2 몫이다 — 지금 id 를 노출하고 부분 갱신까지 만들면 UI 없이
    # 검증할 수 없는 경로가 늘어난다.
    action_items: list[ActionItemPatch] | None = None
