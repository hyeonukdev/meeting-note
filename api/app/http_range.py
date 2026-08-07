"""HTTP Range 헤더 파싱 (RFC 9110 §14) — `GET /api/meetings/{id}/audio` 전용.

**독립 모듈인 이유는 하나다: 회귀 테스트가 fastapi 없이 돌아야 한다.**
테스트는 worker 컨테이너에서 실행되는데(`docker compose exec worker python -m pytest
/srv/tests`) worker 이미지에는 fastapi 가 없다. 파싱을 `routers/meetings.py` 에 두면
`import app.routers.meetings` 가 fastapi 를 끌어와 테스트가 통째로 죽는다. 그래서
**정책(어디부터 어디까지 보낼 것인가)만 여기에 순수 함수로 두고**, 응답 조립은
라우터가 한다.

왜 Range 가 필요한가 (PRD 12장): 120분 회의 원본은 수십~수백 MB 다. Range 가 없으면
브라우저 `<audio>` 의 탐색(seek)이 **파일을 처음부터 다시 받는다.** 회의 중반을
확인하려는 사용자가 매번 전체를 내려받게 되고, 그동안 api 워커 스레드가 붙잡힌다.
"""

from __future__ import annotations


class RangeNotSatisfiable(ValueError):
    """요청한 구간이 파일 밖이다 → 416 + `Content-Range: bytes */{size}`."""


def parse_byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """`Range` 헤더 → 실제로 보낼 `(start, end)` (둘 다 포함, 0-기준).

    Returns:
        None 이면 **전체를 보낸다**(200). Range 가 없거나, 우리가 다루지 않는 형태라서
        무시하는 경우다. RFC 는 이해하지 못한 Range 를 무시하고 200 으로 응답하는 것을
        허용한다 — 잘못 해석해 엉뚱한 구간을 주는 것보다 안전하다.

    Raises:
        RangeNotSatisfiable: 문법은 맞는데 파일 밖을 가리킨다.

    다루는 형태 (`<audio>` 가 실제로 보내는 것 전부):
        `bytes=0-`         처음부터 끝까지 (크롬이 재생 시작 시 보낸다)
        `bytes=1000-2000`  닫힌 구간
        `bytes=-500`       마지막 500바이트 (컨테이너 꼬리의 인덱스를 읽을 때)

    다루지 않는 형태는 None(전체 전송)으로 떨어뜨린다:
        다중 범위(`bytes=0-99,200-299`) — multipart/byteranges 응답이 필요한데
        오디오 재생에는 쓰이지 않는다. 그 한 줄을 위해 응답 조립을 복잡하게 만들지 않는다.
    """
    if not header or size <= 0:
        return None

    value = header.strip()
    unit, _, spec = value.partition("=")
    if unit.strip().lower() != "bytes" or not spec.strip():
        return None
    if "," in spec:
        return None  # 다중 범위 — 전체를 보낸다

    first, sep, last = spec.strip().partition("-")
    if not sep:
        return None  # `bytes=100` 처럼 하이픈이 없다 → 문법 위반, 무시

    first, last = first.strip(), last.strip()

    try:
        if not first:
            # suffix-range: 마지막 N 바이트. N=0 은 "0바이트 요청"이라 만족시킬 수 없다.
            suffix = int(last)
            if suffix <= 0:
                raise RangeNotSatisfiable(f"bytes=-{last}")
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(first)
            end = int(last) if last else size - 1
    except RangeNotSatisfiable:
        raise
    except ValueError:
        return None  # 숫자가 아니다 → 무시하고 전체 전송

    if start < 0 or start >= size or end < start:
        raise RangeNotSatisfiable(header)

    # 파일 끝을 넘는 end 는 잘라서 만족시킨다(RFC 가 요구하는 동작).
    return start, min(end, size - 1)


def content_range(start: int, end: int, size: int) -> str:
    """`Content-Range: bytes 0-1023/20480`."""
    return f"bytes {start}-{end}/{size}"


# 확장자 → 재생용 MIME. 원본 파일명을 저장하지 않으므로(라우터 `_safe_ext`) 확장자가
# 우리가 아는 유일한 단서다. 모르면 `application/octet-stream` 으로 두는데, 그러면
# 브라우저가 재생 대신 내려받기로 처리할 수 있다 — 그래서 흔한 것을 다 적어 둔다.
AUDIO_MEDIA_TYPES = {
    ".webm": "audio/webm",       # MediaRecorder 기본 (6단계 녹음 경로)
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".mpga": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".amr": "audio/amr",
    ".3gp": "audio/3gpp",
    ".caf": "audio/x-caf",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
}


def media_type_for(key: str | None) -> str:
    """저장 키(`00000061.webm`)에서 재생용 MIME 을 고른다."""
    name = str(key or "").lower()
    dot = name.rfind(".")
    return AUDIO_MEDIA_TYPES.get(name[dot:], "application/octet-stream") if dot > 0 else "application/octet-stream"
