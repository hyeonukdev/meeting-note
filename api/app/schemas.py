"""Pydantic 응답 스키마.

2단계의 3개 응답 + 4단계의 상세(`GET /api/meetings/{id}`)·수정(`PATCH`)
+ 5단계의 태그 마스터 CRUD·회의 태그(PRD 12장 "목록·상세 … 태그 포함").
"""

from __future__ import annotations

import re
from datetime import date, datetime

from pydantic import BaseModel, Field, field_validator

from app.models import (
    KIND_MULTI,
    TAG_KINDS,
    TAG_STATUS_CONFIRMED,
    TAG_STATUSES,
    strip_invisible,
)


class MeetingCreated(BaseModel):
    """POST /api/meetings → 202 (PRD 12장)."""

    meeting_id: int
    task_id: str | None = None


class MeetingTagOut(BaseModel):
    """회의에 붙은 태그 1건 (PRD 11장 `meeting_tags` + 표시에 필요한 마스터 정보).

    `option_id` 하나로 마스터 행을 가리키지만, 화면이 카테고리별로 묶어 그리려면
    카테고리 이름과 `kind` 가 필요하다. 태그 수는 회의당 한 자릿수라 조인 비용보다
    화면이 마스터를 따로 부르지 않는 이득이 크다.
    """

    option_id: int
    category_id: int
    category: str
    kind: str = KIND_MULTI
    value: str
    # 'llm' | 'human' — human 은 재처리가 덮어쓰지 않는다 (PRD 10.2).
    source: str = "llm"
    # 'confirmed' | 'suggested' — suggested 는 UI 에서 점선 + 승인/거절 (PRD 10.2).
    status: str = "confirmed"


class AudioLifecycle(BaseModel):
    """오디오 수명주기 (PRD D9 · 7단계). 목록·상세가 같은 필드를 쓴다.

    `audio_days_left` 를 **서버가 계산해 내려 준다.** 브라우저가 만료 시각으로 직접
    계산하면 PC 시계가 틀어진 만큼 `D-n` 이 어긋나고, 그 배지는 "언제 사라지는가"를
    알리는 유일한 장치다. 삭제 판정(`worker/cleanup.py`)과 같은 순수 함수
    (`app.models.audio_days_left`)를 쓰므로 화면과 실제 삭제가 어긋나지 않는다.
    """

    # 재생·재처리가 가능한가. 목록에서는 DB 만 보고(낙관적), 상세에서는 파일 존재까지 본다.
    audio_available: bool = False
    audio_expires_at: datetime | None = None
    audio_deleted_at: datetime | None = None
    # 남은 일수. 0 이면 다음 정리에서 지워진다. 만료 시각을 모르면 null.
    audio_days_left: int | None = None
    audio_bytes: int | None = None


class MeetingListItem(AudioLifecycle):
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
    # 확인 완료 토글 (PRD 12장 · 7단계). 목록에서도 표시해 어떤 회의가 아직 검토
    # 대기인지 한눈에 보이게 한다.
    reviewed: bool = False
    created_at: datetime
    tags: list[MeetingTagOut] = Field(default_factory=list)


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
    # 참석자 마스터에 없어 **비워진** 담당자 원문. 조용히 사라지면 사용자는 회의록에
    # 담당자가 원래 없었다고 믿는다 — 상세 화면이 이 값으로 경고를 띄운다(5단계 이월).
    owner_dropped: list[str] = Field(default_factory=list)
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


class MeetingDetail(AudioLifecycle):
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
    # 실제로 적용된 화자분리 백엔드 (PRD 11장 `meetings.diarization_backend`).
    # `speechbrain` | `none`(설정으로 끔) | `failed`(시도했으나 실패). 화면이
    # "화자분리를 했는가"를 사용자에게 말할 수 있는 유일한 근거다 — 실패는 PRD 6.2 에
    # 따라 `error` 를 남기지 않고 통과하므로, **이 필드가 갈라지지 않으면 실패의 흔적이
    # 어디에도 남지 않는다.**
    diarization_backend: str | None = None
    proc_sec: int | None = None
    created_at: datetime
    updated_at: datetime | None = None

    summary: SummaryOut | None = None
    transcript: TranscriptOut | None = None
    action_items: list[ActionItemOut] = Field(default_factory=list)
    tags: list[MeetingTagOut] = Field(default_factory=list)

    # "요약만 재시도"를 걸 수 있는가 (PRD D11). 전사본이 있으면 오디오가 7일 만료로
    # 사라진 뒤에도 가능하다 — 화면이 버튼을 켤지 끌지 판단하는 근거다.
    can_resummarize: bool = False


# ── 수명주기 조작 (7단계) ────────────────────────────────────────────────────


class MeetingReviewPut(BaseModel):
    """POST /api/meetings/{id}/review — 확인 완료 토글 (PRD 12장).

    값을 주면 그 값으로 정하고, 비우면 **뒤집는다**. 화면은 토글 버튼 하나지만,
    값을 명시할 수 있어야 같은 회의를 두 탭에서 열었을 때 의도한 상태로 맞출 수 있다.
    """

    reviewed: bool | None = None


class MeetingReviewOut(BaseModel):
    """확인 토글 응답. 상세 전체(전사본 수백 KB)를 다시 내리지 않는다."""

    id: int
    reviewed: bool


class MeetingAudioOut(AudioLifecycle):
    """DELETE /api/meetings/{id}/audio 응답. 갱신된 수명주기 상태만 돌려준다."""

    id: int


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


# ── 태그 마스터 CRUD (PRD 12장 · 5단계) ──────────────────────────────────────


_NAME_WS_RE = re.compile(r"\s+")


