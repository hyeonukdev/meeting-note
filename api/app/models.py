"""ORM 모델 — PRD 11장 그대로.

MVP 는 Alembic 없이 `create_all` 로 스키마를 만든다(PRD 11장 마지막 줄). 따라서
**컬럼은 처음부터 PRD 전체를 정의한다.** 나중에 컬럼을 덧붙이려면 `create_all` 이
기존 테이블을 수정하지 않으므로 손으로 ALTER 를 치거나 볼륨을 날려야 하는데,
그것이 마이그레이션 도구 없는 MVP 에서 가장 위험한 작업이다. 지금 쓰지 않는
컬럼(`proc_sec`, `diarization_backend` 등)에는 어느 단계가 채우는지 주석을 남겼다.

태그 3테이블(`tag_categories`, `tag_options`, `meeting_tags`)은 5단계 산출물이다.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

# ── 상태값 (PRD 6.2) ─────────────────────────────────────────────────────────
STATUS_QUEUED = "QUEUED"
STATUS_NORMALIZING = "NORMALIZING"
STATUS_TRANSCRIBING = "TRANSCRIBING"
STATUS_DIARIZING = "DIARIZING"
STATUS_TRANSCRIBED = "TRANSCRIBED"
STATUS_SUMMARIZING = "SUMMARIZING"
STATUS_DONE = "DONE"
STATUS_FAILED = "FAILED"

ALL_STATUSES = (
    STATUS_QUEUED,
    STATUS_NORMALIZING,
    STATUS_TRANSCRIBING,
    STATUS_DIARIZING,
    STATUS_TRANSCRIBED,
    STATUS_SUMMARIZING,
    STATUS_DONE,
    STATUS_FAILED,
)

# 폴링을 멈춰도 되는 상태 (PRD 6.3). TRANSCRIBED 는 요약으로 이어지므로 종료가 아니다.
TERMINAL_STATUSES = (STATUS_DONE, STATUS_FAILED)

# 제목·회의일자는 사용자가 보는 "회의 날짜"여야 한다. 컨테이너 TZ 가 UTC 이므로
# UTC 자정 이후(한국 09시 이전)에 올린 회의가 전날로 기록되는 것을 막기 위해
# 날짜 계산에만 KST 를 쓴다. 타임스탬프 컬럼은 timestamptz(절대시각) 그대로 둔다.
KST = timezone(timedelta(hours=9))


def today_kst() -> date:
    """한국 기준 오늘 날짜."""
    return datetime.now(KST).date()


class Meeting(Base):
    """회의 1건. 상태 머신의 주체이며 목록·폴링의 단일 진실 공급원이다."""

    __tablename__ = "meetings"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    title: Mapped[str | None] = mapped_column(Text)
    meeting_date: Mapped[date | None] = mapped_column(Date)

    # ── 오디오 ───────────────────────────────────────────────────────────────
    audio_key: Mapped[str | None] = mapped_column(Text)  # AUDIO_DIR 기준 파일명
    audio_bytes: Mapped[int | None] = mapped_column(BigInteger)
    audio_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    audio_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )  # 업로드 + AUDIO_RETENTION_DAYS. 실제 삭제는 7단계 beat

    language: Mapped[str | None] = mapped_column(Text, server_default="ko")
    duration_sec: Mapped[int | None] = mapped_column(Integer)  # 3단계 ffprobe

    # ── 상태·진행률 ──────────────────────────────────────────────────────────
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=STATUS_QUEUED)
    progress_pct: Mapped[int | None] = mapped_column(SmallInteger, server_default="0")
    eta_sec: Mapped[int | None] = mapped_column(Integer)  # 3·4단계 산출, 9단계 계수 학습
    chunk_done: Mapped[int | None] = mapped_column(SmallInteger)  # 4단계 요약 k
    chunk_total: Mapped[int | None] = mapped_column(SmallInteger)  # 4단계 요약 m

    reviewed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )  # 7단계 확인 완료 토글

    # ── 처리 메타 ────────────────────────────────────────────────────────────
    task_id: Mapped[str | None] = mapped_column(Text)
    stt_model: Mapped[str | None] = mapped_column(Text)  # 3단계
    llm_model: Mapped[str | None] = mapped_column(Text)  # 4단계
    proc_sec: Mapped[int | None] = mapped_column(Integer)  # 9단계 ETA 계수 학습용 실측
    diarization_backend: Mapped[str | None] = mapped_column(
        Text
    )  # 8·10단계: speechbrain|pyannote|none

    error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    transcript: Mapped[Transcript | None] = relationship(
        back_populates="meeting", uselist=False, cascade="all, delete-orphan"
    )
    summary: Mapped[Summary | None] = relationship(
        back_populates="meeting", uselist=False, cascade="all, delete-orphan"
    )
    action_items: Mapped[list[ActionItem]] = relationship(
        back_populates="meeting", cascade="all, delete-orphan"
    )

    __table_args__ = (
        # 대기열 순번 계산(PRD 6.4)과 목록 정렬이 쓰는 유일한 조합 인덱스.
        Index("ix_meetings_status_created_at", "status", "created_at"),
    )

    def __repr__(self) -> str:  # 로그 가독성용
        return f"<Meeting id={self.id} status={self.status}>"


class Transcript(Base):
    """전사 결과. 3단계에서 채운다. 회의 1건당 1행(UNIQUE)."""

    __tablename__ = "transcripts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("meetings.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    full_text: Mapped[str | None] = mapped_column(Text)
    # [{start, end, text, speaker}] — speaker 는 8단계 화자분리 전까지 없다.
    segments: Mapped[list | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    meeting: Mapped[Meeting] = relationship(back_populates="transcript")


class Summary(Base):
    """refine 요약 결과. 4단계에서 채운다. 회의 1건당 1행(UNIQUE)."""

    __tablename__ = "summaries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("meetings.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    summary_md: Mapped[str | None] = mapped_column(Text)
    discussion: Mapped[list | None] = mapped_column(JSONB)  # [{topic, detail}]
    decisions: Mapped[list | None] = mapped_column(JSONB)  # ["..."]
    next_agenda: Mapped[list | None] = mapped_column(JSONB)  # ["..."]
    project_notes: Mapped[list | None] = mapped_column(JSONB)  # ["..."]
    edited: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )  # 사람이 수정하면 true (PRD 12장 PATCH)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    meeting: Mapped[Meeting] = relationship(back_populates="summary")


class ActionItem(Base):
    """액션 아이템. 4단계 요약이 채우고 사람이 수정할 수 있다(source 로 구분)."""

    __tablename__ = "action_items"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False
    )
    content: Mapped[str | None] = mapped_column(Text)
    # owner 는 참석자 태그 마스터의 동적 enum 으로만 채운다(PRD 9.4) — 5단계.
    owner: Mapped[str | None] = mapped_column(Text)
    due_date: Mapped[str | None] = mapped_column(Text)  # "다음 주" 같은 자유 표현 허용
    done: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    source: Mapped[str] = mapped_column(Text, nullable=False, server_default="llm")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    meeting: Mapped[Meeting] = relationship(back_populates="action_items")

    __table_args__ = (Index("ix_action_items_meeting_id", "meeting_id"),)
