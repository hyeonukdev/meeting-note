"""ORM 모델 — PRD 11장 그대로.

MVP 는 Alembic 없이 `create_all` 로 스키마를 만든다(PRD 11장 마지막 줄). 따라서
**컬럼은 처음부터 PRD 전체를 정의한다.** 나중에 컬럼을 덧붙이려면 `create_all` 이
기존 테이블을 수정하지 않으므로 손으로 ALTER 를 치거나 볼륨을 날려야 하는데,
그것이 마이그레이션 도구 없는 MVP 에서 가장 위험한 작업이다. 지금 쓰지 않는
컬럼(`proc_sec`, `diarization_backend` 등)에는 어느 단계가 채우는지 주석을 남겼다.

태그 3테이블(`tag_categories`, `tag_options`, `meeting_tags`)은 5단계에서 이 파일 아래쪽에
추가되었다. **새 테이블**이므로 `create_all` 이 그대로 만든다 — 반면 5단계가 필요로 한
`summaries.owner_dropped` 는 **기존 테이블의 새 컬럼**이라 `create_all` 이 만들지 못한다.
그 한 칸만 `app/db.py` 의 `_ensure_columns()` 가 보정한다(사유는 그쪽 주석).
"""

from __future__ import annotations

import os
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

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
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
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

# ── 태그 체계 상수 (PRD 10·11장) ─────────────────────────────────────────────

# tag_categories.kind — 회의 1건에 항목을 몇 개까지 붙일 수 있는가 (PRD 10.2).
KIND_SINGLE = "single"
KIND_MULTI = "multi"
TAG_KINDS = (KIND_SINGLE, KIND_MULTI)

# meeting_tags.source — 'human' 은 재처리 시 LLM 이 덮어쓰지 못한다 (PRD 10.2).
TAG_SOURCE_LLM = "llm"
TAG_SOURCE_HUMAN = "human"
TAG_SOURCES = (TAG_SOURCE_LLM, TAG_SOURCE_HUMAN)

# meeting_tags.status — 마스터에 있던 값은 confirmed, 신규 값은 suggested (PRD 10.2).
TAG_STATUS_CONFIRMED = "confirmed"
TAG_STATUS_SUGGESTED = "suggested"
TAG_STATUSES = (TAG_STATUS_CONFIRMED, TAG_STATUS_SUGGESTED)

# 시드 카테고리 이름 (PRD 10.1). **이름이 곧 식별자다** — 코드가 특별 취급하는 카테고리
# (참석자 → owner enum, 회의 유형 → 제목 자동 생성, 제품·프로젝트 → initial_prompt)를
# 이름으로 찾기 때문이다. 사용자가 이름을 바꾸면 그 특별 취급만 조용히 꺼지고,
# 카테고리 자체는 일반 태그로 정상 동작한다 — 이름 변경이 기능을 깨뜨리지 않는다.
CAT_PARTICIPANT = "참석자"
CAT_PRODUCT = "제품"
CAT_MEETING_TYPE = "회의 유형"
CAT_PROJECT = "프로젝트/에픽"
CAT_RELEASE = "릴리스/스프린트"

_WS_RE = re.compile(r"\s+")

# NUL 을 포함한 제어문자. `\t`·`\n`·`\r` 은 공백으로 취급해 `_WS_RE` 가 접도록 남긴다.
#
#   `str.strip()` 은 `\x00` 을 지우지 않는다. 그대로 통과하면 psycopg 가
#   `DataError: PostgreSQL text fields cannot contain NUL (0x00) bytes` 를 던지는데,
#   라우터는 `IntegrityError` 만 잡으므로 **검증을 통과한 값이 500 이 된다**(실측:
#   `POST /api/tag-options {"value":"a\x00b"}`). 입력 정리 단계에서 지운다.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 제로폭·양방향 서식 문자. **눈에 보이지 않으면서 문자열을 다르게 만든다.**
#   실측: `alias_key("회​고") != alias_key("회고")` 라 UNIQUE(category_id, value)
#   를 우회한 중복 항목이 둘 다 동적 enum 에 실린다. 사람은 화면에서 구별할 수 없다.
#   코드포인트를 숫자로 적는다 — 소스에 보이지 않는 문자를 직접 넣으면 이 줄을
#   편집하는 사람이 무엇이 지워지는지 알 수 없다.
_ZERO_WIDTH_RE = re.compile(
    "[%s]"
    % "".join(
        chr(cp)
        for cp in (
            *range(0x200B, 0x2010),  # 제로폭 공백·접합·방향 표시
            *range(0x202A, 0x202F),  # 양방향 서식
            *range(0x2060, 0x2065),  # word joiner 등
            0xFEFF,  # BOM
        )
    )
)


