"""요약 파이프라인 회귀 — 빈 전사·비문자열 응답·컨텍스트 예산 (B-5 · B-6 · B-11 · A-5).

**Ollama 를 부르지 않는다.** `refine(generate=…)` 에 가짜 응답 함수를 주입해 순수
파이프라인만 돌린다 — 이 서버는 요약 1건만으로 GPU 전력이 상한(390W)에 붙는다.
"""

from __future__ import annotations

import logging

import pytest

from worker.summarize import (
    OWNER_LIST_MAX_CHARS,
    TAG_LIST_MAX_CHARS_TOTAL,
    SummarizeError,
    build_prompt,
    chunk,
    clip_tag_options,
    refine,
    resolve_owner,
)

EMPTY_RESPONSE = {
    "rolling_summary": "",
    "summary_md": "",
    "discussion": [],
    "decisions": [],
    "action_items": [],
    "next_agenda": [],
    "project_notes": [],
}


def _generate(payload):
    """`(프롬프트, 스키마) -> dict` 주입용. 호출된 프롬프트를 함께 모아 준다."""
    seen = []

    def call(prompt, schema):
        seen.append(prompt)
        return payload

    return call, seen


# ── B-5 빈 전사 ──────────────────────────────────────────────────────────────


class TestEmptyTranscript:
    def test_chunk_of_empty_text_is_empty(self):
        assert chunk("") == []
        assert chunk("   \n  \n ") == []

    def test_refine_of_no_chunks_raises(self):
        """`refine([])` 은 여전히 던진다 — 빈 전사 처리는 **호출자**의 책임이다.

        `worker/tasks.py::_summarize_meeting` 이 청크 0개를 먼저 걸러 LLM 을 부르지
        않고 종료한다(`test_tasks.py`). 이 함수까지 조용히 성공시키면 "요약할 것이
        없는데 요약이 있다"는 상태를 만들 수 있다.
        """
        with pytest.raises(SummarizeError):
            refine([])


# ── B-11 비문자열 응답 방어 ──────────────────────────────────────────────────


class TestMalformedResponse:
    def test_non_string_summary_md_does_not_kill_the_summary(self):
        """`{"summary_md": 123}` 하나에 요약 전체를 잃지 않는다.

        예전에는 `.strip()` 이 `AttributeError` 를 던져 회의가 FAILED 로 끝났다.
        """
        payload = {**EMPTY_RESPONSE, "summary_md": 123, "decisions": ["결정 하나"]}
        call, _ = _generate(payload)
        result = refine(["본문"], generate=call)
        assert isinstance(result.summary_md, str)
        assert result.decisions == ["결정 하나"]

    def test_non_string_rolling_summary_is_absorbed(self):
        payload = {**EMPTY_RESPONSE, "rolling_summary": {"a": 1}, "summary_md": "요약"}
        call, _ = _generate(payload)
        result = refine(["본문"], generate=call)
        assert result.rolling_summary == ""
        assert result.summary_md == "요약"

    def test_summary_md_keeps_line_breaks(self):
        """마크다운 불릿은 줄바꿈이 살아 있어야 한다 — 공백으로 접으면 안 된다."""
        payload = {**EMPTY_RESPONSE, "summary_md": "- 첫째\n- 둘째"}
        call, _ = _generate(payload)
        assert refine(["본문"], generate=call).summary_md == "- 첫째\n- 둘째"


# ── A-5 한자 혼입 관측 ───────────────────────────────────────────────────────


class TestCjkWarning:
    def test_mixed_chinese_is_logged(self, caplog):
        """지우지는 않되 **관측 가능**해야 한다(정당한 한자 고유명사를 지우면 안 된다)."""
        payload = {
            **EMPTY_RESPONSE,
            "discussion": [
                {"topic": "과거 소프트웨어 개발 일지管理经验", "detail": "내용"}
            ],
        }
        call, _ = _generate(payload)
        with caplog.at_level(logging.WARNING, logger="meetingnote.worker.summarize"):
            result = refine(["본문"], generate=call)
        assert result.discussion[0]["topic"].endswith("管理经验")  # 지우지 않는다
        assert any("한자" in rec.getMessage() for rec in caplog.records)

    def test_plain_korean_does_not_warn(self, caplog):
        payload = {**EMPTY_RESPONSE, "decisions": ["다음 주까지 초안을 만든다"]}
        call, _ = _generate(payload)
        with caplog.at_level(logging.WARNING, logger="meetingnote.worker.summarize"):
            refine(["본문"], generate=call)
        assert not [r for r in caplog.records if "한자" in r.getMessage()]


# ── B-6 컨텍스트 예산 ────────────────────────────────────────────────────────


