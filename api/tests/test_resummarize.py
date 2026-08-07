"""요약만 재시도 + 사람 수정 보호 회귀 (7단계 필수 이월).

4·5단계 judge 가 두 번 지적한 항목이다. 태그에는 `source=human` 우선 규칙이 있는데
**요약에는 사람 수정 보호가 없었다.** 6단계까지는 재요약 경로가 없어 도달 불가였고,
이 단계가 정확히 그 경로를 만든다.

Ollama 를 부르지 않는다 — `refine` 을 monkeypatch 로 대체한다. 이 파일이 검증하는 것은
LLM 출력이 아니라 **저장 규칙**이다.
"""

from __future__ import annotations

from app.models import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_SUMMARIZING,
    STATUS_TRANSCRIBED,
    ActionItem,
    Meeting,
    Summary,
    Transcript,
)
from worker import tasks
from worker.summarize import SummaryResult


def _meeting(session, status=STATUS_TRANSCRIBED, **kwargs):
    row = Meeting(title="테스트", status=status, **kwargs)
    session.add(row)
    session.flush()
    return row


def _result(**kwargs):
    kwargs.setdefault("summary_md", "LLM 이 새로 쓴 요약")
    kwargs.setdefault("chunk_total", 1)
    return SummaryResult(**kwargs)


class TestEditedSummaryProtection:
    def test_edited_summary_is_not_overwritten(self, session):
        """**사람이 고친 요약이 경고 없이 소멸하지 않는다.**

        api 의 확인 게이트(409)가 1차 방어선이고, 이것이 2차다 — 재배달·크래시 복구처럼
        아무도 지시하지 않은 실행이 덮어쓰는 것까지 막는다.
        """
        meeting = _meeting(session)
        session.add(
            Summary(
                meeting_id=meeting.id,
                summary_md="사람이 고친 요약",
                edited=True,
            )
        )
        session.commit()

        tasks._store_summary(session, meeting, _result(), None)
        session.commit()

        row = session.query(Summary).filter_by(meeting_id=meeting.id).one()
        assert row.summary_md == "사람이 고친 요약"
        assert row.edited is True
        # 그래도 회의는 정상 종료다 — 처리가 실패한 것이 아니다.
        assert meeting.status == STATUS_DONE

    def test_consent_recorded_as_data_lets_it_through(self, session):
        """api 가 확인을 받으면 `edited=False` 로 내린다(동의를 데이터로 기록).
        그 다음 실행은 정상적으로 덮어쓴다."""
        meeting = _meeting(session)
        session.add(
            Summary(meeting_id=meeting.id, summary_md="사람이 고친 요약", edited=True)
        )
        session.commit()

        # api 의 `_clear_edit_guard(force=True)` 가 하는 일과 같다.
        session.query(Summary).filter_by(meeting_id=meeting.id).one().edited = False
        session.commit()

        tasks._store_summary(session, meeting, _result(), None)
        session.commit()

        row = session.query(Summary).filter_by(meeting_id=meeting.id).one()
        assert row.summary_md == "LLM 이 새로 쓴 요약"
        assert row.edited is False

    def test_first_summary_is_unaffected(self, session):
        """정상 경로(첫 요약)는 그대로여야 한다 — 보호가 기능을 막으면 안 된다."""
        meeting = _meeting(session)
        session.commit()
        tasks._store_summary(session, meeting, _result(), 100)
        session.commit()
        row = session.query(Summary).filter_by(meeting_id=meeting.id).one()
        assert row.summary_md == "LLM 이 새로 쓴 요약"
        assert meeting.status == STATUS_DONE
        assert meeting.proc_sec == 100


class TestActionItemDuplication:
    def test_llm_does_not_duplicate_a_human_row(self, session):
        """`PATCH` 가 목록 전체를 `human` 으로 갈아 끼우므로, 재요약이 `llm` 행을
        그대로 다시 넣으면 **같은 할 일이 두 줄로 남는다**(7단계 필수 이월)."""
        meeting = _meeting(session)
        session.add(
            ActionItem(
                meeting_id=meeting.id,
                content="복합 인덱스 스테이징 적용",
                owner="준호",
                source="human",
            )
        )
        session.commit()

        tasks._store_summary(
            session,
            meeting,
            _result(
                action_items=[
                    # 표기만 다른 같은 항목 → 넣지 않는다
                    {"content": " 복합 인덱스  스테이징 적용 ", "owner": "준호", "due_date": "내일"},
                    # 담당자가 다르면 별개 작업이다 → 넣는다
                    {"content": "복합 인덱스 스테이징 적용", "owner": "민수", "due_date": ""},
                    {"content": "운영 반영", "owner": "준호", "due_date": "토요일"},
                ]
            ),
            None,
        )
        session.commit()

        rows = session.query(ActionItem).filter_by(meeting_id=meeting.id).all()
        contents = sorted((r.content.strip(), r.owner or "", r.source) for r in rows)
        assert contents == [
            ("복합 인덱스 스테이징 적용", "민수", "llm"),
            ("복합 인덱스 스테이징 적용", "준호", "human"),
            ("운영 반영", "준호", "llm"),
        ]

    def test_llm_rows_are_still_replaced(self, session):
        """예전 llm 행은 계속 갈아 끼운다 — 중복 방지가 갱신을 막으면 안 된다."""
        meeting = _meeting(session)
        session.add(ActionItem(meeting_id=meeting.id, content="옛 항목", source="llm"))
        session.commit()

        tasks._store_summary(
            session, meeting, _result(action_items=[{"content": "새 항목"}]), None
        )
        session.commit()

        rows = session.query(ActionItem).filter_by(meeting_id=meeting.id).all()
        assert [r.content for r in rows] == ["새 항목"]


