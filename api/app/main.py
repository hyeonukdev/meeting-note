"""FastAPI 진입점.

인증은 Caddy Basic Auth 가 전담한다(API 에 인증 코드 없음 — PRD 12장).
동일 오리진(`/` → web, `/api/*` → api)이므로 CORS 설정도 두지 않는다.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.db import init_db
from app.routers import meetings

# uvicorn 은 자기 로거만 설정하고 루트 로거는 WARNING 으로 남겨둔다. 그대로 두면
# 업로드·큐잉 같은 우리 코드의 INFO 로그가 `docker compose logs api` 에 아예 나오지
# 않아 장애 때 추적할 근거가 사라진다. 워커(celery)는 자체적으로 INFO 를 설정한다.
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)

log = logging.getLogger("meetingnote.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # create_all + 시드. 테이블 정의는 app.models(2단계), 시드는 5단계에서 붙는다.
    init_db()
    log.info("db ready")
    yield


app = FastAPI(title="meetingNote API", lifespan=lifespan)


@app.get("/api/health")
def health():
    """Caddy 뒤에서 기동 확인용. DB 를 건드리지 않는 경량 응답."""
    return {"status": "ok"}


app.include_router(meetings.router)

# 라우터 등록 자리:
#   5단계 app.routers.tags
