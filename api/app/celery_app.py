"""Celery 앱 설정.

워커는 `--concurrency=1 -B` 로 하나만 돌린다(순차 처리 + beat 내장).
acks_late / reject_on_worker_lost 로 워커 크래시 시 작업 유실을 막는다 (PRD 6.4).
"""

from celery import Celery

from app.config import REDIS_URL

celery_app = Celery("meetingnote", broker=REDIS_URL, backend=REDIS_URL)

celery_app.conf.update(
    # 워커가 죽었을 때 작업을 잃지 않는다 — 전사 1건이 45~80분이므로 유실 비용이 크다.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    timezone="Asia/Seoul",
    enable_utc=True,
    # beat 스케줄(7단계 오디오 정리)은 해당 단계에서 등록한다.
    beat_schedule={},
)
