"""값 정규화 회귀 — NUL·전각·제로폭 (B-9 · B-10).

DB 를 쓰지 않는다. 전부 순수 함수다.

보이지 않는 문자는 **코드포인트로** 만든다. 소스에 직접 넣으면 이 파일을 읽는 사람이
무엇을 검사하는지 알 수 없고, 편집기가 조용히 지워도 테스트가 통과해 버린다.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.models import alias_key, strip_invisible
from app.schemas import TagOptionCreate

ZWSP = chr(0x200B)  # zero width space
BOM = chr(0xFEFF)
FULLWIDTH_P = chr(0xFF30)  # Ｐ


class TestStripInvisible:
    def test_nul_and_control_chars_removed(self):
        # `str.strip()` 은 NUL 을 지우지 않는다 → psycopg DataError → 500 이었다.
        assert strip_invisible("a\x00b") == "ab"
        assert strip_invisible("a\x07b\x1fc") == "abc"

    def test_tab_newline_survive_as_whitespace(self):
        # 공백류는 지우지 않는다 — 접는 것은 호출자(`_WS_RE`)의 몫이다.
        assert strip_invisible("a\tb\nc") == "a\tb\nc"

    def test_zero_width_removed(self):
        assert strip_invisible(f"회{ZWSP}고") == "회고"
        assert strip_invisible(f"{BOM}회고") == "회고"


class TestAliasKey:
    def test_fullwidth_folds_to_ascii(self):
        # 전각 P 로 UNIQUE(category_id, value) 를 우회한 중복이 둘 다 enum 에 실렸다.
        assert alias_key(f"{FULLWIDTH_P}athQuant") == alias_key("PathQuant")

    def test_zero_width_does_not_change_key(self):
        assert alias_key(f"회{ZWSP}고") == alias_key("회고")

    def test_case_and_space_folded(self):
        assert alias_key("  Word  ") == alias_key("word")

    def test_punctuation_kept(self):
        # `C++` 과 `C` 는 다른 항목이다 — 부호를 지우면 서로 다른 값이 한 키가 된다.
        assert alias_key("C++") != alias_key("C")

    def test_empty_like_values(self):
        assert alias_key(None) == ""
        assert alias_key(ZWSP) == ""


class TestTagOptionCreateValidation:
    def test_nul_is_stripped_not_500(self):
        assert TagOptionCreate(category_id=1, value="a\x00b").value == "ab"

    def test_zero_width_only_value_rejected(self):
        # 예전에는 통과해서 "보이지 않는 이름"의 항목이 마스터에 등록됐다.
        with pytest.raises(ValidationError):
            TagOptionCreate(category_id=1, value=ZWSP)

    def test_blank_rejected(self):
        with pytest.raises(ValidationError):
            TagOptionCreate(category_id=1, value="   ")

    def test_newline_collapsed(self):
        assert TagOptionCreate(category_id=1, value="a\nb").value == "a b"
