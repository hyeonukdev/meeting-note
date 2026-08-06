"""Celery 엔트리포인트 — `celery -A worker.tasks worker -B` 가 이 모듈을 찾는다.

태스크 본체는 단계별로 붙는다:
  3단계 process_meeting (정규화 + 전사 + 진행률 → TRANSCRIBED)
  4단계 요약 (refine → DONE), 7단계 resummarize / cleanup(beat)
"""

from app.celery_app import celery_app

# celery CLI 가 인식하는 이름으로 노출한다.
app = celery_app