def strip_invisible(text) -> str:
    """보이지 않는 문자(제어문자·제로폭)를 지운다. 표시용 문자열에도 그대로 쓴다.

    지우기만 하고 정규화(NFKC)·대소문자 접기는 하지 않는다 — 저장되는 값은 사용자가
    입력한 표기 그대로여야 하고, 대조용 정규화는 `alias_key` 의 몫이다.
    """
    return _ZERO_WIDTH_RE.sub("", _CONTROL_RE.sub("", str(text or "")))


def alias_key(text) -> str:
    """태그값·담당자 이름을 **대조**할 때 쓰는 키. 표기 차이(공백·대소문자)만 흡수한다.

    이 함수가 `app/` 에 있는 이유는 **api 와 worker 가 같은 정규화를 써야 하기 때문**이다.
    worker 는 별칭 표를 만들고(`worker/tagging.py::alias_map`) 요약 결과를 대조하며,
    api 는 업로드 draft 와 태그 지정 요청을 같은 기준으로 맞춘다. 두 곳이 서로 다른
    정규화를 쓰면 표가 있는데도 조회가 빗나가고, 그 증상은 "별칭을 등록했는데 안 먹는다"
    라는 재현 어려운 버그로 나타난다. api 이미지는 `worker/` 를 담지 않으므로
    (`api/Dockerfile` 은 `app` 만 COPY) 공유 지점은 여기뿐이다.

    문장부호를 지우지 않는 것이 `worker/summarize.py::_norm_key`(중복 판정용)와의
    차이다. 태그값·이름에는 `C++`·`v1.2` 처럼 부호가 의미를 갖는 것이 있고, 그것을
    지우면 서로 다른 항목이 같은 키가 된다.

    **NFKC 정규화와 보이지 않는 문자 제거를 먼저 한다.** 하지 않으면 전각
    `ＰathQuant` 와 `PathQuant`, 제로폭이 낀 `회​고` 와 `회고` 가 서로 다른 키가 되어
    `UNIQUE(category_id, value)` 를 우회한 중복 항목이 둘 다 동적 enum 에 실린다.
    사람은 화면에서 그 둘을 구별할 수 없으므로 원인을 찾을 수 없는 버그가 된다.
    """
    normalized = unicodedata.normalize("NFKC", strip_invisible(text))
    return _WS_RE.sub(" ", normalized.strip()).casefold()


# 전사 `initial_prompt` 에 나열할 고유명사 카테고리 (PRD 9.5).
# 사람 이름(참석자)은 넣지 않는다 — Whisper 의 initial_prompt 는 문맥 힌트라 사람 이름을
# 나열하면 없는 이름을 만들어 넣는 쪽으로도 작용한다. 오인식이 관측된 것은 제품·회사명이다
# (3단계 실측: `한글과컴퓨터` → `h5`).
PROPER_NOUN_CATEGORIES = (CAT_PRODUCT, CAT_PROJECT)

# 제목·회의일자는 사용자가 보는 "회의 날짜"여야 한다. 컨테이너 TZ 가 UTC 이므로
# UTC 자정 이후(한국 09시 이전)에 올린 회의가 전날로 기록되는 것을 막기 위해
# 날짜 계산에만 KST 를 쓴다. 타임스탬프 컬럼은 timestamptz(절대시각) 그대로 둔다.
KST = timezone(timedelta(hours=9))


def today_kst() -> date:
    """한국 기준 오늘 날짜."""
    return datetime.now(KST).date()


# 회의 유형을 모를 때 제목에 쓰는 말. `auto_title(day)` 와 `auto_title(day, 유형)` 이
# 만든 제목을 구분하는 기준이기도 하다 — 워커가 자동 태깅으로 회의 유형을 알아낸 뒤
# **아직 기본 제목인 회의만** 덮어쓰기 위해 이 값이 필요하다.
DEFAULT_TITLE_LABEL = "회의"


def auto_title(day: date, meeting_type: str | None = None) -> str:
    """제목 자동 생성 — `2026-08-06 주간 정례` (PRD 10.3).

    회의 유형은 태그이므로 (1) 업로드 draft 에 들어 있으면 그때, (2) 없으면 자동
    태깅이 회의 유형을 확정한 뒤에 채워진다. 둘 다 없으면 `2026-08-06 회의`.
    """
    label = (meeting_type or "").strip() or DEFAULT_TITLE_LABEL
    return f"{day.isoformat()} {label}"


