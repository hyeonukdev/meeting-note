"""오디오 정규화 — ffprobe 길이 측정 · 125분 상한 · ffmpeg 16kHz mono wav (PRD 6.2 NORMALIZING).

이 모듈은 **컨테이너 없이도 호출할 수 있는 순수 함수**만 담는다(DB·celery 의존 없음).
그래서 `pipeline-benchmarker` 가 `probe_duration_sec` / `to_wav` 를 직접 불러 계측할 수 있다.

두 가지 불변식을 코드로 고정한다:

1. **125분 초과는 거부한다** (PRD 12장). api 이미지에는 ffmpeg 가 없어(경량 유지) 길이 검사를
   여기까지 미뤘다. 상한을 넘긴 파일은 정규화 전에 걸러 전사 CPU 를 한 톨도 쓰지 않는다.
2. **wav 중간파일은 전사 직후 즉시 삭제한다** (PRD D9). 16kHz mono s16le 는 초당 32KB —
   60분이 약 115MB, 125분이 약 240MB 다. 이것이 audio-data 볼륨에 쌓이면 디스크가 마른다.
   그래서 `normalized_wav()` 컨텍스트 매니저의 finally 에서 지운다 — 전사가 예외로 죽어도
   wav 는 남지 않는다(원본은 재처리를 위해 보존한다, PRD D11).
"""

from __future__ import annotations

import logging
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.config import MAX_AUDIO_MINUTES

log = logging.getLogger("meetingnote.worker.audio")

MAX_AUDIO_SEC = MAX_AUDIO_MINUTES * 60

# 16kHz mono — Whisper 의 입력 사양. 이 값을 바꾸면 전사 품질이 떨어진다.
WAV_SAMPLE_RATE = 16000
WAV_CHANNELS = 1
# 정규화된 wav 의 파일명 접미사. 원본과 같은 디렉터리에 두고 즉시 지운다.
WAV_SUFFIX = ".16k.wav"

# ffprobe 는 메타데이터만 읽으므로 즉시 끝난다. 매달리면 워커가 막히므로 상한을 둔다.
_PROBE_TIMEOUT_SEC = 60
# 전체 디코드(길이 폴백)와 wav 변환은 길이에 비례한다. 125분 파일도 CPU 로 수 분이면
# 끝나므로 1시간이면 "정상 처리"와 "매달림"을 구분하는 데 충분하다.
_DECODE_TIMEOUT_SEC = 3600


class AudioError(RuntimeError):
    """오디오 처리 실패. 메시지는 사용자에게 그대로 보여줄 한국어 문장으로 만든다."""


