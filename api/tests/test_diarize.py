"""화자분리 회귀 — 8단계 (PRD D8 · 6.2 · 6.3 · 17장).

**모델을 로드하지 않는다.** ECAPA 가중치도 GPU 도 쓰지 않고, 군집화·라벨 배정·상태
전이·실패 통과 같은 **판정**만 검증한다. 임베딩이 필요한 곳에는 가짜 인코더를 넣는다 —
`worker/diarize.py` 를 순수 함수로 쪼개 둔 이유가 이것이다.

이 파일의 무게중심은 마지막 클래스다:
**`TestSpeakerLabelsNeverReachSummary`** — 화자 라벨이 요약 프롬프트에 도달하지
않는다는 것을 고정한다(PRD D8·17장이 두 번 못박은 항목).
"""

from __future__ import annotations

import numpy as np
import pytest

from app.models import (
    STATUS_DIARIZING,
    STATUS_TRANSCRIBED,
    Meeting,
    Transcript,
)
from worker import diarize as D
from worker import tasks
from worker.summarize import build_prompt, chunk


# ── 백엔드 해석 (PRD 13.2 `DIARIZATION`) ─────────────────────────────────────


class TestResolveBackend:
    def test_default_is_speechbrain(self):
        assert D.resolve_backend("speechbrain") == ("speechbrain", None)

    def test_none_turns_it_off(self):
        """완료 기준 5 — `DIARIZATION=none` 으로 끌 수 있다."""
        assert D.resolve_backend("none") == ("none", None)

    def test_case_and_space_are_forgiven(self):
        assert D.resolve_backend("  NONE  ")[0] == "none"
        assert D.resolve_backend("SpeechBrain")[0] == "speechbrain"

    def test_empty_means_default(self):
        assert D.resolve_backend("")[0] == "speechbrain"
        assert D.resolve_backend("   ")[0] == "speechbrain"

    def test_pyannote_is_not_implemented_and_falls_back_loudly(self):
        """10단계(pyannote 승격)를 잘라냈다 — 조용히 끄지도, 죽지도 않는다."""
        backend, warning = D.resolve_backend("pyannote")
        assert backend == "speechbrain"
        assert warning == D.PYANNOTE_NOT_IMPLEMENTED
        assert "구현되지 않" in warning

    def test_unknown_value_warns_but_keeps_working(self):
        backend, warning = D.resolve_backend("pyannnote")  # 오타
        assert backend == "speechbrain"
        assert warning and "pyannnote" in warning

    def test_never_returns_pyannote(self):
        """실행 경로는 둘뿐이다 — 아래 코드가 죽은 분기를 들고 있지 않게 한다."""
        for value in ("speechbrain", "pyannote", "none", "", "xyz"):
            assert D.resolve_backend(value)[0] in ("speechbrain", "none")


# ── ETA (PRD 6.3 — 계수 0.25, 상수만) ────────────────────────────────────────


class TestEta:
    def test_factor_is_the_prd_constant(self):
        assert D.DIARIZE_ETA_FACTOR == 0.25

    def test_hour_of_audio(self):
        assert D.estimate_eta_sec(3600) == 900

    def test_unknown_duration_gives_nothing(self):
        assert D.estimate_eta_sec(None) is None
        assert D.estimate_eta_sec(0) is None
        assert D.estimate_eta_sec(-5) is None


# ── 라벨 문구·번호 ───────────────────────────────────────────────────────────


class TestLabels:
    def test_label_is_one_based_korean(self):
        """완료 기준 1 — 전사본에 `화자 1/2/…`."""
        assert D.speaker_label(0) == "화자 1"
        assert D.speaker_label(4) == "화자 5"

    def test_renumbered_by_first_appearance(self):
        assert D.renumber_by_first_appearance([7, 7, 3, 7, 9, 3]) == [0, 0, 1, 0, 2, 1]

    def test_renumber_is_stable_for_already_ordered(self):
        assert D.renumber_by_first_appearance([0, 1, 2]) == [0, 1, 2]


# ── 군집화 ───────────────────────────────────────────────────────────────────


