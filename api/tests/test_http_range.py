"""HTTP Range 파싱 회귀 (7단계) — 120분 원본의 탐색(seek)이 성립하는 근거.

Range 를 잘못 해석하면 증상이 "재생은 되는데 가끔 이상한 데서 시작한다"로 나타나
재현이 어렵다. 파싱만 따로 걸어 둔다.

`app/http_range.py` 는 fastapi 를 import 하지 않는다 — worker 컨테이너에서 도는
테스트가 그 모듈을 그대로 가져올 수 있어야 하기 때문이다.
"""

from __future__ import annotations

import pytest

from app.http_range import (
    RangeNotSatisfiable,
    content_range,
    media_type_for,
    parse_byte_range,
)

SIZE = 1000


class TestParse:
    def test_no_header_means_full_body(self):
        assert parse_byte_range(None, SIZE) is None
        assert parse_byte_range("", SIZE) is None

    def test_open_ended_start(self):
        """크롬이 재생을 시작할 때 보내는 형태."""
        assert parse_byte_range("bytes=0-", SIZE) == (0, 999)

    def test_seek_to_the_middle(self):
        assert parse_byte_range("bytes=500-", SIZE) == (500, 999)

    def test_closed_range(self):
        assert parse_byte_range("bytes=100-199", SIZE) == (100, 199)

    def test_suffix_range(self):
        """컨테이너 꼬리의 인덱스를 읽을 때 쓰인다(webm/mp4 공통)."""
        assert parse_byte_range("bytes=-300", SIZE) == (700, 999)

    def test_suffix_larger_than_file_clamps_to_start(self):
        assert parse_byte_range("bytes=-5000", SIZE) == (0, 999)

    def test_end_past_eof_is_clamped(self):
        assert parse_byte_range("bytes=900-99999", SIZE) == (900, 999)

    def test_whitespace_and_case(self):
        assert parse_byte_range("  BYTES = 10-20 ", SIZE) == (10, 20)

    def test_start_past_eof_is_416(self):
        with pytest.raises(RangeNotSatisfiable):
            parse_byte_range("bytes=1000-", SIZE)

    def test_reversed_range_is_416(self):
        with pytest.raises(RangeNotSatisfiable):
            parse_byte_range("bytes=200-100", SIZE)

    def test_zero_length_suffix_is_416(self):
        with pytest.raises(RangeNotSatisfiable):
            parse_byte_range("bytes=-0", SIZE)

    def test_multi_range_falls_back_to_full_body(self):
        """multipart/byteranges 를 만들지 않는다. 오디오 재생에 쓰이지 않는 형태다."""
        assert parse_byte_range("bytes=0-99,200-299", SIZE) is None

    def test_garbage_is_ignored_not_fatal(self):
        assert parse_byte_range("items=0-99", SIZE) is None
        assert parse_byte_range("bytes=abc-def", SIZE) is None
        assert parse_byte_range("bytes=100", SIZE) is None

    def test_empty_file_never_produces_a_range(self):
        assert parse_byte_range("bytes=0-", 0) is None

    def test_content_range_header(self):
        assert content_range(0, 999, 1000) == "bytes 0-999/1000"


class TestMediaType:
    def test_recording_path_is_webm(self):
        """6단계 녹음(MediaRecorder)이 만드는 것이 이 형식이다."""
        assert media_type_for("00000061.webm") == "audio/webm"

    def test_common_uploads(self):
        assert media_type_for("a.m4a") == "audio/mp4"
        assert media_type_for("a.MP3") == "audio/mpeg"
        assert media_type_for("a.wav") == "audio/wav"

    def test_unknown_falls_back(self):
        assert media_type_for("a.bin") == "application/octet-stream"
        assert media_type_for(None) == "application/octet-stream"
        assert media_type_for("noext") == "application/octet-stream"
