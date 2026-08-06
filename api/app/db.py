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

    테이블 정의(app.models)와 시드(app.seed)는 2·5단계에서 붙는다. 그때
    이 함수 위에서 해당 모듈을 import 해 Base 에 등록시킨다.
    """
    Base.metadata.create_all(bind=engine)


def get_session():
    """FastAPI 의존성. 요청 단위 세션."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
