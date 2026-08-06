"""엔진 · 세션 · Base. DB 가 단일 진실 공급원이므로 접근 경로를 여기 하나로 모은다."""

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import DATABASE_URL

engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, future=True)


class Base(DeclarativeBase):
    """모든 ORM 모델의 공통 베이스."""


def init_db() -> None:
    """테이블 생성(idempotent). MVP 는 Alembic 없이 create_all 로 간다 (PRD 11장).

    모델 모듈을 함수 안에서 import 하는 이유: app.models 가 이 모듈의 Base 를
    가져가므로 최상단 import 는 순환이 된다. import 시점에 Base.metadata 에
    테이블이 등록되고, 그 다음 create_all 이 실제로 만든다.
    시드(app.seed)는 태그 마스터가 생기는 5단계에서 이 아래에 붙는다.
    """
    from app import models  # noqa: F401  (side effect: Base.metadata 에 테이블 등록)

    Base.metadata.create_all(bind=engine)


def get_session():
    """FastAPI 의존성. 요청 단위 세션."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