# ── 업로드 형식 (PRD 12장) ───────────────────────────────────────────────────
#
#   오디오가 아닌 파일이 202 로 접수되면 45~80분짜리 큐를 한 바퀴 돌고 나서야 워커의
#   ffmpeg 가 FAILED 를 낸다(5단계 spec-reviewer 지적). 업로드 시점에 한 번 걸러
#   그 왕복을 없앤다.
#
#   **관대하게 판정한다.** 이 검사의 목적은 `.pdf`·`.txt` 오선택을 되돌려 주는 것이지
#   형식을 심사하는 것이 아니다 — 실제 컨테이너 판별은 ffmpeg 가 내용으로 한다.
#   그래서 (1) `audio/*`·`video/*` 는 전부 통과시키고(파라미터가 붙은
#   `audio/webm;codecs=opus` 포함 — MediaRecorder 가 이 형태로 보낸다),
#   (2) 브라우저·도구가 형식을 모를 때 쓰는 일반 타입도 통과시키며,
#   (3) 타입이 엉뚱해도 **확장자가 오디오면** 통과시킨다.
#   판정 함수가 `app/` 에 있는 이유는 `alias_key` 와 같다: api 가 쓰고 worker 컨테이너
#   에서 회귀 테스트가 검증하는데, worker 이미지에는 fastapi 가 없다.
AUDIO_UPLOAD_MIME_PREFIXES = ("audio/", "video/")

# 내용을 모를 때 브라우저·curl·프록시가 붙이는 타입. 막으면 정상 업로드가 막힌다.
GENERIC_UPLOAD_MIME_TYPES = (
    "",
    "application/octet-stream",
    "binary/octet-stream",
    "application/ogg",
    "application/x-ogg",
    "application/mp4",
)

# 확장자 폴백. ffmpeg 가 읽을 수 있는 흔한 오디오·영상 컨테이너.
AUDIO_UPLOAD_EXTENSIONS = (
    "webm", "wav", "m4a", "mp3", "ogg", "oga", "opus", "flac", "aac", "wma",
    "amr", "3gp", "mp4", "mov", "mkv", "mpga", "caf", "aiff", "aif",
)


def is_audio_upload(content_type, filename=None) -> bool:
    """오디오로 볼 수 있는 업로드인가 (위 주석의 관대한 3단 판정)."""
    mime = str(content_type or "").split(";")[0].strip().lower()
    if mime.startswith(AUDIO_UPLOAD_MIME_PREFIXES) or mime in GENERIC_UPLOAD_MIME_TYPES:
        return True
    _, _, ext = str(filename or "").rpartition(".")
    return ext.strip().lower() in AUDIO_UPLOAD_EXTENSIONS


# ── 오디오 수명주기 (PRD D9 · 7단계) ─────────────────────────────────────────
#
#   **판정을 순수 함수로 떼어 둔다.** 7단계에서 처음으로 데이터를 지우는 코드가
#   들어오는데(beat 7일 삭제 · 고아 wav · 좌초 회수 · DELETE), 삭제 대상 선정이
#   틀리면 사용자의 회의 녹음이 사라진다. 되돌릴 수 없는 종류의 실수이므로 선정
#   규칙은 DB·파일시스템 없이 단독으로 테스트할 수 있어야 한다.
#
#   `alias_key` 와 같은 이유로 이 함수들이 `app/` 에 있다: **api 와 worker 가 같은
#   규칙을 써야 한다.** api 는 `D-n` 배지와 스트리밍 404 판정에, worker 의
#   `cleanup.py` 는 실제 삭제 대상 선정에 쓴다. 두 곳이 어긋나면 화면에 `D-3` 이
#   떠 있는 오디오가 이미 지워져 있는 상태가 생긴다. api 이미지는 `worker/` 를
#   담지 않으므로(`api/Dockerfile` 은 `app` 만 COPY) 공유 지점은 여기뿐이다.

_DAY_SEC = 24 * 3600