class AudioTooLongError(AudioError):
    """길이 상한(125분) 초과. 재시도해도 같은 결과이므로 즉시 FAILED 로 떨군다."""


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    """외부 명령 실행. `-nostdin` 을 쓰는 곳에서도 stdin 은 확실히 끊는다.

    celery 워커는 tty 가 없으므로 ffmpeg 가 stdin 을 기다리면 영구히 멈춘다.
    """
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _probe_field(src: Path, entries: str, extra: list[str]) -> float | None:
    """ffprobe 로 duration 한 값만 뽑는다. 없거나 해석 불가면 None."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        *extra,
        "-show_entries",
        entries,
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(src),
    ]
    proc = _run(cmd, _PROBE_TIMEOUT_SEC)
    if proc.returncode != 0:
        log.debug("ffprobe(%s) rc=%s stderr=%s", entries, proc.returncode, proc.stderr.strip())
        return None
    raw = (proc.stdout or "").strip().splitlines()
    for line in raw:
        line = line.strip()
        if not line or line.upper() == "N/A":
            continue
        try:
            value = float(line)
        except ValueError:
            continue
        if value > 0:
            return value
    return None


_TIME_RE = re.compile(r"time=(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")


def _decode_duration(src: Path) -> float | None:
    """컨테이너 메타데이터가 없을 때의 폴백 — 전체 디코드로 실제 길이를 잰다.

    MediaRecorder 가 만든 webm 은 스트리밍 산출물이라 컨테이너에 duration 이 비어 있는
    경우가 흔하다(6단계 녹음 경로가 정확히 그 형식이다). 그때 길이를 모른다고 처리를
    포기하면 녹음 자체를 잃으므로, 비싸지만 확실한 방법으로 한 번 더 시도한다.
    """
    proc = _run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-i", str(src), "-vn", "-f", "null", "-"],
        _DECODE_TIMEOUT_SEC,
    )
    matches = _TIME_RE.findall(proc.stderr or "")
    if not matches:
        return None
    hh, mm, ss = matches[-1]
    return int(hh) * 3600 + int(mm) * 60 + float(ss)


def probe_duration_sec(src: str | Path) -> float:
    """오디오 길이(초). 판별 못 하면 `AudioError`.

    format → 오디오 스트림 → 전체 디코드 순으로 시도한다. 앞의 두 개는 즉시 끝나고,
    마지막은 길이에 비례하지만 확실하다.
    """
    src = Path(src)
    if not src.exists():
        raise AudioError(f"오디오 파일을 찾을 수 없습니다: {src.name}")

    for entries, extra in (
        ("format=duration", []),
        ("stream=duration", ["-select_streams", "a:0"]),
    ):
        value = _probe_field(src, entries, extra)
        if value is not None:
            return value

    log.warning("ffprobe 로 길이를 얻지 못해 전체 디코드로 재시도한다: %s", src.name)
    value = _decode_duration(src)
    if value is not None and value > 0:
        return value

    raise AudioError("오디오 길이를 확인할 수 없습니다. 파일이 손상되었을 수 있습니다.")


def check_duration_limit(duration_sec: float, limit_sec: int = MAX_AUDIO_SEC) -> None:
    """길이 상한 검사 (PRD 12장 "오디오 길이 125분 초과는 거부").

    측정과 판정을 나눠 둔 이유: 측정은 재사용 가치가 있고(진행률·ETA 가 이 값을 쓴다),
    판정은 정책이라 단독으로 테스트되어야 한다.
    """
    if duration_sec > limit_sec:
        raise AudioTooLongError(
            f"오디오 길이 {duration_sec / 60:.1f}분이 상한 {limit_sec // 60}분을 초과했습니다. "
            "회의를 나눠 올려 주세요."
        )


def to_wav(src: str | Path, dst: str | Path) -> Path:
    """16kHz mono s16le wav 로 변환 (PRD 6.2 NORMALIZING). 반환값은 dst 경로.

    `-vn` 으로 영상 스트림을 버린다(화면 녹화 파일이 올라와도 오디오만 쓴다).
    실패하면 반쪽 wav 를 지우고 `AudioError` — 반쪽 파일을 전사에 넘기지 않는다.
    """
    src, dst = Path(src), Path(dst)
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-vn",
        "-ac",
        str(WAV_CHANNELS),
        "-ar",
        str(WAV_SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        str(dst),
    ]
    try:
        proc = _run(cmd, _DECODE_TIMEOUT_SEC)
    except subprocess.TimeoutExpired as exc:
        dst.unlink(missing_ok=True)
        raise AudioError("오디오 변환이 시간 내에 끝나지 않았습니다.") from exc

    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        dst.unlink(missing_ok=True)
        detail = (proc.stderr or "").strip().splitlines()
        tail = detail[-1] if detail else f"ffmpeg 종료코드 {proc.returncode}"
        raise AudioError(f"오디오 변환에 실패했습니다: {tail}")

    log.info(
        "정규화 완료 %s → %s (%.1fMB)",
        src.name,
        dst.name,
        dst.stat().st_size / 1024 / 1024,
    )
    return dst


@contextmanager
def normalized_wav(src: str | Path, work_dir: str | Path | None = None) -> Iterator[Path]:
    """정규화 wav 를 만들어 넘기고, **블록을 벗어나면 반드시 지운다** (PRD D9).

    finally 에서 지우므로 전사가 예외로 죽어도 wav 는 남지 않는다. 원본은 건드리지
    않는다 — 실패해도 재처리(7단계)를 할 수 있어야 한다(PRD D11).
    """
    src = Path(src)
    base = Path(work_dir) if work_dir else src.parent
    dst = base / f"{src.stem}{WAV_SUFFIX}"
    try:
        yield to_wav(src, dst)
    finally:
        if dst.exists():
            size = dst.stat().st_size
            dst.unlink(missing_ok=True)
            log.info("wav 중간파일 삭제 %s (%.1fMB)", dst.name, size / 1024 / 1024)