def _blob(seed: int, n: int, dim: int = 16, spread: float = 0.02):
    """한 화자의 임베딩 뭉치.

    중심을 **직교 기저**로 잡는다(코사인 거리 정확히 1.0). 난수 중심을 쓰면 16차원에서
    두 중심이 우연히 임계값 안으로 들어오는 seed 가 있어 테스트가 간헐적으로 흔들린다.
    """
    rng = np.random.default_rng(seed)
    center = np.zeros(dim)
    center[seed % dim] = 1.0
    return center + rng.normal(scale=spread, size=(n, dim))


class TestClustering:
    def test_two_distinct_speakers(self):
        matrix = np.vstack([_blob(1, 10), _blob(2, 10)])
        ids = D.cluster_embeddings(matrix)
        assert len(set(ids)) == 2
        assert set(ids[:10]) == {0}
        assert set(ids[10:]) == {1}

    def test_one_speaker_stays_one(self):
        ids = D.cluster_embeddings(_blob(3, 12))
        assert set(ids) == {0}

    def test_single_segment(self):
        assert D.cluster_embeddings(np.ones((1, 8))) == [0]

    def test_empty(self):
        assert D.cluster_embeddings(np.zeros((0, 8))) == []

    def test_zero_vectors_do_not_produce_nan(self):
        """0 벡터가 섞이면 코사인 거리가 nan 이 되어 sklearn 이 던진다."""
        matrix = np.vstack([_blob(4, 6), np.zeros((2, 16))])
        ids = D.cluster_embeddings(matrix)
        assert len(ids) == 8
        assert all(isinstance(i, int) for i in ids)

    def test_outliers_are_absorbed_not_counted_as_speakers(self):
        """실측 재현: 큰 군집 + 외톨이들 → 외톨이가 `화자 N` 으로 세어지지 않는다.

        meeting 13(팟캐스트 5분)에서 `[33, 19, 14, 1, 1, 1, 1, 1, 1]` 이 나왔다.
        흡수가 없으면 화면에 아홉 명이 뜬다.
        """
        rng = np.random.default_rng(99)
        matrix = np.vstack([_blob(5, 20), _blob(6, 20), rng.normal(size=(3, 16))])
        ids = D.cluster_embeddings(matrix)
        assert len(set(ids)) <= 2, f"외톨이가 화자로 세어졌다: {sorted(set(ids))}"

    def test_speaker_count_never_exceeds_the_cap(self):
        """단일 마이크에서 9명 이상은 사람이 아니라 잡음이다 (PRD 17장)."""
        matrix = np.vstack([_blob(i, 6, dim=32) for i in range(1, 16)])
        ids = D.cluster_embeddings(matrix, threshold=0.01)
        assert len(set(ids)) <= D.MAX_SPEAKERS

    def test_absorb_leaves_all_singletons_alone(self):
        """큰 군집이 하나도 없으면 손대지 않는다 — 없는 구조를 만들지 않는다."""
        matrix = np.eye(4)
        merged = D.absorb_small_clusters(matrix, [0, 1, 2, 3], min_size=2, max_speakers=8)
        assert merged == [0, 1, 2, 3]


# ── 라벨 펼치기 ──────────────────────────────────────────────────────────────


class TestSpreadLabels:
    def test_direct_positions(self):
        assert D.spread_labels(3, [0, 1, 2], [0, 1, 0]) == ["화자 1", "화자 2", "화자 1"]

    def test_short_segment_inherits_the_nearer_neighbour(self):
        # 위치 0·4 에만 임베딩. 1 은 앞(0)이 가깝고 3 은 뒤(4)가 가깝다. 2 는 동률 → 앞.
        labels = D.spread_labels(5, [0, 4], [0, 1])
        assert labels == ["화자 1", "화자 1", "화자 1", "화자 2", "화자 2"]

    def test_leading_gap_inherits_forward(self):
        assert D.spread_labels(3, [2], [0]) == ["화자 1", "화자 1", "화자 1"]

    def test_no_embeddings_means_no_labels(self):
        """근거가 없으면 `화자 1` 로 채우지 않는다."""
        assert D.spread_labels(3, [], []) == [None, None, None]

    def test_zero_segments(self):
        assert D.spread_labels(0, [], []) == []