def audio_days_left(audio_expires_at: datetime | None, now: datetime | None = None) -> int | None:
    """오디오 잔여일(`D-n` 배지). 만료 시각을 모르면 None, 이미 지났으면 0.

    올림(ceil)이다. 업로드 직후 `now = expires - 7일 + 몇 시간` 이므로 내림을 쓰면
    올린 당일에 `D-6` 이 떠서 사용자가 하루를 손해 본 것처럼 읽는다.
    """
    if audio_expires_at is None:
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    remaining = (audio_expires_at - now).total_seconds()
    if remaining <= 0:
        return 0
    return int(-(-remaining // _DAY_SEC))  # ceil


def is_audio_expired(
    audio_key: str | None,
    audio_deleted_at: datetime | None,
    audio_expires_at: datetime | None,
    now: datetime | None = None,
) -> bool:
    """이 회의의 원본 오디오를 지울 때가 되었는가 (PRD D9 "원본 7일 보관 후 자동 삭제").

    네 가지를 모두 만족해야 참이다 — **하나라도 모르면 지우지 않는다.**
      1. 아직 오디오가 있다(`audio_key`)
      2. 이미 지워지지 않았다(`audio_deleted_at is None`)
      3. 만료 시각을 안다(`audio_expires_at is not None`)
      4. 그 시각이 지났다

    3번이 특히 중요하다. 만료 시각이 비어 있는 행(수동으로 넣었거나 이전 스키마)을
    "만료된 것으로 간주"하면 **업로드 직후의 녹음이 첫 beat 에 삭제된다.** 모르는
    것은 지우지 않는 쪽으로 기운다.
    """
    if not audio_key or audio_deleted_at is not None or audio_expires_at is None:
        return False
    if now is None:
        now = datetime.now(timezone.utc)
    return audio_expires_at <= now


def audio_file_path(audio_key: str | None, audio_dir: str | Path) -> Path | None:
    """`audio_key` → 실제 파일 경로. 키가 없으면 None. (8단계 이월 — 7단계 spec)

    **`os.path.basename` 을 반드시 거친다.** `audio_key` 는 서버가 만든 값이고
    (`00000061.webm`) 확장자도 `_EXT_RE` 로 걸러지므로 지금은 도달할 수 없는 경로다.
    그럼에도 헬퍼로 묶은 이유는 **비대칭이 위험하기 때문**이다: 라우터의 `_audio_path`
    에는 basename 가드가 있는데 **실제로 파일을 지우는 `cleanup.expire_audio` 에는
    없었다.** "모르면 지우지 않는다"를 표방하는 모듈에서 읽는 쪽만 방어하는 것은
    다음에 손대는 사람을 오해시킨다. 한 함수로 모으면 어긋날 자리가 사라진다.

    api 도 worker 도 이 함수를 쓴다. `audio_days_left` 와 같은 이유로 자리는 `app/` 이다
    (api 이미지는 `worker/` 를 담지 않는다).
    """
    if not audio_key:
        return None
    return Path(audio_dir) / os.path.basename(audio_key)


def audio_available(audio_key: str | None, audio_deleted_at: datetime | None) -> bool:
    """DB 만 보고 판단하는 오디오 존재 여부 (목록 배지용).

    파일시스템까지 확인하지 않는다 — 목록 20행마다 stat 을 때릴 이유가 없다.
    실제 재생 경로(`GET /api/meetings/{id}/audio`)는 파일 존재까지 확인하고 404 를
    내므로, 이 값이 낙관적으로 틀려도 사용자는 안내 문구를 보게 된다.
    """
    return bool(audio_key) and audio_deleted_at is None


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
    # 8단계: `speechbrain`(적용) | `none`(DIARIZATION=none 으로 끔) | `failed`(시도했으나
    # 실패 — 라벨 없이 통과). **`none` 과 `failed` 를 합치지 않는다** — 합치면 화면이
    # 실패한 회의를 "화자분리를 하지 않음"으로 단정한다(worker/diarize.py 참조).
    diarization_backend: Mapped[str | None] = mapped_column(Text)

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
    tags: Mapped[list[MeetingTag]] = relationship(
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

    # 5단계 추가 — **PRD 11장 스키마에 없는 유일한 컬럼이다.** 참석자 마스터에 없어
    # 비워진 담당자 원문 목록(`["민수님", "철수"]`). 4단계 심사가 5단계 필수 이월로
    # 못박은 항목("유실 가시화")이 API·UI 노출을 요구하는데, 노출하려면 어딘가에
    # 남아야 하고 남길 자리가 PRD 11장에 없었다. 조용히 사라지는 것이 원래 결함이므로
    # 컬럼 한 칸을 늘리는 쪽을 택했다. `create_all` 은 기존 테이블에 컬럼을 붙이지
    # 못하므로 `app/db.py` 의 `_ensure_columns()` 가 보정한다.
    owner_dropped: Mapped[list | None] = mapped_column(JSONB)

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


# ── 태그 3테이블 (PRD 11장 · 5단계) ──────────────────────────────────────────
#
#   카테고리 추가·삭제는 **데이터 입력이며 스키마 변경이 아니다**(PRD 10.1). 그래서
#   카테고리를 컬럼이 아니라 행으로 둔다 — 항목을 언제든 추가·수정할 수 있어야 한다는
#   것이 D7 의 요구사항이다. 자유 태그 카테고리는 만들지 않는다(체계가 빠르게 무너진다).


class TagCategory(Base):
    """태그 카테고리. 시드 5종(PRD 10.1)으로 시작하고 사용자가 추가·수정한다."""

    __tablename__ = "tag_categories"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # 'single' | 'multi' — 회의 1건에 1개만 붙는지 여러 개 붙는지 (PRD 10.2).
    kind: Mapped[str] = mapped_column(Text, nullable=False, server_default=KIND_MULTI)
    sort: Mapped[int | None] = mapped_column(SmallInteger, server_default="0")
    # 비활성 카테고리는 자동 태깅·동적 enum·관리 UI 선택지에서 빠지지만, 이미 붙은
    # 태그는 남는다 — 과거 회의록의 분류를 지우지 않는 것이 비활성화의 의미다.
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    options: Mapped[list[TagOption]] = relationship(
        back_populates="category",
        cascade="all, delete-orphan",
        order_by="TagOption.value",
    )

    __table_args__ = (Index("ix_tag_categories_sort", "sort", "id"),)

    def __repr__(self) -> str:
        return f"<TagCategory {self.name!r} kind={self.kind}>"


class TagOption(Base):
    """카테고리 안의 항목 1개.

    `aliases` 는 **enum 비교 전에 흡수**되는 별칭 목록이다(PRD 11장이 이 컬럼을 둔 이유).
    `민수님`·`김민수` 를 `민수` 로 되돌리는 자리이며, 4단계 심사가 담당자 유실의
    해법으로 지목한 지정석이다. 별칭을 흡수하는 코드는 두 곳뿐이다 —
    태그값은 `worker/tagging.py::resolve_option`, 담당자는
    `worker/summarize.py::resolve_owner`(별칭 → 존칭 제거 → 별칭 재조회 → enum 비교).

    `active=False` 의 의미가 두 가지라 헷갈리기 쉬워 여기 적어 둔다.
      1. 관리자가 비활성화한 마스터 항목 — 더 이상 제안되지 않지만 기록은 남는다.
      2. LLM 이 제안했으나 아직 승인되지 않은 신규 값 — `meeting_tags.status='suggested'`
         와 짝을 이룬다. PRD 10.2 의 "승인 시 tag_options 에 등록"을 이렇게 구현했다:
         **행은 미리 만들되 `active=False` 로 두고, 승인이 `active=True` 로 올린다.**
         `meeting_tags` 의 PK 가 `(meeting_id, option_id)` 라 행 없이는 제안을 저장할
         곳이 아예 없기 때문이다.
    두 경우를 구분하지 않으므로 **거절된 제안 행을 자동으로 지우지 않는다.** 지우는
    규칙을 넣으면 "관리자가 방금 비활성화한, 아직 아무 회의에도 안 붙은 항목"이 같은
    조건에 걸려 사라진다. 정리는 `/settings/tags` 에서 사람이 한다.
    """

    __tablename__ = "tag_options"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    category_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("tag_categories.id", ondelete="CASCADE"), nullable=False
    )
    value: Mapped[str] = mapped_column(Text, nullable=False)
    aliases: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    category: Mapped[TagCategory] = relationship(back_populates="options")

    __table_args__ = (
        UniqueConstraint("category_id", "value", name="uq_tag_options_category_value"),
    )

    def __repr__(self) -> str:
        return f"<TagOption {self.value!r} active={self.active}>"


class MeetingTag(Base):
    """회의 ↔ 항목 연결. PK 가 `(meeting_id, option_id)` 이므로 같은 항목이 두 번 붙지 않는다.

    `source='human'` 행은 재처리 시 LLM 이 덮어쓰지 못한다(PRD 10.2). 이 규칙이 없으면
    재처리 한 번에 사람이 고친 태그가 전부 사라진다 — 인수기준 항목이다.
    """

    __tablename__ = "meeting_tags"

    meeting_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("meetings.id", ondelete="CASCADE"),
        primary_key=True,
    )
    option_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("tag_options.id", ondelete="CASCADE"),
        primary_key=True,
    )
    source: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=TAG_SOURCE_LLM
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=TAG_STATUS_CONFIRMED
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    meeting: Mapped[Meeting] = relationship(back_populates="tags")
    option: Mapped[TagOption] = relationship()

    def __repr__(self) -> str:
        return (
            f"<MeetingTag meeting={self.meeting_id} option={self.option_id} "
            f"{self.source}/{self.status}>"
        )
