"""8단계 이월 항목 회귀 — 7단계 spec-reviewer 가 남긴 필수 3건 중 서버 쪽 2건 + 문구 2건.

  (1) `expire_audio` 가 basename 가드를 거치지 않았다  → `app.models.audio_file_path`
  (2) `_clear_edit_guard` 가 `send_task` 실패 시에도 `edited=False` 로 남았다
  (4) `D-0` 배지 문구가 실제 삭제 시각보다 앞섰다      → `web/lib/api.js` (하네스가 검증)
  (6) `Cache-Control: no-store` 가 미디어 캐시를 무력화했다

Ollama·GPU·네트워크를 쓰지 않는다.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import app
from app.models import STATUS_DONE, Meeting, audio_file_path
from worker import cleanup

NOW = datetime(2026, 8, 14, 4, 10, tzinfo=timezone.utc)

# **라우터를 import 하지 않고 소스만 읽는다.** worker 이미지에는 fastapi 가 없다
# (api 전용 의존성). 배선 검증은 `api/tests/test_edit_guard_restore.py` 가 api
# 컨테이너에서 실제 호출로 하고, 여기서는 그 배선이 사라졌는지만 값싸게 감시한다.
ROUTER_SRC = (Path(app.__file__).parent / "routers" / "meetings.py").read_text(
    encoding="utf-8"
)


def _meeting(session, **kwargs):
    row = Meeting(title="이월 테스트", status=STATUS_DONE, **kwargs)
    session.add(row)
    session.flush()
    return row


# ── (1) 경로 조립은 한 헬퍼로 ────────────────────────────────────────────────


class TestAudioFilePathGuard:
    def test_plain_key(self):
        assert audio_file_path("00000061.webm", "/data/audio") == Path(
            "/data/audio/00000061.webm"
        )

    def test_traversal_is_cut(self):
        path = audio_file_path("../../etc/passwd", "/data/audio")
        assert str(path) == "/data/audio/passwd"

    def test_absolute_key_cannot_escape(self):
        assert str(audio_file_path("/etc/shadow", "/data/audio")) == "/data/audio/shadow"

    def test_empty_key(self):
        assert audio_file_path(None, "/data/audio") is None
        assert audio_file_path("", "/data/audio") is None

    def test_router_and_cleanup_use_the_same_helper(self):
        """**읽는 쪽과 지우는 쪽이 같은 규칙을 쓴다** — 비대칭이 이 이월의 사유였다."""
        import inspect

        assert "audio_file_path" in ROUTER_SRC
        source = inspect.getsource(cleanup.expire_audio)
        assert "audio_file_path" in source
        # 주석에는 옛 코드가 사유로 남아 있으므로 **실행되는 줄**만 본다.
        code = [line for line in source.splitlines() if not line.lstrip().startswith("#")]
        assert not any("base / meeting.audio_key" in line for line in code)

    def test_expire_audio_does_not_escape_the_audio_dir(self, session, tmp_path):
        """오염된 `audio_key` 가 들어와도 `AUDIO_DIR` 밖을 지우지 않는다.

        서버가 키를 만들고 `_EXT_RE` 가 점을 막아 현재는 도달 불가다. 그래도 고정한다 —
        도달 불가가 규칙의 근거가 되면, 규칙을 지우는 사람이 그 사실을 모른다.
        """
        outside = tmp_path / "건드리면_안_되는_파일"
        outside.write_bytes("소중한 데이터".encode("utf-8"))
        inside = tmp_path / "audio"
        inside.mkdir()

        meeting = _meeting(
            session,
            audio_key="../건드리면_안_되는_파일",
            audio_expires_at=NOW - timedelta(days=1),
        )
        session.commit()

        result = cleanup.expire_audio(session, NOW, inside)

        assert outside.exists(), "AUDIO_DIR 밖의 파일이 지워졌다"
        # 레코드는 정리된다(파일이 없는 것과 같은 처리 — 멱등).
        assert result.audio_deleted == 1
        session.refresh(meeting)
        assert meeting.audio_deleted_at is not None


# ── (2) 큐 등록 실패 시 사람 수정 보호를 되돌린다 ────────────────────────────
#
#   실제 호출 검증은 `test_edit_guard_restore.py`(api 컨테이너)가 한다 — 이 컨테이너에는
#   fastapi 가 없다. 여기서는 배선이 통째로 사라지는 회귀만 값싸게 잡는다.


class TestEditGuardRestoreWiring:
    def test_queue_accepts_the_restore_flag(self):
        assert "restore_edited: bool = False" in ROUTER_SRC

    def test_broker_failure_branch_restores_it(self):
        assert "if restore_edited:" in ROUTER_SRC
        assert "row.edited = True" in ROUTER_SRC

    def test_both_retry_endpoints_pass_the_flag(self):
        """`resummarize` 와 `reprocess` 둘 다 — 한쪽만 고치면 다른 쪽에 구멍이 남는다."""
        assert ROUTER_SRC.count("restore_edited=cleared") == 2
        assert "cleared = _clear_edit_guard(session, meeting, force)" in ROUTER_SRC


# ── (6) 오디오만 캐시를 허용한다 ─────────────────────────────────────────────


class TestAudioCacheHeader:
    def test_no_store_is_gone(self):
        assert '"Cache-Control": "no-store"' not in ROUTER_SRC
        assert 'f"private, max-age={_AUDIO_CACHE_SEC}"' in ROUTER_SRC

    def test_cache_window_is_bounded(self):
        """무기한 캐시는 쓰지 않는다 — 7일 삭제 정책과 어긋나지 않을 만큼만."""
        import re

        value = int(re.search(r"_AUDIO_CACHE_SEC = (\d+)", ROUTER_SRC).group(1))
        assert 0 < value <= 24 * 3600

    def test_range_support_is_still_advertised(self):
        """캐시를 켜면서 `Accept-Ranges` 를 잃으면 탐색이 통째로 죽는다."""
        assert '"Accept-Ranges": "bytes"' in ROUTER_SRC