class TestContextBudget:
    def test_tag_master_is_clipped(self, caplog):
        big = {
            "참석자": [f"참석자{i:03d}" for i in range(60)],
            "제품": [f"제품이름{i:03d}" for i in range(80)],
            "프로젝트/에픽": [f"프로젝트{i:03d}" for i in range(60)],
        }
        with caplog.at_level(logging.WARNING, logger="meetingnote.worker.summarize"):
            clipped = clip_tag_options(big)
        listed = sum(len(v) + 2 for values in clipped.values() for v in values)
        assert listed <= TAG_LIST_MAX_CHARS_TOTAL + 64  # 카테고리당 마지막 항목 여유
        assert sum(len(v) for v in clipped.values()) < sum(len(v) for v in big.values())
        assert caplog.records, "조용히 자르면 안 된다 — 경고가 남아야 한다"

    def test_small_master_is_untouched(self):
        small = {"참석자": ["민수", "지영"], "제품": ["한글과컴퓨터"]}
        assert clip_tag_options(small) == small

    def test_prompt_stays_within_budget(self):
        """마스터가 아무리 커도 프롬프트가 8192 예산을 넘기지 않는다."""
        big = {
            "참석자": [f"참석자{i:03d}" for i in range(60)],
            "제품": [f"제품이름{i:03d}" for i in range(80)],
        }
        owners = [f"참석자{i:03d}" for i in range(60)]
        payload = {**EMPTY_RESPONSE, "summary_md": "요약"}
        call, prompts = _generate(payload)
        refine(["가" * 4000], owners=owners, tag_options=big, generate=call)
        # 지침 + 나열 + 청크 4,000자. 0.52토큰/자 기준 8192 토큰 = 약 15,700자.
        assert len(prompts[0]) < 9000, len(prompts[0])

    def test_owner_list_is_clipped(self):
        owners = [f"참석자{i:03d}" for i in range(200)]
        payload = {**EMPTY_RESPONSE, "summary_md": "요약"}
        call, prompts = _generate(payload)
        refine(["본문"], owners=owners, generate=call)
        block = [b for b in prompts[0].split("\n\n") if b.startswith("참석자 목록")][0]
        assert len(block) < OWNER_LIST_MAX_CHARS + 100


# ── 담당자 정규화 순서 (4단계 필수 이월) ─────────────────────────────────────


class TestResolveOwnerOrder:
    """**별칭 → 존칭 제거 → 별칭 재조회 → enum 비교.** 대조군: 별칭표 유/무."""

    def test_alias_absorbed_before_enum(self):
        table = {"김민수": "민수", "민수님": "민수", "민수": "민수"}
        assert resolve_owner("김민수", table) == "민수"
        assert resolve_owner("민수님", table) == "민수"

    def test_honorific_stripped_then_alias_looked_up_again(self):
        # 마스터에 `민수님` 은 없고 `김민수` 만 있는 흔한 경우.
        table = {"김민수": "민수", "민수": "민수"}
        assert resolve_owner("김민수님", table) == "민수"

    def test_without_alias_table_only_honorific_is_stripped(self):
        assert resolve_owner("민수님", None) == "민수"
        assert resolve_owner("김민수", None) == "김민수"

    def test_dropped_owner_is_reported_not_silently_lost(self):
        payload = {
            **EMPTY_RESPONSE,
            "summary_md": "요약",
            "action_items": [
                {"content": "초안 작성", "owner": "도현님", "due_date": ""},
                {"content": "검토", "owner": "민수님", "due_date": "다음 주"},
            ],
        }
        call, _ = _generate(payload)
        result = refine(
            ["본문"],
            owners=["민수"],
            owner_aliases={"민수": "민수", "민수님": "민수"},
            generate=call,
        )
        owners = {i["content"]: i["owner"] for i in result.action_items}
        assert owners["검토"] == "민수"  # 별칭·존칭을 넘어 살아남는다
        assert owners["초안 작성"] == ""  # 마스터 밖이라 비운다
        assert result.dropped_owners == ["도현"]  # **조용히 사라지지 않는다**


# ── 프롬프트 규칙 (A-4) ──────────────────────────────────────────────────────


class TestPromptRules:
    def test_product_rule_is_present(self):
        prompt = build_prompt("본문", index=1, total=1)
        assert "일반명사를 목록의 제품명으로 바꿔 고르지 않는다" in prompt
        assert "전사 오류로 이름이 깨져 보이는 제품은 아무것도 고르지 않는다" in prompt

    def test_hangul_only_rule_is_present(self):
        prompt = build_prompt("본문", index=1, total=1)
        assert "한자·중국어·영문 문장을 섞지 않는다" in prompt
