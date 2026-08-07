"""수명주기 정리 회귀 (7단계) — 7일 삭제 · 고아 wav · 좌초 회수.

**이 단계는 프로젝트에서 처음으로 데이터를 지운다.** 그래서 판정 함수를 DB·파일시스템
없이 단독으로 걸고, 그 위에 실제 삭제까지 한 번 더 확인한다. 여기서 놓친 실수 하나가
사용자의 회의 녹음을 지운다.

Ollama·GPU 를 쓰지 않는다.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from app.models import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_NORMALIZING,
    STATUS_QUEUED,
    STATUS_SUMMARIZING,
    STATUS_TRANSCRIBED,
    STATUS_TRANSCRIBING,
    Meeting,
    Summary,
    Transcript,
    audio_available,
    audio_days_left,
    is_audio_expired,
)
from worker import cleanup

NOW = datetime(2026, 8, 7, 3, 0, tzinfo=timezone.utc)


def _meeting(session, **kwargs):
    row = Meeting(title="테스트", status=kwargs.pop("status", STATUS_DONE), **kwargs)
    session.add(row)
    session.flush()
    return row


# ── A. 7일 만료 판정 (순수) ──────────────────────────────────────────────────


class TestAudioExpiry:
    def test_expired_when_deadline_passed(self):
        assert is_audio_expired("a.webm", None, NOW - timedelta(seconds=1), NOW) is True

    def test_not_expired_before_deadline(self):
        assert is_audio_expired("a.webm", None, NOW + timedelta(days=6), NOW) is False

    def test_already_deleted_is_not_a_target(self):
        """두 번 지우지 않는다. `audio_deleted_at` 이 유일한 '지워졌다' 판정 기준이다."""
        assert is_audio_expired("a.webm", NOW - timedelta(days=1), NOW - timedelta(days=1), NOW) is False

    def test_no_key_is_not_a_target(self):
        assert is_audio_expired(None, None, NOW - timedelta(days=1), NOW) is False

    def test_unknown_deadline_is_never_expired(self):
        """**모르면 지우지 않는다.** 만료 시각이 빈 행을 만료로 보면 방금 올린 녹음이
        첫 beat 에 사라진다."""
        assert is_audio_expired("a.webm", None, None, NOW) is False

    def test_exact_deadline_counts_as_expired(self):
        assert is_audio_expired("a.webm", None, NOW, NOW) is True


class TestAudioDaysLeft:
    def test_uploaded_today_shows_d7(self):
        """업로드 = `now + 7일`. 올린 당일에 D-6 이 뜨면 하루 손해 본 것처럼 읽힌다."""
        assert audio_days_left(NOW + timedelta(days=7) - timedelta(hours=2), NOW) == 7

    def test_last_day(self):
        assert audio_days_left(NOW + timedelta(hours=3), NOW) == 1

    def test_past_deadline_is_zero(self):
        assert audio_days_left(NOW - timedelta(hours=1), NOW) == 0

    def test_unknown_is_none(self):
        assert audio_days_left(None, NOW) is None

    def test_available_only_without_deletion(self):
        assert audio_available("a.webm", None) is True
        assert audio_available("a.webm", NOW) is False
        assert audio_available(None, None) is False


# ── A. 7일 만료 실제 삭제 ────────────────────────────────────────────────────


class TestExpireAudio:
    def test_deletes_file_and_keeps_the_minutes(self, session, tmp_path):
        """인수기준: **오디오가 자동 삭제되고 회의록 본문은 남는다.**"""
        meeting = _meeting(
            session,
            audio_key="00000001.webm",
            audio_bytes=10,
            audio_expires_at=NOW - timedelta(minutes=1),
        )
        session.add(Transcript(meeting_id=meeting.id, full_text="회의 내용"))
        session.add(Summary(meeting_id=meeting.id, summary_md="요약"))
        session.commit()
        audio = tmp_path / "00000001.webm"
        audio.write_bytes(b"0123456789")

        result = cleanup.expire_audio(session, NOW, tmp_path)

        assert result.audio_deleted == 1
        assert result.audio_bytes_freed == 10
        assert not audio.exists()
        session.refresh(meeting)
        assert meeting.audio_deleted_at is not None
        # 회의록 본문은 그대로
        assert session.query(Transcript).filter_by(meeting_id=meeting.id).one().full_text
        assert session.query(Summary).filter_by(meeting_id=meeting.id).one().summary_md
        assert session.query(Meeting).filter_by(id=meeting.id).count() == 1
        # 어떤 파일이었는지는 남긴다(사후 추적).
        assert meeting.audio_key == "00000001.webm"

    def test_keeps_todays_upload(self, session, tmp_path):
        """오늘 올린 녹음을 건드리지 않는다 — `id 60·61`(사용자 실회의) 시나리오."""
        meeting = _meeting(
            session, audio_key="00000060.webm", audio_expires_at=NOW + timedelta(days=7)
        )
        session.commit()
        audio = tmp_path / "00000060.webm"
        audio.write_bytes(b"x")

        result = cleanup.expire_audio(session, NOW, tmp_path)

        assert result.audio_deleted == 0
        assert audio.exists()
        session.refresh(meeting)
        assert meeting.audio_deleted_at is None
        assert audio_days_left(meeting.audio_expires_at, NOW) == 7

    def test_missing_file_still_marks_deleted(self, session, tmp_path):
        """파일이 이미 없어도(수동 삭제와 겹침) 레코드는 정리된다 — 멱등."""
        meeting = _meeting(
            session, audio_key="00000002.webm", audio_expires_at=NOW - timedelta(days=1)
        )
        session.commit()
        result = cleanup.expire_audio(session, NOW, tmp_path)
        assert result.audio_deleted == 1
        assert result.audio_bytes_freed == 0
        session.refresh(meeting)
        assert meeting.audio_deleted_at is not None

    def test_second_run_is_a_noop(self, session, tmp_path):
        meeting = _meeting(
            session, audio_key="00000003.webm", audio_expires_at=NOW - timedelta(days=1)
        )
        session.commit()
        (tmp_path / "00000003.webm").write_bytes(b"x")
        assert cleanup.expire_audio(session, NOW, tmp_path).audio_deleted == 1
        assert cleanup.expire_audio(session, NOW, tmp_path).audio_deleted == 0
        assert meeting.id


# ── B. 고아 wav ──────────────────────────────────────────────────────────────


class TestOrphanWav:
    def test_only_the_wav_suffix_is_ever_a_target(self):
        """**원본 오디오를 지우지 않는다.** 첫 관문이 이 조건 하나다."""
        old = cleanup.ORPHAN_WAV_MIN_AGE_SEC + 1
        assert cleanup.is_orphan_wav("00000020.webm", in_use=False, age_sec=old) is False
        assert cleanup.is_orphan_wav("00000020.m4a", in_use=False, age_sec=old) is False
        assert cleanup.is_orphan_wav("sample.wav", in_use=False, age_sec=old) is False
        assert cleanup.is_orphan_wav("00000020.16k.wav", in_use=False, age_sec=old) is True

    def test_in_use_is_kept(self):
        old = cleanup.ORPHAN_WAV_MIN_AGE_SEC + 1
        assert cleanup.is_orphan_wav("00000020.16k.wav", in_use=True, age_sec=old) is False

    def test_fresh_file_is_kept(self):
        assert cleanup.is_orphan_wav("00000020.16k.wav", in_use=False, age_sec=60) is False

    def test_stem_maps_back_to_the_meeting(self):
        assert cleanup.wav_stem("00000020.16k.wav") == "00000020"

    def test_sweep_keeps_originals_and_running_jobs(self, session, tmp_path, monkeypatch):
        """하드 다운이 실제로 만든 상황을 재현한다(`00000020.16k.wav` 9.6MB)."""
        running = _meeting(session, status=STATUS_TRANSCRIBING, audio_key="00000021.webm")
        session.commit()

        orphan = tmp_path / "00000020.16k.wav"
        orphan.write_bytes(b"o" * 100)
        busy = tmp_path / "00000021.16k.wav"
        busy.write_bytes(b"b" * 100)
        original = tmp_path / "00000020.webm"
        original.write_bytes(b"keep me")
        fresh = tmp_path / "00000022.16k.wav"
        fresh.write_bytes(b"f")

        old = time.time() - cleanup.ORPHAN_WAV_MIN_AGE_SEC - 60
        for path in (orphan, busy, original):
            import os

            os.utime(path, (old, old))

        result = cleanup.sweep_orphan_wavs(session, tmp_path)

        assert result.orphan_wavs == 1
        assert result.orphan_bytes_freed == 100
        assert not orphan.exists()
        assert busy.exists(), "전사 중인 회의의 wav 를 지우면 그 전사가 죽는다"
        assert original.exists(), "원본 오디오는 대상이 아니다"
        assert fresh.exists(), "방금 만들어진 wav 는 남긴다"
        assert running.id


# ── C. 좌초 레코드 ───────────────────────────────────────────────────────────


class TestStranded:
    def test_respects_visibility_timeout(self):
        """8시간 전에는 건드리지 않는다 — 정상 진행 중인 전사를 죽이면 안 된다."""
        assert cleanup.STRANDED_AFTER_SEC == 8 * 3600
        seven_h = NOW - timedelta(hours=7, minutes=59)
        assert cleanup.is_stranded(STATUS_TRANSCRIBING, seven_h, NOW) is False
        eight_h = NOW - timedelta(hours=8, minutes=1)
        assert cleanup.is_stranded(STATUS_TRANSCRIBING, eight_h, NOW) is True

    def test_queued_is_never_reclaimed(self):
        """`--concurrency=1` 에서 여덟 시간 대기는 **정상**이고 메시지는 살아 있다.
        FAILED 로 바꾸면 나중에 워커가 집었을 때 재배달 가드에 걸려 조용히 버려진다."""
        long_ago = NOW - timedelta(days=3)
        assert cleanup.is_stranded(STATUS_QUEUED, long_ago, NOW) is False

    def test_terminal_states_are_not_reclaimed(self):
        long_ago = NOW - timedelta(days=3)
        assert cleanup.is_stranded(STATUS_DONE, long_ago, NOW) is False
        assert cleanup.is_stranded(STATUS_FAILED, long_ago, NOW) is False

    def test_all_in_flight_states_are_covered(self):
        long_ago = NOW - timedelta(days=3)
        for status in (
            STATUS_NORMALIZING,
            STATUS_TRANSCRIBING,
            STATUS_TRANSCRIBED,
            STATUS_SUMMARIZING,
        ):
            assert cleanup.is_stranded(status, long_ago, NOW) is True, status

    def test_reclaim_keeps_the_transcript(self, session):
        """PRD D11 — 회수는 상태만 바꾸고 산출물을 지우지 않는다.
        전사본이 남아 있어야 사용자가 '요약만 재시도'로 3~5분에 끝낼 수 있다."""
        meeting = _meeting(
            session,
            status=STATUS_SUMMARIZING,
            updated_at=NOW - timedelta(hours=20),
        )
        session.add(Transcript(meeting_id=meeting.id, full_text="살아 있어야 한다"))
        session.commit()

        result = cleanup.reclaim_stranded(session, NOW)

        assert result.stranded == 1
        session.refresh(meeting)
        assert meeting.status == STATUS_FAILED
        assert "8시간" in meeting.error
        assert session.query(Transcript).filter_by(meeting_id=meeting.id).one().full_text

    def test_live_job_is_untouched(self, session):
        meeting = _meeting(
            session, status=STATUS_TRANSCRIBING, updated_at=NOW - timedelta(minutes=30)
        )
        session.commit()
        assert cleanup.reclaim_stranded(session, NOW).stranded == 0
        session.refresh(meeting)
        assert meeting.status == STATUS_TRANSCRIBING


# ── beat 등록 ────────────────────────────────────────────────────────────────


class TestBeatSchedule:
    def test_cleanup_runs_once_a_day(self):
        """PRD 5.2 — beat 내장 워커가 일일 정리를 돈다. **하루 1회**여야 한다."""
        from app.celery_app import CLEANUP_TASK, celery_app

        entry = celery_app.conf.beat_schedule["daily-cleanup"]
        assert entry["task"] == CLEANUP_TASK
        schedule = entry["schedule"]
        assert schedule.hour == {4} and schedule.minute == {10}
        # 매일 = 요일·일자·월 제약이 없다.
        assert len(schedule.day_of_week) == 7
        assert len(schedule.day_of_month) == 31

    def test_task_is_registered_under_that_name(self):
        """`worker/tasks.py` 가 cleanup 을 import 하지 않으면 beat 메시지가
        `NotRegistered` 로 버려진다 — 조용히 아무 일도 일어나지 않는 고장이다."""
        from app.celery_app import CLEANUP_TASK
        from worker import tasks  # noqa: F401  (엔트리포인트 import 경로 그대로)

        assert CLEANUP_TASK in tasks.celery_app.tasks
