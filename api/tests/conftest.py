"""회귀 테스트 공통 설비.

실행 방법 (Ollama·GPU 를 쓰지 않는다 — 순수 함수와 DB 만 돈다)
────────────────────────────────────────────────────────────────────────────────
    docker compose exec worker pip install pytest        # 최초 1회 (이미지 재빌드 없음)
    docker compose exec worker python -m pytest /srv/tests -q

`api/tests` 는 worker 컨테이너에 `/srv/tests` 로 읽기 전용 마운트되어 있다
(`docker-compose.yml`). worker 이미지에는 `app/` 과 `worker/` 가 모두 들어 있어 두
패키지를 한 자리에서 검증할 수 있는 유일한 컨테이너다.

**pytest 를 `requirements-worker.txt` 에 넣지 않은 이유**: 그 파일을 건드리면 이미지
재빌드가 pip 해석을 다시 돌려 `faster-whisper`·`speechbrain` 같은 **버전 고정이 없는**
의존성이 조용히 바뀔 수 있다. 검증된 전사 파이프라인을 테스트 도구 하나 때문에
흔들지 않는다. 컨테이너를 다시 만들면 위 `pip install` 을 한 번 더 하면 된다.

테스트 DB
────────────────────────────────────────────────────────────────────────────────
운영 DB(`notes`)를 건드리지 않는다. 같은 db 컨테이너 안에 `notes_test` 를 만들어 쓰고,
테스트마다 모든 테이블을 비운다. 사내 `rag-postgres` 와는 인스턴스 자체가 다르다.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, delete, text
from sqlalchemy.orm import sessionmaker

from app.config import DATABASE_URL

TEST_DB_NAME = "notes_test"


def _swap_database(url: str, name: str) -> str:
    head, _, _ = url.rpartition("/")
    return f"{head}/{name}"


@pytest.fixture(scope="session")
def engine():
    """`notes_test` 스키마를 만들고 세션 전체에서 재사용한다."""
    admin = create_engine(
        _swap_database(DATABASE_URL, "postgres"), isolation_level="AUTOCOMMIT"
    )
    with admin.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :name"),
            {"name": TEST_DB_NAME},
        ).first()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{TEST_DB_NAME}"'))
    admin.dispose()

    from app import models  # noqa: F401  (Base.metadata 에 테이블 등록)
    from app.db import Base

    eng = create_engine(_swap_database(DATABASE_URL, TEST_DB_NAME), future=True)
    Base.metadata.drop_all(bind=eng)
    Base.metadata.create_all(bind=eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session(engine):
    """테스트 1건용 세션. 끝나면 모든 테이블을 비운다(테스트 간 격리)."""
    from app.db import Base

    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False, future=True)
    db = factory()
    try:
        yield db
    finally:
        db.rollback()
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(delete(table))
        db.commit()
        db.close()
