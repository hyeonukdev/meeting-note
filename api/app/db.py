"""엔진 · 세션 · Base. DB 가 단일 진실 공급원이므로 접근 경로를 여기 하나로 모은다."""

import logging

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import DATABASE_URL

log = logging.getLogger("meetingnote.db")

engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, future=True)

# `create_all` 이 못 하는 단 한 가지: **이미 있는 테이블에 새 컬럼 붙이기.**
#
#   MVP 는 Alembic 없이 간다(PRD 11장, Alembic 은 Phase 2). 그래서 models.py 는
#   "컬럼을 처음부터 PRD 전체로 정의한다"는 규칙을 지켜 왔고 4단계까지 이 보정이
#   필요 없었다. 5단계에서 딱 한 칸이 필요해졌다 — `summaries.owner_dropped`.
#   4단계 심사가 5단계 필수 이월로 못박은 "담당자 유실 가시화"가 API·UI 노출을
#   요구하고, 노출하려면 처리 시점에 알아낸 사실이 저장되어야 하기 때문이다.
#
#   대안은 `pg-data` 볼륨을 날려 재생성하는 것뿐인데, 그것은 기존 회의록을 지운다.
#   `ADD COLUMN IF NOT EXISTS` 는 PostgreSQL 9.6+ 에서 idempotent 하고 기존 행을
#   NULL 로 채운다(테이블 재작성 없음). 목록을 여기 한 곳에 고정해 두고, Phase 2 에
#   Alembic 이 들어오면 이 블록을 통째로 걷어낸다.
_ENSURE_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("summaries", "owner_dropped", "JSONB"),
)


class Base(DeclarativeBase):
    """모든 ORM 모델의 공통 베이스."""


def _ensure_columns() -> None:
    """`_ENSURE_COLUMNS` 의 컬럼이 없으면 붙인다 (idempotent)."""
    with engine.begin() as conn:
        for table, column, coltype in _ENSURE_COLUMNS:
            conn.execute(
                text(f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{column}" {coltype}')
            )


def init_db() -> None:
    """테이블 생성 + 컬럼 보정 + 태그 시드 (전부 idempotent) — PRD 11장.

    모델 모듈을 함수 안에서 import 하는 이유: app.models 가 이 모듈의 Base 를
    가져가므로 최상단 import 는 순환이 된다. import 시점에 Base.metadata 에
    테이블이 등록되고, 그 다음 create_all 이 실제로 만든다.
    """
    from app import models  # noqa: F401  (side effect: Base.metadata 에 테이블 등록)
    from app.seed import seed_tags

    Base.metadata.create_all(bind=engine)
    _ensure_columns()

    session = SessionLocal()
    try:
        made = seed_tags(session)
    finally:
        session.close()
    if made["categories"]:
        log.info("태그 시드 삽입 %s", made)


def get_session():
    """FastAPI 의존성. 요청 단위 세션."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