class TestResummarizeTask:
    def test_reuses_the_transcript_and_never_touches_audio(self, session, monkeypatch):
        """전사 45~80분을 다시 돌지 않는다 (PRD D11). 오디오를 읽지 않으므로
        **7일이 지나 원본이 삭제된 회의에서도 동작한다**(D9)."""
        meeting = _meeting(
            session, audio_key="00000001.webm", audio_deleted_at=None, proc_sec=2700
        )
        session.add(Transcript(meeting_id=meeting.id, full_text="회의 발화 내용"))
        session.commit()

        seen = {}

        def fake_refine(chunks, **kwargs):
            seen["chunks"] = len(chunks)
            seen["transcript"] = kwargs.get("transcript")
            return _result(summary_md="재요약 결과")

        monkeypatch.setattr(tasks, "refine", fake_refine)
        monkeypatch.setattr(tasks, "SessionLocal", lambda: session)
        monkeypatch.setattr(session, "close", lambda: None)
        # 전사 함수가 불리면 안 된다 — 불리면 45~80분이 다시 돈다.
        monkeypatch.setattr(tasks, "transcribe", lambda *a, **k: 1 / 0)
        monkeypatch.setattr(tasks, "normalized_wav", lambda *a, **k: 1 / 0)

        out = tasks.resummarize(meeting.id)

        assert out["status"] == STATUS_DONE
        assert out["resummarized"] is True
        assert seen["chunks"] == 1
        assert seen["transcript"] == "회의 발화 내용"
        session.refresh(meeting)
        assert meeting.status == STATUS_DONE
        # 전사 실측을 덮지 않는다 — 9단계 ETA 계수 학습의 지배항이다.
        assert meeting.proc_sec == 2700

    def test_without_transcript_it_fails_with_a_usable_message(self, session, monkeypatch):
        meeting = _meeting(session)
        session.commit()
        monkeypatch.setattr(tasks, "SessionLocal", lambda: session)
        monkeypatch.setattr(session, "close", lambda: None)

        out = tasks.resummarize(meeting.id)

        assert out["reason"] == "no_transcript"
        session.refresh(meeting)
        assert meeting.status == STATUS_FAILED
        assert "전체 재처리" in meeting.error

    def test_redelivery_guard(self, session, monkeypatch):
        """`acks_late` 재배달이 GPU 요약을 한 번 더 돌리지 않는다."""
        meeting = _meeting(session, status=STATUS_DONE)
        session.add(Transcript(meeting_id=meeting.id, full_text="내용"))
        session.commit()
        monkeypatch.setattr(tasks, "SessionLocal", lambda: session)
        monkeypatch.setattr(session, "close", lambda: None)
        monkeypatch.setattr(tasks, "refine", lambda *a, **k: 1 / 0)

        out = tasks.resummarize(meeting.id)
        assert out["accepted"] is False
        assert out["reason"] == "already_done"

    def test_summarizing_state_is_reported(self, session, monkeypatch):
        """진행 표시는 `SUMMARIZING k/m` 으로 나가야 한다 (PRD 6.3)."""
        meeting = _meeting(session)
        session.add(Transcript(meeting_id=meeting.id, full_text="가" * 9000))
        session.commit()

        states = []

        def fake_refine(chunks, **kwargs):
            states.append((meeting.status, meeting.chunk_total))
            return _result(chunk_total=len(chunks))

        monkeypatch.setattr(tasks, "refine", fake_refine)
        monkeypatch.setattr(tasks, "SessionLocal", lambda: session)
        monkeypatch.setattr(session, "close", lambda: None)

        tasks.resummarize(meeting.id)

        assert states and states[0][0] == STATUS_SUMMARIZING
        assert states[0][1] >= 2, "9,000자면 청크가 둘 이상이어야 한다"
