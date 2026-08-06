"""상태 전이 회귀 — 빈 전사와 재배달 (B-5 · B-1).

Ollama 를 부르지 않는다. 빈 전사 경로는 **정의상** LLM 을 한 번도 부르지 않아야 하고,
그 사실 자체가 검증 대상이다.
"""

from __future__ import annotations

from app.models import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_SUMMARIZING,
    Meeting,
    Summary,
)
from worker import tasks
from worker.tagging import TagMaster


def _meeting(session, status="TRANSCRIBED", **kwargs):
    row = Meeting(title="테스트", status=status, **kwargs)
    session.add(row)
    session.flush()
    return row


class TestEmptyTranscript:
    def test_empty_transcript_ends_as_done_not_failed(self, session, monkeypatch):
        """45~80분 전사 결과가 비어도 FAILED 로 버리지 않는다 (B-5).

        예전에는 `refine([])` 이 던져 FAILED 로 끝났고, 사용자가 할 수 있는 일은
        같은 파일을 다시 올려 전사를 처음부터 다시 돌리는 것뿐이었다.
        """
        called = []
        monkeypatch.setattr(
            tasks, "refine", lambda *a, **k: called.append(1)  # 불리면 안 된다
        )
        meeting = _meeting(session)

        result = tasks._summarize_meeting(session, meeting, "", TagMaster())
        assert called == [], "빈 전사에 LLM 을 부르면 안 된다"
        assert result.chunk_total == 0
        assert result.summary_md == tasks.EMPTY_TRANSCRIPT_SUMMARY
        assert meeting.status == STATUS_SUMMARIZING  # 아직 진행 중 — 호출자가 DONE 으로

        tasks._store_summary(session, meeting, result, 10)
        session.commit()
        assert meeting.status == STATUS_DONE
        assert meeting.error is None
        stored = session.query(Summary).filter_by(meeting_id=meeting.id).one()
        assert stored.summary_md == tasks.EMPTY_TRANSCRIPT_SUMMARY

    def test_whitespace_only_transcript_is_the_same_case(self, session, monkeypatch):
        monkeypatch.setattr(tasks, "refine", lambda *a, **k: 1 / 0)
        meeting = _meeting(session)
        result = tasks._summarize_meeting(session, meeting, "  \n\n  ", TagMaster())
        assert result.chunk_total == 0


class TestRedeliveryGuard:
    """`acks_late` + visibility timeout 재배달이 45~80분 전사를 다시 돌리지 않는다."""

    def test_failed_record_is_not_reprocessed(self, session, monkeypatch):
        meeting = _meeting(session, status=STATUS_FAILED, audio_key="x.webm")
        session.commit()
        monkeypatch.setattr(tasks, "SessionLocal", lambda: session)
        monkeypatch.setattr(session, "close", lambda: None)

        out = tasks.process_meeting(meeting.id)
        assert out["accepted"] is False
        assert out["reason"] == "already_failed"
        assert meeting.status == STATUS_FAILED

    def test_done_record_is_not_reprocessed(self, session, monkeypatch):
        meeting = _meeting(session, status=STATUS_DONE, audio_key="x.webm")
        session.commit()
        monkeypatch.setattr(tasks, "SessionLocal", lambda: session)
        monkeypatch.setattr(session, "close", lambda: None)

        out = tasks.process_meeting(meeting.id)
        assert out["accepted"] is False
        assert out["reason"] == "already_done"


class TestBrokerSettings:
    def test_visibility_timeout_covers_the_longest_job(self):
        """기본 3600초는 60분 넘는 작업을 **자동 재시도**로 만든다 (PRD D11 위반)."""
        from app.celery_app import celery_app

        opts = celery_app.conf.broker_transport_options
        assert opts.get("visibility_timeout", 3600) >= 6 * 3600
