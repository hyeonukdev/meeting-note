"""Celery 앱 설정.

워커는 `--concurrency=1 -B` 로 하나만 돌린다(순차 처리 + beat 내장).
acks_late / reject_on_worker_lost 로 워커 크래시 시 작업 유실을 막는다 (PRD 6.4).
"""

from celery import Celery

from app.config import REDIS_URL

celery_app = Celery("meetingnote", broker=REDIS_URL, backend=REDIS_URL)

# api 이미지는 worker 패키지를 담지 않는다(Dockerfile 은 app 만 COPY). 그래서 api 는
# 태스크 함수를 import 하지 않고 이 이름으로 send_task 한다. 워커 쪽 @task 데코레이터도
# 같은 상수를 name 으로 쓰므로 양쪽이 어긋날 수 없다.
PROCESS_MEETING_TASK = "worker.tasks.process_meeting"

# 브로커(valkey)가 "이 메시지는 처리되지 않았다"고 판단하기까지의 시간(초).
#
#   **기본값 3600초는 이 프로젝트에서 자동 재시도를 만든다 — PRD D11 위반이다.**
#   kombu 의 redis 트랜스포트는 `acks_late` 로 아직 ack 되지 않은 메시지를
#   visibility_timeout 이 지나면 큐에 되돌린다. 60분 회의의 총 처리시간은
#   45~80분(전사) + 3~5분(요약)이라 3600초를 넘기는 것이 정상이고, 그 순간 같은
#   회의가 큐에 하나 더 생긴다. 원본이 FAILED 로 끝나면 그 중복 메시지가 정규화 →
#   45~80분 CPU 전사 → GPU 요약을 통째로 다시 돈다. **아무도 지시하지 않은 재시도**이며,
#   GPU 전력이 상한(390W)에 붙는 구간이 무인으로 재개된다.
#
#   최악값은 전사 80분(4,800초) + 요약 청크 20개 × 900초 타임아웃(18,000초)
#   = 22,800초다. 8시간(28,800초)으로 그 위에 여유를 둔다.
#   `worker/tasks.py` 의 DONE/FAILED 가드가 두 번째 방어선이다 — 타임아웃을 늘려도
#   워커 크래시 후 재배달은 여전히 일어날 수 있기 때문이다.
BROKER_VISIBILITY_TIMEOUT_SEC = 8 * 3600

celery_app.conf.update(
    # 워커가 죽었을 때 작업을 잃지 않는다 — 전사 1건이 45~80분이므로 유실 비용이 크다.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    broker_transport_options={"visibility_timeout": BROKER_VISIBILITY_TIMEOUT_SEC},
    # 결과 백엔드도 같은 valkey 라 함께 맞춘다(만료 정책이 어긋나지 않게).
    result_backend_transport_options={
        "visibility_timeout": BROKER_VISIBILITY_TIMEOUT_SEC
    },
    worker_prefetch_multiplier=1,
    task_track_started=True,
    timezone="Asia/Seoul",
    enable_utc=True,
    # beat 스케줄(7단계 오디오 정리)은 해당 단계에서 등록한다.
    beat_schedule={},
)
