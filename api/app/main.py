"""FastAPI 진입점.

인증은 Caddy Basic Auth 가 전담한다(API 에 인증 코드 없음 — PRD 12장).
동일 오리진(`/` → web, `/api/*` → api)이므로 CORS 설정도 두지 않는다.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.db import init_db

log = logging.getLogger("meetingnote.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # create_all + 시드. 테이블 정의는 2단계, 시드는 5단계에서 붙는다.
    init_db()
    log.info("db ready")
    yield


app = FastAPI(title="meetingNote API", lifespan=lifespan)


@app.get("/api/health")
def health():
    """Caddy 뒤에서 기동 확인용. DB 를 건드리지 않는 경량 응답."""
    return {"status": "ok"}


# 라우터 등록 자리:
#   2단계 app.routers.meetings, 5단계 app.routers.tags
