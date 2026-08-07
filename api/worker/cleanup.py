"""수명주기 정리 — beat 로 하루 1회 (PRD 5.2 "beat: 7일 경과 오디오 삭제" · D9).

이 파일은 **프로젝트에서 처음으로 사람의 데이터를 지우는 코드**다. 그래서 규칙 두 개를
지킨다.

1. **선정과 실행을 분리한다.** "무엇을 지울 것인가"는 DB·파일시스템 없이 부를 수 있는
   순수 함수(`app.models.is_audio_expired`, `is_orphan_wav`, `is_stranded`)로 두고,
   지우는 코드는 그 판정을 받아 쓰기만 한다. 판정이 틀리면 되돌릴 수 없는 사고가 되므로
   판정만 단독으로 테스트할 수 있어야 한다(`api/tests/test_cleanup.py`).
2. **모르면 지우지 않는다.** 만료 시각이 비어 있으면 만료로 보지 않고, 진행 중일 수
   있는 wav 는 남기고, 아직 8시간이 지나지 않은 작업은 건드리지 않는다.

하는 일 세 가지
────────────────────────────────────────────────────────────────────────────────
A. **7일 경과 오디오 삭제** (PRD D9). 원본 파일만 지우고 `audio_deleted_at` 을 남긴다.
   **회의록 본문(요약·전사·태그)은 그대로 둔다** — 인수기준이 그것이다.
B. **고아 `.16k.wav` 청소.** 정규화 중간파일은 `normalized_wav()` 의 finally 가 지우므로
   정상 경로에서는 남지 않는다. `SIGKILL`·OOM-kill·하드 다운에서만 남는데,
   **2026-08-06 하드 다운이 실제로 `00000020.16k.wav`(9.6MB)를 만들었다.** 3단계
   spec-reviewer 가 예측한 구멍이 실증된 요구사항으로 승격된 항목이다.
C. **좌초 레코드 회수.** 같은 하드 다운에서 `id 20` 이 `TRANSCRIBING` 에 영구 정박했다.
   비종단 상태라 **목록 폴링이 무한히 계속되고**, 사용자에게는 영원히 "전사 중"으로
   보인다. 재시도 버튼조차 걸 수 없다(진행 중인 회의로 보이므로). 회수 주체가 없다.

경합에 대하여
────────────────────────────────────────────────────────────────────────────────
워커는 `--concurrency=1 -B` 다. beat 는 **같은 큐에 태스크를 넣을 뿐**이고 실행은 그
하나뿐인 워커 프로세스가 순차로 한다. 따라서 `daily_cleanup` 은 `process_meeting` 과
**동시에 실행될 수 없다.** 5단계에서 `PUT /tags` 와 워커가 붙었던 종류의 경합(서로 다른
프로세스가 같은 행을 동시에 만짐)이 여기서는 구조적으로 발생하지 않는다.

api 와는 여전히 별개 프로세스다. `DELETE /api/meetings/{id}/audio` 가 같은 파일을 먼저
지웠을 수 있으므로 파일 삭제는 전부 `missing_ok=True` 이고, 레코드는 지운 뒤 다시 읽지
않는다.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.celery_app import BROKER_VISIBILITY_TIMEOUT_SEC, CLEANUP_TASK, celery_app
from app.config import AUDIO_DIR
from app.db import SessionLocal
from app.models import (
    STATUS_DIARIZING,
    STATUS_FAILED,
    STATUS_NORMALIZING,
    STATUS_SUMMARIZING,
    STATUS_TRANSCRIBED,
    STATUS_TRANSCRIBING,
    Meeting,
    audio_file_path,
    is_audio_expired,
)
from worker.audio import WAV_SUFFIX

log = logging.getLogger("meetingnote.worker.cleanup")


# ── B. 고아 wav 판정 ─────────────────────────────────────────────────────────
#
#   wav 를 쓰고 있는 회의는 상태로 판별한다(아래 `WAV_IN_USE_STATUSES`). 그 위에
#   **파일 나이 하한**을 한 겹 더 둔다. 상태 판별이 놓칠 수 있는 경우가 있어서다:
#   레코드가 지워졌는데 파일만 남은 경우, 파일명이 회의 id 와 대응하지 않는 경우,
#   그리고 상태 갱신과 파일 생성 사이의 짧은 창.
#   6시간이면 정상 처리(최장 125분 전사)를 한참 넘고, 하루 1회 beat 이므로 고아가
#   최대 하루 더 남을 뿐 손해가 없다.
ORPHAN_WAV_MIN_AGE_SEC = 6 * 3600

# 이 상태의 회의는 wav 를 쓰고 있을 수 있다. `TRANSCRIBED` 이후에는 `normalized_wav()`
# 의 with 블록을 이미 벗어났으므로(worker/tasks.py) 포함하지 않는다.
WAV_IN_USE_STATUSES = (STATUS_NORMALIZING, STATUS_TRANSCRIBING, STATUS_DIARIZING)


def is_orphan_wav(name: str, *, in_use: bool, age_sec: float) -> bool:
    """이 `.16k.wav` 를 지워도 되는가 (순수 판정).

    Args:
        name: 파일명. `.16k.wav` 가 아니면 아예 대상이 아니다 — **원본 오디오를
            실수로 지우지 않기 위한 첫 관문**이다. `00000061.webm` 은 여기서 걸러진다.
        in_use: 이 파일에 대응하는 회의가 정규화·전사·화자분리 중인가.
        age_sec: 파일 수정 시각으로부터 흐른 시간.
    """
    if not name.endswith(WAV_SUFFIX):
        return False
    if in_use:
        return False
    return age_sec >= ORPHAN_WAV_MIN_AGE_SEC


def wav_stem(name: str) -> str:
    """`00000020.16k.wav` → `00000020` (회의 id 로 되돌릴 키)."""
    return name[: -len(WAV_SUFFIX)] if name.endswith(WAV_SUFFIX) else name


# ── C. 좌초 레코드 판정 ──────────────────────────────────────────────────────
#
#   **`visibility_timeout`(8시간)을 존중한다.** 그 시간이 지나기 전에는 브로커가
#   "이 메시지는 아직 처리 중"으로 보고 있고, 실제로 60분 회의의 전사는 45~80분,
#   125분 회의는 그 두 배가 걸린다. 정상 진행 중인 작업을 FAILED 로 만들면 그 순간
#   워커가 커밋할 곳을 잃고, 뒤이어 재배달 가드가 재시도까지 막는다.
STRANDED_AFTER_SEC = BROKER_VISIBILITY_TIMEOUT_SEC

# 회수 대상 상태 = **워커가 실제로 손을 댔던** 비종단 상태.
#
#   `QUEUED` 는 일부러 뺐다. 워커가 `--concurrency=1` 이라 앞에 60분 회의 여섯 건이
#   쌓이면 여덟 시간 대기가 **정상**이고, 그 메시지는 브로커에 멀쩡히 살아 있다.
#   그것을 FAILED 로 바꾸면 나중에 워커가 집었을 때 재배달 가드에 걸려 조용히 버려진다.
#   대기 중인 것을 죽이는 쪽이 정박한 것을 남겨 두는 쪽보다 나쁘다.
STRANDED_STATUSES = (
    STATUS_NORMALIZING,
    STATUS_TRANSCRIBING,
    STATUS_DIARIZING,
    STATUS_TRANSCRIBED,
    STATUS_SUMMARIZING,
)

STRANDED_ERROR = (
    "처리가 중단된 채 8시간 이상 진행이 없어 정리했습니다"
    "(호스트 재시작·워커 강제 종료 등). 아래 재시도 버튼으로 이어서 진행할 수 있습니다."
)


def is_stranded(
    status: str,
    updated_at: datetime | None,
    now: datetime | None = None,
    timeout_sec: int = STRANDED_AFTER_SEC,
) -> bool:
    """이 회의가 좌초했는가 (순수 판정).

    `updated_at` 은 진행률 커밋마다 갱신된다(5초 주기 — `onupdate=func.now()`).
    따라서 살아 있는 전사는 최대 수십 초 전 값을 갖는다. 8시간은 그 어떤 정상 진행과도
    겹치지 않는다.
    """
    if status not in STRANDED_STATUSES or updated_at is None:
        return False
    if now is None:
        now = datetime.now(timezone.utc)
    return (now - updated_at).total_seconds() >= timeout_sec


# ── 실행 ─────────────────────────────────────────────────────────────────────


@dataclass
class CleanupResult:
    """정리 결과. 로그·태스크 반환값·테스트 단언이 같은 것을 본다."""

    audio_deleted: int = 0
    audio_bytes_freed: int = 0
    orphan_wavs: int = 0
    orphan_bytes_freed: int = 0
    stranded: int = 0
    details: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "audio_deleted": self.audio_deleted,
            "audio_bytes_freed": self.audio_bytes_freed,
            "orphan_wavs": self.orphan_wavs,
            "orphan_bytes_freed": self.orphan_bytes_freed,
            "stranded": self.stranded,
        }


def _unlink(path: Path) -> int:
    """파일을 지우고 회수한 바이트를 돌려준다. 없으면 0 (api 가 먼저 지웠을 수 있다)."""
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.exception("파일 삭제 실패 %s", path)
        return 0
    return size


def expire_audio(session, now: datetime | None = None, audio_dir: str | Path = AUDIO_DIR) -> CleanupResult:
    """A. 7일 경과 오디오 삭제 (PRD D9). **회의록 본문은 건드리지 않는다.**

    `audio_key` 는 지우지 않고 남긴다 — 어떤 파일이 있었는지가 사후 추적에 필요하고,
    `audio_deleted_at` 이 "지워졌다"의 유일한 판정 기준이기 때문이다(api 도 같은 규칙).
    """
    result = CleanupResult()
    now = now or datetime.now(timezone.utc)

    rows = session.execute(
        select(Meeting).where(
            Meeting.audio_key.is_not(None),
            Meeting.audio_deleted_at.is_(None),
            Meeting.audio_expires_at.is_not(None),
            Meeting.audio_expires_at <= now,
        )
    ).scalars().all()

    for meeting in rows:
        # SQL 조건과 같은 판정을 순수 함수로 한 번 더 확인한다. 조건을 두 곳에 쓰는
        # 대신 **파괴 직전에 단일 규칙으로 다시 묻는** 쪽을 택했다 — 쿼리를 나중에
        # 손대는 사람이 규칙을 어기면 여기서 멈춘다.
        if not is_audio_expired(
            meeting.audio_key, meeting.audio_deleted_at, meeting.audio_expires_at, now
        ):
            log.warning("만료 판정 불일치 — 건너뛴다 meeting_id=%s", meeting.id)
            continue
        # **경로 조립은 api 와 같은 헬퍼로 한다** (8단계 이월 — 7단계 spec).
        # 예전에는 여기만 `base / meeting.audio_key` 로 basename 가드를 거치지 않았다.
        # 도달 불가한 경로였지만, 실제로 지우는 쪽에만 가드가 없는 비대칭은
        # "모르면 지우지 않는다"를 표방하는 이 모듈에서 그 자체로 결함이다.
        target = audio_file_path(meeting.audio_key, audio_dir)
        if target is None:
            log.warning("audio_key 가 비어 있다 — 건너뛴다 meeting_id=%s", meeting.id)
            continue
        freed = _unlink(target)
        meeting.audio_deleted_at = now
        result.audio_deleted += 1
        result.audio_bytes_freed += freed
        result.details.append(f"audio:{meeting.id}")
        log.info(
            "오디오 보관 만료 삭제 meeting_id=%s key=%s (%.1fMB) — 회의록 본문은 유지",
            meeting.id,
            meeting.audio_key,
            freed / 1024 / 1024,
        )

    session.commit()
    return result


def sweep_orphan_wavs(session, audio_dir: str | Path = AUDIO_DIR) -> CleanupResult:
    """B. 고아 `.16k.wav` 청소 (3단계 예측 → 하드 다운으로 실증)."""
    result = CleanupResult()
    base = Path(audio_dir)
    if not base.is_dir():
        return result

    # 사용 중 판정은 **회의 id 가 아니라 `audio_key` 에서** 만든다. wav 이름은
    # `normalized_wav()` 가 `원본.stem + .16k.wav` 로 짓기 때문이다(id 로 유추하면
    # 파일명 규칙이 바뀌는 날 조용히 어긋난다).
    busy = {
        Path(key).stem
        for key in session.execute(
            select(Meeting.audio_key).where(
                Meeting.status.in_(WAV_IN_USE_STATUSES), Meeting.audio_key.is_not(None)
            )
        ).scalars().all()
    }

    now = time.time()
    for entry in sorted(base.iterdir()):
        if not entry.is_file():
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue
        if not is_orphan_wav(
            entry.name, in_use=wav_stem(entry.name) in busy, age_sec=now - stat.st_mtime
        ):
            continue
        freed = _unlink(entry)
        result.orphan_wavs += 1
        result.orphan_bytes_freed += freed
        result.details.append(f"wav:{entry.name}")
        log.warning(
            "고아 정규화 wav 삭제 %s (%.1fMB, %.1f시간 경과) — 워커 강제 종료 잔존분",
            entry.name,
            freed / 1024 / 1024,
            (now - stat.st_mtime) / 3600,
        )
    return result


def reclaim_stranded(session, now: datetime | None = None) -> CleanupResult:
    """C. 좌초 레코드 회수 → `FAILED` + 사유 (PRD D11: 산출물은 보존).

    전사본·요약·태그를 지우지 않는다. `TRANSCRIBED`/`SUMMARIZING` 에서 좌초한 회의는
    전사본이 살아 있으므로 사용자가 **"요약만 재시도"** 한 번으로 3~5분에 끝낼 수 있다.
    """
    result = CleanupResult()
    now = now or datetime.now(timezone.utc)

    rows = session.execute(
        select(Meeting).where(Meeting.status.in_(STRANDED_STATUSES))
    ).scalars().all()

    for meeting in rows:
        if not is_stranded(meeting.status, meeting.updated_at, now):
            continue
        stale_h = (now - meeting.updated_at).total_seconds() / 3600
        log.warning(
            "좌초 레코드 회수 meeting_id=%s status=%s (%.1f시간 정체) → FAILED",
            meeting.id,
            meeting.status,
            stale_h,
        )
        meeting.status = STATUS_FAILED
        meeting.error = STRANDED_ERROR
        meeting.eta_sec = None
        result.stranded += 1
        result.details.append(f"stranded:{meeting.id}")

    session.commit()
    return result


def run_cleanup(session, now: datetime | None = None, audio_dir: str | Path = AUDIO_DIR) -> CleanupResult:
    """A·B·C 를 순서대로. **하나가 실패해도 나머지는 돈다.**

    셋은 서로 독립적이고, 무인으로 도는 작업이므로 한 단계의 예외가 나머지를 영구히
    막게 두지 않는다(다음 실행은 24시간 뒤다).
    """
    total = CleanupResult()
    for step, fn in (
        ("만료 오디오", lambda: expire_audio(session, now, audio_dir)),
        ("고아 wav", lambda: sweep_orphan_wavs(session, audio_dir)),
        ("좌초 레코드", lambda: reclaim_stranded(session, now)),
    ):
        try:
            part = fn()
        except Exception:
            log.exception("정리 단계 실패 — 나머지는 계속한다: %s", step)
            session.rollback()
            continue
        total.audio_deleted += part.audio_deleted
        total.audio_bytes_freed += part.audio_bytes_freed
        total.orphan_wavs += part.orphan_wavs
        total.orphan_bytes_freed += part.orphan_bytes_freed
        total.stranded += part.stranded
        total.details.extend(part.details)
    return total


@celery_app.task(name=CLEANUP_TASK)
def daily_cleanup() -> dict:
    """beat 진입점 (`app/celery_app.py` 의 `beat_schedule`, 하루 1회).

    주기를 하루 1회보다 촘촘하게 잡지 않는다. 보관 기간이 **일 단위**(7일)라 시간
    단위로 도는 이득이 없고, 하드 다운 원인이 규명되지 않은 상태에서 무인으로 도는
    작업의 빈도를 늘릴 이유가 없다.
    """
    session = SessionLocal()
    started = time.monotonic()
    try:
        result = run_cleanup(session)
        log.info(
            "정리 완료 (%.1f초) 오디오 %d건 %.1fMB · 고아 wav %d건 %.1fMB · 좌초 회수 %d건 %s",
            time.monotonic() - started,
            result.audio_deleted,
            result.audio_bytes_freed / 1024 / 1024,
            result.orphan_wavs,
            result.orphan_bytes_freed / 1024 / 1024,
            result.stranded,
            result.details or "",
        )
        return result.as_dict()
    finally:
        session.close()