class TestApplySpeakerLabels:
    def test_adds_speaker_key(self):
        segs = [{"start": 0.0, "end": 1.0, "text": "가"}]
        out = D.apply_speaker_labels(segs, ["화자 2"])
        assert out[0]["speaker"] == "화자 2"
        assert out[0]["text"] == "가"

    def test_does_not_mutate_the_input(self):
        """제자리 수정은 JSONB 변경 감지가 놓치고, 실패 시 되돌릴 수도 없다."""
        segs = [{"start": 0.0, "end": 1.0, "text": "가"}]
        D.apply_speaker_labels(segs, ["화자 1"])
        assert "speaker" not in segs[0]

    def test_missing_label_leaves_the_key_out(self):
        """PRD 11장 "speaker 는 없을 수 있음" — null 을 넣으면 화면이 빈 화자를 그린다."""
        out = D.apply_speaker_labels([{"text": "가"}, {"text": "나"}], ["화자 1", None])
        assert "speaker" in out[0] and "speaker" not in out[1]

    def test_shorter_label_list_is_tolerated(self):
        out = D.apply_speaker_labels([{"text": "가"}, {"text": "나"}], ["화자 1"])
        assert out[1].get("speaker") is None


class TestEmbedWindow:
    def test_too_short_is_skipped(self):
        assert D.embed_window(0.0, 0.3) is None

    def test_normal_segment_is_used_whole(self):
        assert D.embed_window(1.0, 3.0) == (1.0, 3.0)

    def test_long_segment_uses_the_centre(self):
        start, end = D.embed_window(0.0, 60.0)
        assert (start, end) == (30.0 - D.MAX_EMBED_SEC / 2, 30.0 + D.MAX_EMBED_SEC / 2)

    def test_missing_times(self):
        assert D.embed_window(None, 5.0) is None


# ── diarize() — 실패해도 통과한다 (PRD 6.2) ──────────────────────────────────


class _FakeEncoder:
    """세그먼트 시작 시각의 홀짝으로 화자를 나누는 가짜 인코더."""

    def __init__(self, boom: Exception | None = None):
        self.boom = boom
        self.calls = 0

    def encode_batch(self, wav):
        self.calls += 1
        if self.boom:
            raise self.boom
        import torch

        value = 1.0 if self.calls % 2 else -1.0
        return torch.tensor([[[value, 0.0, 0.1]]])


SEGMENTS = [
    {"start": 0.0, "end": 3.0, "text": "가"},
    {"start": 3.0, "end": 6.0, "text": "나"},
]


class TestDiarizeEntryPoint:
    def test_none_backend_returns_empty_labels_without_touching_audio(self, tmp_path):
        result = D.diarize(tmp_path / "없는파일.wav", SEGMENTS, backend="none")
        assert result.backend == "none"
        assert result.labels == [None, None]
        assert result.applied is False

    def test_missing_wav_does_not_raise(self, tmp_path):
        """완료 기준 4 — 실패 시 경고만 남기고 통과한다."""
        result = D.diarize(
            tmp_path / "없는파일.wav", SEGMENTS, backend="speechbrain", encoder=_FakeEncoder()
        )
        assert result.backend == "failed"
        assert result.labels == [None, None]
        assert result.warning and "화자분리에 실패" in result.warning

    def test_encoder_exception_does_not_raise(self, tmp_path):
        wav = _write_wav(tmp_path)
        result = D.diarize(
            wav, SEGMENTS, backend="speechbrain", encoder=_FakeEncoder(RuntimeError("모델 없음"))
        )
        assert result.backend == "failed"
        assert all(label is None for label in result.labels)
        assert result.warning and "모델 없음" in result.warning

    def test_empty_segments(self, tmp_path):
        result = D.diarize(tmp_path / "x.wav", [], backend="speechbrain")
        assert result.labels == []
        assert result.backend == "failed"

    def test_happy_path_labels_every_segment(self, tmp_path):
        wav = _write_wav(tmp_path)
        result = D.diarize(wav, SEGMENTS, backend="speechbrain", encoder=_FakeEncoder())
        assert result.backend == "speechbrain"
        assert result.applied is True
        assert result.speakers == 2
        assert result.labels == ["화자 1", "화자 2"]
        assert result.embedded == 2

    def test_pyannote_request_still_produces_labels(self, tmp_path):
        wav = _write_wav(tmp_path)
        result = D.diarize(wav, SEGMENTS, backend="pyannote", encoder=_FakeEncoder())
        assert result.backend == "speechbrain"
        assert result.warning == D.PYANNOTE_NOT_IMPLEMENTED
        assert result.applied is True


