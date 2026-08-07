"""`_clear_edit_guard` + `_queue` 실동작 회귀 — **api 컨테이너에서 돈다** (8단계 이월).

왜 따로 있나
────────────────────────────────────────────────────────────────────────────────
`app/routers/meetings.py` 는 fastapi 를 import 한다. 회귀 테스트가 도는 worker
이미지에는 fastapi 가 없다(api 전용 의존성이고, `requirements-worker.txt` 를 건드리면
버전 고정 없는 `faster-whisper`·`speechbrain` 이 재해석된다 — 5단계 결정). 그래서
**배선 감시는 worker 의 `test_carryover_8.py` 가 소스로**, **실제 호출 검증은 이 파일이
api 컨테이너에서** 한다.

실행
────────────────────────────────────────────────────────────────────────────────
    docker compose exec api pip install pytest
    docker compose cp api/tests meetingnote-api-1:/srv/tests   # 또는 docker cp
    docker compose exec api python -m pytest /srv/tests/test_edit_guard_restore.py -q

worker 에서 돌리면 fastapi 가 없어 **skip** 된다(실패가 아니다).
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="api 전용 의존성 — worker 에서는 건너뛴다")

from fastapi import HTTPException  # noqa: E402

from app.models import (  # noqa: E402
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_TRANSCRIBED,
    Meeting,
    Summary,
)
from app.routers import meetings as router  # noqa: E402


def _meeting(session, **kwargs):
    row = Meeting(title="이월 테스트", status=STATUS_DONE, **kwargs)
    session.add(row)
    session.flush()
    return row


class _Boom:
    """브로커 장애를 흉내 내는 celery 대역."""

    def send_task(self, *a, **k):
        raise RuntimeError("브로커에 닿지 않는다")


class _Ok:
    class _R:
        id = "task-1"

    def send_task(self, *a, **k):
        return self._R()


class TestEditGuardRestore:
    def _edited(self, session):
        meeting = _meeting(session)
        session.add(
            Summary(meeting_id=meeting.id, summary_md="사람이 고친 요약", edited=True)
        )
        session.commit()
        return meeting

    def test_force_clears_the_guard(self, session):
        meeting = self._edited(session)
        assert router._clear_edit_guard(session, meeting, force=True) is True
        assert session.query(Summary).filter_by(meeting_id=meeting.id).one().edited is False

    def test_without_force_it_is_409(self, session):
        meeting = self._edited(session)
        with pytest.raises(HTTPException) as exc:
            router._clear_edit_guard(session, meeting, force=False)
        assert exc.value.status_code == 409

    def test_broker_failure_restores_edited(self, session, monkeypatch):
        """**503 이 나면 동의도 되돌린다** (8단계 이월 — 7단계 spec).

        예전에는 `edited=False` 가 남아 다음 재시도가 경고 없이 덮었다. 요약 본문은
        그대로라 유실은 아니지만, 7단계가 두 겹으로 막은 경로에 뚫린 구멍이었다.
        """
        meeting = self._edited(session)
        cleared = router._clear_edit_guard(session, meeting, force=True)
        monkeypatch.setattr(router, "celery_app", _Boom())

        with pytest.raises(HTTPException) as exc:
            router._queue(
                session,
                meeting,
                "worker.resummarize",
                STATUS_TRANSCRIBED,
                restore_edited=cleared,
            )
        assert exc.value.status_code == 503
        row = session.query(Summary).filter_by(meeting_id=meeting.id).one()
        assert row.edited is True, "큐 등록에 실패했는데 사람 수정 보호가 풀린 채 남았다"
        assert meeting.status == STATUS_FAILED

    def test_broker_failure_without_a_cleared_guard_changes_nothing(
        self, session, monkeypatch
    ):
        meeting = _meeting(session)
        session.add(Summary(meeting_id=meeting.id, summary_md="자동 요약", edited=False))
        session.commit()
        monkeypatch.setattr(router, "celery_app", _Boom())

        with pytest.raises(HTTPException):
            router._queue(
                session,
                meeting,
                "worker.resummarize",
                STATUS_TRANSCRIBED,
                restore_edited=False,
            )
        row = session.query(Summary).filter_by(meeting_id=meeting.id).one()
        assert row.edited is False, "풀지도 않은 보호를 켜면 안 된다"

    def test_successful_queue_keeps_the_guard_open(self, session, monkeypatch):
        """정상 큐잉이면 동의는 유효하다 — 워커가 덮어쓸 수 있어야 한다."""
        meeting = self._edited(session)
        cleared = router._clear_edit_guard(session, meeting, force=True)
        monkeypatch.setattr(router, "celery_app", _Ok())

        assert (
            router._queue(
                session,
                meeting,
                "worker.resummarize",
                STATUS_TRANSCRIBED,
                restore_edited=cleared,
            )
            == "task-1"
        )
        assert session.query(Summary).filter_by(meeting_id=meeting.id).one().edited is False


class TestAudioCacheHeaderLive:
    """(6) 캐시 헤더를 실제 함수 객체에서 확인한다."""

    def test_header_is_private_and_bounded(self):
        import inspect

        source = inspect.getsource(router.get_meeting_audio)
        assert '"no-store"' not in source
        assert "private, max-age=" in source
        assert 0 < router._AUDIO_CACHE_SEC <= 24 * 3600
