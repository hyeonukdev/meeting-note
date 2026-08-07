"""6단계 이월 필수 — `action_items[].owner` 최소 근거 검사 + 프롬프트 규칙 + 업로드 형식.

5단계까지의 비대칭: 참석자 **태그**는 녹취록에 근거가 없으면 폐기되는데, 같은 사람에게
**일이 배정되는 것**은 통과했다. 동적 enum 은 "없는 이름을 지어내기"만 막고 "있는 이름을
근거 없이 고르기"는 막지 못한다. 아래 첫 번째 클래스가 그 구멍을 고정한다.

**Ollama·GPU 를 쓰지 않는다.** `refine(generate=…)` 에 가짜 응답을 주입한 순수 함수 검증이다.
"""

from __future__ import annotations

from app.models import is_audio_upload
from worker.summarize import build_prompt, refine

EMPTY_RESPONSE = {
    "rolling_summary": "",
    "summary_md": "",
    "discussion": [],
    "decisions": [],
    "action_items": [],
    "next_agenda": [],
    "project_notes": [],
}

# 5단계 실측 전사본과 같은 성질의 본문: `민수` 는 한 번도 불리지 않고 `지영` 만 나온다.
TRANSCRIPT = (
    "지영이 다음 주까지 온보딩 문서를 정리하기로 했습니다. "
    "복합 인덱스는 스테이징에 먼저 적용하고 결과를 보기로 했습니다."
)


def _call(payload):
    def generate(prompt, schema):
        return payload

    return generate


def _owners(result):
    return {item["content"]: item["owner"] for item in result.action_items}


# ── (A) owner 근거 검사 ──────────────────────────────────────────────────────


class TestOwnerGrounding:
    PAYLOAD = {
        **EMPTY_RESPONSE,
        "summary_md": "요약",
        "action_items": [
            {"content": "온보딩 문서 정리", "owner": "지영", "due_date": "다음 주"},
            {"content": "인덱스 적용", "owner": "민수", "due_date": ""},
        ],
    }

    def test_ungrounded_owner_is_emptied_and_reported(self):
        """마스터에 있어도 녹취록에 이름이 없으면 담당자로 쓰지 않는다."""
        result = refine(
            ["본문"],
            owners=["민수", "지영"],
            transcript=TRANSCRIPT,
            generate=_call(self.PAYLOAD),
        )
        owners = _owners(result)
        assert owners["온보딩 문서 정리"] == "지영"  # 녹취록에 등장 → 그대로
        assert owners["인덱스 적용"] == ""  # 등장 0회 → 비운다
        # **조용히 사라지지 않는다** — 기존 유실 가시화 경로(summaries.owner_dropped)를 탄다.
        assert result.dropped_owners == ["민수"]

    def test_without_transcript_nothing_changes(self):
        """전사본을 모르면 판단하지 않는다 — 4·5단계와 동일하게 동작한다."""
        result = refine(
            ["본문"], owners=["민수", "지영"], generate=_call(self.PAYLOAD)
        )
        owners = _owners(result)
        assert owners["인덱스 적용"] == "민수"
        assert result.dropped_owners == []

    def test_grounding_applies_without_owner_master(self):
        """참석자 마스터가 비어 있어도(enum 미적용) 근거 검사는 그대로 걸린다."""
        result = refine(["본문"], transcript=TRANSCRIPT, generate=_call(self.PAYLOAD))
        owners = _owners(result)
        assert owners["온보딩 문서 정리"] == "지영"
        assert owners["인덱스 적용"] == ""
        assert result.dropped_owners == ["민수"]

    def test_alias_is_grounded_by_its_full_name(self):
        """마스터 표기는 `민수` 인데 녹취록이 `김민수` 로 부른 경우 — 살아남아야 한다.

        근거 검사가 정식값만 봤다면 실제 담당자가 사라진다. 별칭 역인덱스가 그것을 막는다.
        """
        payload = {
            **EMPTY_RESPONSE,
            "summary_md": "요약",
            "action_items": [{"content": "검토", "owner": "민수님", "due_date": ""}],
        }
        result = refine(
            ["본문"],
            owners=["민수"],
            owner_aliases={"민수": "민수", "김민수": "민수", "민수님": "민수"},
            transcript="김민수가 검토하기로 했습니다.",
            generate=_call(payload),
        )
        assert _owners(result)["검토"] == "민수"
        assert result.dropped_owners == []

    def test_summarize_passes_transcript_by_default(self):
        """`summarize(text)` 는 전사본을 손에 들고 있으므로 검사를 스스로 켠다."""
        from worker.summarize import summarize

        result = summarize(
            TRANSCRIPT, owners=["민수", "지영"], generate=_call(self.PAYLOAD)
        )
        assert _owners(result)["인덱스 적용"] == ""
        assert result.dropped_owners == ["민수"]