def _write_wav(tmp_path, seconds: float = 8.0):
    """16kHz mono 잡음 wav. 내용은 상관없다 — 가짜 인코더가 값을 만든다."""
    import soundfile as sf

    rng = np.random.default_rng(0)
    data = rng.normal(scale=0.1, size=int(seconds * 16000)).astype("float32")
    path = tmp_path / "probe.wav"
    sf.write(str(path), data, 16000, subtype="PCM_16")
    return path


# ── 상태 전이 (PRD 6.2) ──────────────────────────────────────────────────────


def _meeting(session, status: str = "TRANSCRIBING", **kwargs):
    row = Meeting(title="화자분리 테스트", status=status, **kwargs)
    session.add(row)
    session.flush()
    return row


class _Result:
    """`TranscriptResult` 최소 대역."""

    def __init__(self, segments, full_text):
        self.segments = segments
        self.full_text = full_text


class TestTranscriptCommitOrder:
    def test_diarizing_commit_keeps_the_transcript(self, session):
        """화자분리 **전에** 전사본을 커밋한다 — 도중에 죽어도 45~80분이 남는다."""
        meeting = _meeting(session)
        tasks._store_transcript(
            session,
            meeting,
            _Result([{"start": 0, "end": 1, "text": "가"}], "가"),
            120,
            status=STATUS_DIARIZING,
            eta_sec=90,
        )
        assert meeting.status == STATUS_DIARIZING
        assert meeting.eta_sec == 90, "DIARIZING 은 진행률 대신 예상 소요시간만 (PRD 6.3)"
        row = session.query(Transcript).filter_by(meeting_id=meeting.id).one()
        assert row.full_text == "가"

    def test_default_is_still_transcribed(self, session):
        meeting = _meeting(session)
        tasks._store_transcript(session, meeting, _Result([], ""), 10)
        assert meeting.status == STATUS_TRANSCRIBED
        assert meeting.eta_sec is None

    def test_diarizing_is_a_resume_point(self):
        """재배달이 `DIARIZING` 에 도착해도 45~80분 전사를 되풀이하지 않는다."""
        assert STATUS_DIARIZING in tasks._TRANSCRIBE_DONE_STATUSES