def _clean_name(value: str) -> str:
    """카테고리·항목 이름 정리. **보이지 않는 문자를 먼저 지운다.**

    `str.strip()` 만으로는 `\\x00` 이 남아 검증을 통과하고, 그 값이 psycopg 에서
    `DataError` 가 되어 **라우터의 `IntegrityError` 핸들러를 지나쳐 500** 이 된다
    (실측: `POST /api/tag-options {"value":"a\\x00b"}`). 제로폭 문자만 있는 값
    (`"\\u200b"`)도 여기서 빈 이름으로 판정되어 거부된다.

    줄바꿈·연속 공백도 한 칸으로 접는다. 이름은 한 줄로 표시되는 값이다.
    """
    name = _NAME_WS_RE.sub(" ", strip_invisible(value).strip())
    if not name:
        raise ValueError("이름은 비울 수 없습니다.")
    return name


class TagOptionOut(BaseModel):
    """항목 1개 (PRD 11장 `tag_options`)."""

    id: int
    category_id: int
    value: str
    aliases: list[str] = Field(default_factory=list)
    active: bool = True
    # 저장은 됐지만 사람이 알아야 하는 사실. **목록 조회에서는 항상 비어 있고**
    # 추가·수정 응답에만 담긴다. 지금 담기는 것은 별칭 충돌 하나다: 같은 카테고리에
    # `Word`/`word` 처럼 정규화 키가 겹치는 항목이 있으면 뒤엣것은 **어떤 표기로도
    # 자동 태깅에 붙지 않는다**(`worker/tagging.py::alias_map` 이 먼저 등록된 쪽만
    # 남긴다). 로그에만 남기면 등록한 사람은 영원히 모른다.
    warnings: list[str] = Field(default_factory=list)


class TagCategoryOut(BaseModel):
    """카테고리 1개 + 그 항목 전부 (PRD 11장 `tag_categories`).

    항목을 함께 실어 보낸다. `/settings/tags` 는 한 페이지에서 카테고리·항목을 모두
    다루므로(PRD 10.2) 화면이 카테고리 수만큼 요청을 더 보내게 만들 이유가 없다.
    """

    id: int
    name: str
    kind: str = KIND_MULTI
    sort: int | None = 0
    active: bool = True
    options: list[TagOptionOut] = Field(default_factory=list)
    # 위 `TagOptionOut.warnings` 와 같은 용도. `kind` 를 multi → single 로 바꿀 때
    # **이미 이 카테고리 태그를 2개 이상 가진 회의**가 있으면 그 회의의 태그 편집기가
    # 400 으로 막히므로(하나만 지정 가능), 몇 건이 영향을 받는지 알려 준다.
    warnings: list[str] = Field(default_factory=list)


class TagCategoryCreate(BaseModel):
    name: str
    kind: str = KIND_MULTI
    sort: int | None = 0

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _clean_name(v)

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in TAG_KINDS:
            raise ValueError(f"kind 는 {TAG_KINDS} 중 하나여야 합니다.")
        return v


class TagCategoryPatch(BaseModel):
    """준 필드만 덮는다. `active=false` 가 비활성화(PRD 16장 인수기준)다."""

    name: str | None = None
    kind: str | None = None
    sort: int | None = None
    active: bool | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return _clean_name(v) if v is not None else None

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str | None) -> str | None:
        if v is not None and v not in TAG_KINDS:
            raise ValueError(f"kind 는 {TAG_KINDS} 중 하나여야 합니다.")
        return v


class TagOptionCreate(BaseModel):
    category_id: int
    value: str
    # 별칭. enum 비교 **전에** 흡수된다 (PRD 11장 `aliases`, worker/tagging.py).
    aliases: list[str] = Field(default_factory=list)

    @field_validator("value")
    @classmethod
    def _value(cls, v: str) -> str:
        return _clean_name(v)


class TagOptionPatch(BaseModel):
    value: str | None = None
    aliases: list[str] | None = None
    active: bool | None = None

    @field_validator("value")
    @classmethod
    def _value(cls, v: str | None) -> str | None:
        return _clean_name(v) if v is not None else None


class MeetingTagPut(BaseModel):
    """PUT 본문의 태그 1건."""

    option_id: int
    # 'confirmed' = 사람이 확정한 것. 'suggested' = 아직 판단하지 않은 LLM 제안을
    # **그대로 남긴다**는 뜻이다.
    status: str = TAG_STATUS_CONFIRMED

    @field_validator("status")
    @classmethod
    def _status(cls, v: str) -> str:
        if v not in TAG_STATUSES:
            raise ValueError(f"status 는 {TAG_STATUSES} 중 하나여야 합니다.")
        return v


class MeetingTagsPut(BaseModel):
    """PUT /api/meetings/{id}/tags — 태그 지정·승인·거절 (PRD 12장).

    **주는 목록이 곧 이 회의의 최종 태그 집합**이다(PUT 의 의미).
      - 지정·승인 = `status='confirmed'` 로 포함 → `source='human'` 으로 저장되고,
        비활성 항목이면 마스터에 등록된다(`active=True` — PRD 10.2 "승인 시 등록")
      - 거절 = 목록에서 **뺀다**
      - 아직 판단하지 않은 제안 = `status='suggested'` 로 그대로 포함 →
        `source='llm'` 을 유지한다

    `status` 를 항목마다 받는 이유는 하나다. 제안이 2건일 때 그중 하나만 승인해도
    **나머지 제안이 함께 확정되거나 함께 사라지면 안 된다.** 상태 없는 id 목록으로는
    "확정"과 "아직 판단 안 함"을 구분할 방법이 없다.
    """

    tags: list[MeetingTagPut] = Field(default_factory=list)