# ── (B)(C) 프롬프트 규칙 6 ───────────────────────────────────────────────────


class TestRuleSixWidened:
    """`(한컴)` 이 `(H5)` 를 대체했고, 설명용 가정이 discussion 에서 사실로 굳었다."""

    def test_parenthesis_ban_is_explicit(self):
        prompt = build_prompt("본문", index=1, total=1)
        assert "괄호로 실제 이름을 보충하지 않는다" in prompt
        assert "(한컴)" in prompt  # 실측된 사례를 예시로 못박는다

    def test_rule_six_covers_discussion(self):
        prompt = build_prompt("본문", index=1, total=1)
        assert "discussion.detail 도 예외가 아니다" in prompt
        assert "그 사례를 들었음" in prompt


# ── (D) 업로드 형식 한 줄 검증 ───────────────────────────────────────────────


class TestAudioUploadCheck:
    """**관대해야 한다** — 기존 정상 경로를 하나도 막지 않는 것이 이 검사의 전제다."""

    def test_mediarecorder_mime_with_parameters_passes(self):
        assert is_audio_upload("audio/webm;codecs=opus", "recording.webm")
        assert is_audio_upload("audio/ogg; codecs=opus", "recording.ogg")

    def test_known_audio_types_pass(self):
        for mime, name in (
            ("audio/wav", "a.wav"),
            ("audio/mpeg", "a.mp3"),
            ("audio/mp4", "a.m4a"),
            ("audio/x-m4a", "a.m4a"),
            ("video/mp4", "a.mp4"),
        ):
            assert is_audio_upload(mime, name), mime

    def test_generic_types_pass(self):
        """브라우저·curl 이 형식을 모를 때 붙이는 타입까지 막으면 정상 업로드가 막힌다."""
        assert is_audio_upload("application/octet-stream", "recording.webm")
        assert is_audio_upload("", "recording.webm")
        assert is_audio_upload(None, "recording.webm")

    def test_extension_fallback_passes(self):
        """타입이 엉뚱해도 확장자가 오디오면 통과시킨다(프록시가 타입을 바꾸는 경우)."""
        assert is_audio_upload("text/plain", "meeting.m4a")

    def test_documents_are_rejected(self):
        assert not is_audio_upload("application/pdf", "회의자료.pdf")
        assert not is_audio_upload("text/plain", "메모.txt")
        assert not is_audio_upload("image/png", "screenshot.png")
        assert not is_audio_upload(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "보고서.docx",
        )


# ── 7단계 이월: 비운 사유를 구분한다 ────────────────────────────────────────


class TestDropReasons:
    """`summarize.py` 의 로그가 사유와 무관하게 한 문구만 찍었다.

    6단계 실측에서 마스터에 **있는** `지영` 에 `"참석자 마스터에 없어 비워진 담당자 …
    (참석자 카테고리에 suggested 로 남긴다)"` 가 찍혔고, 실제로는 근거가 없어 비운
    것이라 `tagging.apply_tags` 가 제안으로도 올리지 않는다. 로그가 사실도, 조치도
    틀리게 말하고 있었다 — 운영 중 오진단을 부른다.
    """

    def test_reasons_are_separated(self):
        from worker.summarize import (
            DROP_NOT_GROUNDED,
            DROP_NOT_IN_MASTER,
            _dedupe_action_items,
        )
        from app.models import alias_key

        reasons = {}
        items = [
            {"content": "a", "owner": "지영"},   # 마스터에 있지만 녹취록에 없다
            {"content": "b", "owner": "철수"},   # 마스터에 아예 없다
            {"content": "c", "owner": "데니스"},  # 정상
        ]
        out, dropped = _dedupe_action_items(
            items,
            ["지영", "데니스"],
            None,
            alias_key("데니스가 배포를 맡기로 했습니다"),
            reasons_out=reasons,
        )

        assert sorted(dropped) == ["지영", "철수"]
        assert reasons["지영"] == DROP_NOT_GROUNDED
        assert reasons["철수"] == DROP_NOT_IN_MASTER
        assert {i["content"]: i["owner"] for i in out}["c"] == "데니스"

    def test_reasons_out_is_optional(self):
        """기존 호출부는 그대로 — 반환 타입을 바꾸지 않았다."""
        from worker.summarize import _dedupe_action_items

        out, dropped = _dedupe_action_items(
            [{"content": "a", "owner": "철수"}], ["지영"]
        )
        assert dropped == ["철수"]
        assert out[0]["owner"] == ""