class TestDiarizeMeetingStep:
    def test_labels_are_written_to_segments(self, session, monkeypatch):
        meeting = _meeting(session)
        segments = [{"start": 0, "end": 3, "text": "가"}, {"start": 3, "end": 6, "text": "나"}]
        tasks._store_transcript(
            session, meeting, _Result(segments, "가\n나"), 10, status=STATUS_DIARIZING
        )
        monkeypatch.setattr(
            tasks,
            "diarize",
            lambda *a, **k: D.DiarizationResult(
                backend="speechbrain", labels=["화자 1", "화자 2"], speakers=2
            ),
        )

        backend = tasks._diarize_meeting(session, meeting, "/tmp/x.wav", segments)
        assert backend == "speechbrain"
        assert meeting.diarization_backend == "speechbrain"
        row = session.query(Transcript).filter_by(meeting_id=meeting.id).one()
        assert [s["speaker"] for s in row.segments] == ["화자 1", "화자 2"]

    def test_full_text_is_never_touched(self, session, monkeypatch):
        """🛑 라벨은 `segments` 에만 들어간다 — `full_text` 가 요약의 유일한 입력이다."""
        meeting = _meeting(session)
        segments = [{"start": 0, "end": 3, "text": "가"}]
        tasks._store_transcript(
            session, meeting, _Result(segments, "가"), 10, status=STATUS_DIARIZING
        )
        monkeypatch.setattr(
            tasks,
            "diarize",
            lambda *a, **k: D.DiarizationResult(backend="speechbrain", labels=["화자 1"]),
        )

        tasks._diarize_meeting(session, meeting, "/tmp/x.wav", segments)
        row = session.query(Transcript).filter_by(meeting_id=meeting.id).one()
        assert row.full_text == "가", "화자 라벨이 full_text 에 새어 나갔다"
        assert "화자" not in row.full_text

    def test_failure_only_warns(self, session, monkeypatch):
        """완료 기준 4 — 실패해도 예외가 밖으로 나가지 않는다(요약까지 진행)."""
        meeting = _meeting(session)
        tasks._store_transcript(
            session, meeting, _Result([{"text": "가"}], "가"), 10, status=STATUS_DIARIZING
        )
        monkeypatch.setattr(
            tasks,
            "diarize",
            lambda *a, **k: D.DiarizationResult(
                backend="failed", labels=[None], warning="테스트 실패"
            ),
        )

        backend = tasks._diarize_meeting(session, meeting, "/tmp/x.wav", [{"text": "가"}])
        assert backend == "failed"
        assert meeting.diarization_backend == "failed"
        row = session.query(Transcript).filter_by(meeting_id=meeting.id).one()
        assert "speaker" not in row.segments[0]

    def test_exception_inside_the_step_is_swallowed(self, session, monkeypatch):
        meeting = _meeting(session)
        tasks._store_transcript(
            session, meeting, _Result([{"text": "가"}], "가"), 10, status=STATUS_DIARIZING
        )

        def boom(*a, **k):
            raise RuntimeError("DB 도 아니고 모델도 아닌 무언가")

        monkeypatch.setattr(tasks, "diarize", boom)
        assert tasks._diarize_meeting(session, meeting, "/tmp/x.wav", []) == "failed"
        assert meeting.diarization_backend == "failed"


# ── 설정으로 끔 vs 실패 (8단계 judge BLOCKER) ────────────────────────────────


class TestOffIsNotFailure:
    """`none`(설정으로 끔)과 `failed`(실패)가 **같은 값이 되지 않는다**.

    라벨이 없다는 사실만으로는 화면이 아무 말도 할 수 없다. PRD 6.2 에 따라 실패는
    `meetings.error` 를 남기지 않고 통과하므로, 두 경우가 같은 값으로 기록되면 화면은
    실패한 회의를 두고 **"화자분리를 하지 않았다"고 단정한다** — 정보 없음이 아니라
    틀린 정보다. 신규 배포에서 ECAPA 90MB 다운로드가 막히면 모든 회의가 조용히
    "하지 않음"이 된다.
    """

    def test_two_values_are_distinct(self):
        assert D.BACKEND_NONE != D.BACKEND_FAILED

    def test_failed_is_not_a_configurable_value(self):
        """`DIARIZATION=failed` 같은 설정은 없다 — 결과로만 나오는 값이다."""
        assert D.BACKEND_FAILED not in D.BACKENDS
        assert D.resolve_backend("failed")[0] == "speechbrain"  # 오타 취급 → 경고 후 진행

    def test_config_off_and_failure_do_not_collide(self, tmp_path):
        """같은 입력·같은 결과(라벨 없음)인데 backend 값이 갈린다."""
        off = D.diarize(tmp_path / "없는파일.wav", SEGMENTS, backend="none")
        broken = D.diarize(
            tmp_path / "없는파일.wav", SEGMENTS, backend="speechbrain", encoder=_FakeEncoder()
        )
        assert off.labels == broken.labels == [None, None]  # 화면에 보이는 결과는 같고
        assert off.backend == "none"  # 기록은 갈린다
        assert broken.backend == "failed"
        assert off.backend != broken.backend
        assert off.warning is None and broken.warning  # 끈 것에는 사유가 없다

    def test_pipeline_records_none_only_when_switched_off(self, session, monkeypatch):
        """`_diarize_meeting` 은 `none` 을 만들지 않는다 — 그 값은 끈 경로 전용이다."""
        meeting = _meeting(session)
        tasks._store_transcript(
            session, meeting, _Result([{"text": "가"}], "가"), 10, status=STATUS_DIARIZING
        )
        for warning in ("모델 다운로드 실패", "wav 손상"):
            monkeypatch.setattr(
                tasks,
                "diarize",
                lambda *a, _w=warning, **k: D.DiarizationResult(
                    backend=D.BACKEND_FAILED, labels=[None], warning=_w
                ),
            )
            backend = tasks._diarize_meeting(session, meeting, "/tmp/x.wav", [{"text": "가"}])
            assert backend == "failed" != D.BACKEND_NONE
            assert meeting.diarization_backend == "failed"


# ── 🛑 화자 라벨은 요약 프롬프트에 들어가지 않는다 (PRD D8·17장) ─────────────


class TestSpeakerLabelsNeverReachSummary:
    """부정확한 라벨이 만드는 "A가 결정했다"류 사실 오류를 구조적으로 막는다.

    요약이 읽는 것은 `transcripts.full_text` 뿐이고, 화자분리는 `segments[].speaker`
    에만 쓴다. 두 사실을 여기서 함께 고정한다.
    """

    def test_labelled_segments_do_not_change_the_prompt(self):
        """라벨을 붙여도 요약이 보는 녹취록 본문은 한 글자도 달라지지 않는다.

        프롬프트 **지침부**에는 "화자 1" 이 나온다 — 규칙 5가 그 표현을 금지하려고
        예시로 드는 것이다. 그래서 지침이 아니라 **녹취록 블록**만 떼어 검사한다.
        """
        text = "가나다라마바사아자차카타파하" * 20
        labelled = D.apply_speaker_labels(
            [{"start": 0, "end": 3, "text": text}], ["화자 1"]
        )
        assert labelled[0]["speaker"] == "화자 1"

        # 요약 입력은 full_text 다. 라벨이 붙은 뒤에도 같은 문자열이다.
        chunks = chunk(text)
        assert chunks[0] == text
        prompt = build_prompt(chunks[0], index=1, total=1)
        body = prompt.split("녹취록\n---\n", 1)[1]
        assert "화자" not in body, "녹취록 본문에 화자 라벨이 들어갔다"

    def test_summarize_meeting_receives_full_text_only(self, session, monkeypatch):
        """`_summarize_meeting` 에 넘어가는 인자에 세그먼트가 없다는 것을 고정한다."""
        seen = {}

        def fake_refine(chunks, **kwargs):
            seen["chunks"] = list(chunks)
            raise AssertionError("여기까지 오면 안 된다")

        monkeypatch.setattr(tasks, "refine", fake_refine)
        meeting = _meeting(session, status="TRANSCRIBED")
        with pytest.raises(AssertionError):
            tasks._summarize_meeting(session, meeting, "발화 내용만 있다", _master())
        assert all("화자" not in c for c in seen["chunks"])

    def test_prompt_rule_still_forbids_speaker_expressions(self):
        """프롬프트 규칙 5(화자 라벨 금지)가 살아 있는지 — 문구가 사라지면 여기서 깨진다."""
        prompt = build_prompt("아무 말", index=1, total=1)
        assert "화자" in prompt and "쓰지 않는다" in prompt

    def test_diarize_module_does_not_import_summarize(self):
        """의존 방향으로도 고정한다 — diarize 가 요약 쪽을 부를 수 있으면 안 된다.

        주석에는 `worker/summarize.py` 가 나온다(왜 넣지 않는지를 설명하는 자리다).
        검사 대상은 **실행되는 import 문**이다.
        """
        import ast

        with open(D.__file__, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        assert not any("summarize" in name for name in imported), imported
        assert not any("tagging" in name for name in imported), imported


def _master():
    from worker.tagging import TagMaster

    return TagMaster()
