"""화자분리 — speechbrain ECAPA 임베딩 + 병합 군집화. **CPU 고정** (PRD D8 · 7·17장).

다른 워커 모듈과 같은 규칙을 따른다: **DB·celery 를 모른다.** 순수 함수(`resolve_backend`,
`cluster_embeddings`, `spread_labels`, `apply_speaker_labels`, `estimate_eta_sec`)와
모델을 실제로 부르는 `diarize()` 하나로 나눠 두어, 컨테이너 없이도 판정 로직만 따로
검증할 수 있다(`api/tests/test_diarize.py`).

────────────────────────────────────────────────────────────────────────────────
🛑 화자 라벨은 **전사본 표시 전용**이다. 요약 프롬프트에 넣지 않는다 (PRD D8·17장).
────────────────────────────────────────────────────────────────────────────────
    이 모듈은 `segments[].speaker` 만 채우고 `transcripts.full_text` 는 **한 글자도
    건드리지 않는다.** 요약(`worker/summarize.py`)이 읽는 것은 `full_text` 뿐이므로,
    이 불변식이 지켜지는 한 라벨은 프롬프트에 도달할 수 없다.

    이유는 품질이 아니라 **사실성**이다. 단일 마이크 원탁 4~8명에서는 pyannote 조차
    정확도가 낮고(PRD 17장), 부정확한 라벨이 만드는 "A가 결정했다"류 사실 오류는
    요약이 조금 성긴 것보다 나쁘다. 요약 프롬프트 규칙 5가 화자 표현 자체를 금지하는
    것과 같은 판단이다.

경계와 한계 (PRD 9장·17장 — 설계 전제이며 재검토 대상이 아니다)
────────────────────────────────────────────────────────────────────────────────
- **화자 전환 경계로 Whisper 세그먼트를 그대로 쓴다.** 한 세그먼트에 두 사람이 섞이면
  한 명으로 뭉개진다. 이것이 이 방식의 품질 상한이며, 보조 정보로만 취급한다.
- 화자 실명 매핑은 하지 않는다(`화자 1`, `화자 2` …). Phase 2.
- 발화자 수를 모르므로 군집 수를 고정하지 않는다 — 코사인 거리 임계값으로 자른다.

실패는 파이프라인을 죽이지 않는다 (PRD 6.2)
────────────────────────────────────────────────────────────────────────────────
`diarize()` 는 **예외를 밖으로 내보내지 않는다.** 모델 다운로드 실패·손상 wav·메모리
부족 어느 것이든 `backend="failed"` + `warning` 을 담은 결과로 돌아오고, 호출자는 라벨
없이 다음 단계로 넘어간다. 화자 라벨은 보조 정보이므로 그것 때문에 45~80분짜리 전사와
요약을 잃는 것은 손익이 맞지 않는다.

**`failed` 와 `none` 은 다른 값이다.** `none` 은 `DIARIZATION=none` 으로 **끈 것**이고
`failed` 는 **하려다 실패한 것**이다. 둘을 같은 값으로 기록하면 화면이 실패한 회의를
두고 "화자분리를 하지 않았다"고 단정한다 — 아래 `BACKEND_FAILED` 주석 참조.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from app.config import CPU_THREADS, DEVICE, DIARIZATION, SPEECHBRAIN_CACHE_DIR
from worker.audio import WAV_SAMPLE_RATE

log = logging.getLogger("meetingnote.worker.diarize")


# ── 백엔드 (PRD 13.2 `DIARIZATION`) ──────────────────────────────────────────

BACKEND_SPEECHBRAIN = "speechbrain"
BACKEND_PYANNOTE = "pyannote"
BACKEND_NONE = "none"
BACKENDS = (BACKEND_SPEECHBRAIN, BACKEND_PYANNOTE, BACKEND_NONE)

# **`failed` 는 `DIARIZATION` 의 허용값이 아니다** — 위 `BACKENDS` 에 넣지 않는다.
# 설정으로 받는 값이 아니라 **결과**로만 나오는 값이다.
#
#   왜 `none` 과 갈랐나 (8단계 korean-quality-judge BLOCKER)
#   ──────────────────────────────────────────────────────────────────────────
#   원래는 실패도 `none` 으로 기록했다. 그러면 `meetings.diarization_backend` 만 보는
#   화면이 **"화자분리를 하지 않았다"고 단정**하는데, 실제로는 "하려 했으나 실패했다"
#   였다. `error` 는 PRD 6.2 에 따라 비워 두므로(파이프라인은 통과한다) 실패의 흔적이
#   어디에도 남지 않았고, 사용자는 신규 배포에서 ECAPA 90MB 다운로드가 막혀도 기능이
#   꺼져 있다고 믿게 된다. "정보 없음"이 아니라 **틀린 정보**였다.
#
#   컬럼은 그대로 두고 값만 갈랐다 — 자리는 여전히 "무엇이 적용되었는가"이고,
#   `failed` 는 "적용되지 않은 사유"의 하나다.
BACKEND_FAILED = "failed"

# **pyannote 승격 경로는 구현하지 않았다.** PRD 15장의 10단계였고, 2026-08-07 사용자
# 결정으로 9·10단계를 잘라냈다(Phase 2). 환경변수는 세 값을 그대로 받되 `pyannote` 는
# 경고 후 speechbrain 으로 내려온다 — 조용히 화자분리를 꺼 버리면 사용자는 왜 라벨이
# 없는지 알 수 없고, 예외로 죽이면 설정 하나가 전사·요약까지 막는다.
PYANNOTE_NOT_IMPLEMENTED = (
    "DIARIZATION=pyannote 는 아직 구현되지 않았습니다(Phase 2). "
    "speechbrain ECAPA 경로로 대신 진행합니다."
)

# ECAPA 가중치 (PRD 7장 — Apache 2.0, HF 게이트 없음, 토큰 불필요).
ECAPA_SOURCE = "speechbrain/spkrec-ecapa-voxceleb"


# ── 튜닝 상수 ────────────────────────────────────────────────────────────────
#
#   전부 모듈 상수다. 환경변수로 열지 않은 이유: PRD 13.4 가 정한 `.env` 표면을
#   늘리지 않으면서, 값을 바꿀 때 반드시 이 주석과 근거를 함께 읽게 하기 위해서다.

# 임베딩을 낼 수 있는 최소 발화 길이(초). 이보다 짧은 세그먼트("네", "음…")는 화자
# 정보가 거의 없어 군집을 흐린다. 라벨은 시간상 가장 가까운 이웃에서 물려받는다.
MIN_EMBED_SEC = 0.6

# 한 세그먼트에서 임베딩에 쓸 최대 길이(초). 길수록 좋아지지 않고 CPU 만 쓴다.
# 긴 세그먼트는 **가운데**를 자른다 — 앞뒤는 화자 전환 잔재가 섞이기 쉽다.
MAX_EMBED_SEC = 12.0

# 군집 수 상한 (PRD 17장 "원탁 단일 마이크 4~8명").
MAX_SPEAKERS = 8

# "진짜 화자"로 인정할 최소 군집 크기. 이보다 작은 군집은 화자가 아니라 **잡음으로 튄
# 세그먼트**로 보고 가장 가까운 큰 군집에 흡수시킨다.
#
#   실측 근거: meeting 13(팟캐스트 5분 73세그먼트)에서 임계값 군집이 `[33, 19, 14,
#   1, 1, 1, 1, 1, 1]` 로 나왔다 — 세 명 + 외톨이 6개. 외톨이를 그대로 두면 화면에
#   `화자 4`~`화자 9` 가 한 줄씩 나타나 사람이 아홉 명 있었던 것처럼 읽힌다.
MIN_CLUSTER_SIZE = 2

# 세그먼트가 많은 회의에서는 절대값 2가 너무 느슨하다. **전체의 이 비율 미만**인 군집도
# 흡수한다.
#
#   실측 근거: 같은 5분 오디오의 전사본 두 개(meeting 13 = 72세그먼트, meeting 53 =
#   110세그먼트)가 같은 임계값에서 3명과 8명으로 갈렸다. 53 의 군집은
#   `[42, 26, 23, 8, 4, 3, 2, 2]` 로 **꼬리 넷이 전체의 4% 미만**이었다. 비율 하한을
#   두면 세그먼트 분할 방식이 달라도 결론이 크게 흔들리지 않는다.
MIN_CLUSTER_FRACTION = 0.05

# 병합 군집화(average linkage)의 코사인 거리 임계값. 이 값보다 가까운 군집은 같은
# 화자로 본다.
#
#   **이 서버의 실측으로 정했다.** `tests/fixtures/sample-ko.webm`(한국어 다화자
#   팟캐스트 5분)의 전사본 두 벌(meeting 13 = 72세그먼트, 53 = 110세그먼트)에서 쌍별
#   코사인 거리 분포(p5=0.345 / 중앙 0.711 / p95=0.968)를 재고 임계값을 훑었다.
#   **0.40~0.66 구간에서 두 전사본 모두 화자 3명으로 안정**했고(53 은 0.40 아래에서
#   2명으로, 13 은 0.67 위에서 2명으로 무너진다), 그 고원의 가운데를 잡았다.
#   전수 수치와 실제 라벨 배열은 8단계 제출문에 있다.
#   값을 올리면 여러 사람이 한 명으로 뭉치고, 내리면 한 사람이 여러 명으로 쪼개진다.
DISTANCE_THRESHOLD = 0.55

# ETA 계수 (PRD 6.3 "화자분리 0.25"). **상수만 쓴다** — 실측 누적 학습은 9단계였고
# 잘라냈다. DIARIZING 은 진행률을 낼 수 없으므로(PRD 6.3) 화면에 남는 것은 이 값뿐이다.
DIARIZE_ETA_FACTOR = 0.25


# 모듈 전역 warm 캐시. 지연 로드라 import 만으로는 가중치를 읽지 않는다.
_encoder = None


@dataclass
class DiarizationResult:
    """화자분리 산출물.

    `labels` 는 **입력 세그먼트와 같은 길이**이며, 라벨을 붙이지 못한 자리는 None 이다.
    None 을 빈 문자열로 채우지 않는다 — 소비자가 "화자 미상"과 "화자분리 안 함"을
    구분할 수 있어야 한다(PRD 11장 "speaker 는 없을 수 있음").
    """

    # 실제로 사용한 백엔드. `meetings.diarization_backend` 에 그대로 들어간다.
    # 컬럼이 "무엇을 시도했는가"가 아니라 "무엇이 적용되었는가"를 말하게 한다.
    #   speechbrain — 라벨을 붙였다
    #   none        — `DIARIZATION=none` 으로 껐다 (**시도하지 않았다**)
    #   failed      — 시도했으나 실패했다 (라벨 없이 통과 — PRD 6.2)
    # 뒤의 둘을 합치면 화면이 실패를 "하지 않음"으로 단정한다(BACKEND_FAILED 주석).
    backend: str = BACKEND_NONE
    labels: list[str | None] = field(default_factory=list)
    speakers: int = 0
    elapsed_sec: float = 0.0
    # 실패·폴백 사유. 있으면 호출자가 로그로 남긴다(파이프라인은 계속 간다).
    warning: str | None = None
    # 실제로 임베딩을 낸 세그먼트 수(나머지는 이웃에서 물려받았다). 품질 판단용.
    embedded: int = 0

    @property
    def applied(self) -> bool:
        """라벨이 하나라도 붙었는가."""
        return any(label for label in self.labels)


def resolve_backend(raw: str | None = None) -> tuple[str, str | None]:
    """`DIARIZATION` 값을 실행 가능한 백엔드로 정규화한다 (순수).

    Returns:
        `(백엔드, 경고문 또는 None)`. 백엔드는 `speechbrain` 또는 `none` 둘 중 하나다
        — 실행 경로가 그 둘뿐이므로 여기서 `pyannote` 를 남겨 두면 아래 코드가
        "일어날 수 없는 분기"를 들고 있게 된다.
    """
    value = (raw if raw is not None else DIARIZATION or "").strip().lower()

    if value == BACKEND_NONE:
        return BACKEND_NONE, None
    if value == BACKEND_SPEECHBRAIN:
        return BACKEND_SPEECHBRAIN, None
    if value == BACKEND_PYANNOTE:
        return BACKEND_SPEECHBRAIN, PYANNOTE_NOT_IMPLEMENTED
    if not value:
        # 빈 값은 "지정하지 않음"이다. PRD 13.2 의 기본값과 같게 동작시킨다.
        return BACKEND_SPEECHBRAIN, None
    return (
        BACKEND_SPEECHBRAIN,
        f"DIARIZATION={raw!r} 을 해석할 수 없습니다. "
        f"허용값은 {' | '.join(BACKENDS)} 입니다. speechbrain 으로 진행합니다.",
    )


def estimate_eta_sec(duration_sec: float | None) -> int | None:
    """화자분리 예상 소요시간 (PRD 6.3 — DIARIZING 은 진행률을 낼 수 없다)."""
    if not duration_sec or duration_sec <= 0:
        return None
    return int(round(duration_sec * DIARIZE_ETA_FACTOR))


def speaker_label(index: int) -> str:
    """0-based 군집 번호 → 화면 문구 (PRD 15장 "전사본에 `화자 1/2/…` 라벨")."""
    return f"화자 {index + 1}"


# ── 군집화 (순수 — numpy 배열만 받는다) ──────────────────────────────────────


def renumber_by_first_appearance(cluster_ids: Sequence[int]) -> list[int]:
    """군집 번호를 **처음 말한 순서**로 다시 매긴다 (순수).

    scikit-learn 의 군집 번호는 임의다. 그대로 쓰면 회의 후반에 한 번 끼어든 사람이
    `화자 1` 이 되어 전사본을 읽는 사람이 혼란스럽다.
    """
    mapping: dict[int, int] = {}
    out: list[int] = []
    for raw in cluster_ids:
        if raw not in mapping:
            mapping[raw] = len(mapping)
        out.append(mapping[raw])
    return out


def absorb_small_clusters(
    unit_matrix,
    labels: Sequence[int],
    *,
    min_size: int = MIN_CLUSTER_SIZE,
    max_speakers: int = MAX_SPEAKERS,
) -> list[int]:
    """작은 군집을 **가장 가까운 큰 군집**에 흡수시킨다 (순수).

    임계값 군집화는 튀는 세그먼트 하나하나를 독립 군집으로 만든다. 그것을 그대로
    화자로 세면 5분 팟캐스트에서 아홉 명이 나온다(위 `MIN_CLUSTER_SIZE` 주석의 실측).
    군집 수를 강제로 다시 자르는 대신(그러면 잘 나뉜 큰 군집까지 갈라진다) 큰 군집의
    중심에 붙이는 쪽을 택했다 — 지배적 구조를 보존한다.

    큰 군집이 하나도 없으면(전부 외톨이) 손대지 않는다. 그 경우는 화자를 구분하지
    못한 것이며, 없는 구조를 만들어 내는 것보다 그대로 두는 편이 정직하다.

    Args:
        unit_matrix: L2 정규화된 `(n, d)` 배열.
    """
    import numpy as np

    ids = np.asarray(list(labels), dtype="int64")
    uniq, counts = np.unique(ids, return_counts=True)
    order = np.argsort(-counts)  # 큰 것부터
    floor = max(int(min_size), int(-(-len(ids) * MIN_CLUSTER_FRACTION // 1)))
    major = [int(uniq[i]) for i in order if counts[i] >= floor][:max_speakers]
    if not major or len(set(ids.tolist())) == len(major):
        return [int(v) for v in ids]

    centroids = np.vstack([unit_matrix[ids == cid].mean(axis=0) for cid in major])
    norms = np.linalg.norm(centroids, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    centroids = centroids / norms

    similarity = unit_matrix @ centroids.T  # (n, major)
    nearest = similarity.argmax(axis=1)
    return [major[int(j)] for j in nearest]


def cluster_embeddings(
    embeddings,
    *,
    threshold: float = DISTANCE_THRESHOLD,
    max_speakers: int = MAX_SPEAKERS,
    min_cluster_size: int = MIN_CLUSTER_SIZE,
) -> list[int]:
    """L2 정규화 → 코사인 거리 average-linkage 병합 군집화 → 흡수 → 등장순 번호 (순수).

    발화자 수를 모르므로 `n_clusters` 를 고정하지 않고 거리 임계값으로 자른다.
    그다음 작은 군집을 흡수해 화자 수를 사람이 읽을 수 있는 수준으로 정리한다.

    Args:
        embeddings: `(n, d)` 배열. n==0 이면 빈 리스트, n==1 이면 `[0]`.
    """
    import numpy as np

    matrix = np.asarray(embeddings, dtype="float64")
    if matrix.ndim != 2 or matrix.shape[0] == 0:
        return []
    if matrix.shape[0] == 1:
        return [0]

    # 코사인 거리는 크기에 무관하지만, **0 벡터가 섞이면 nan** 이 되어 sklearn 이 던진다
    # (0 으로 나누기). 정규화 전에 0 행을 고정된 단위벡터로 바꾼다 — 서로 같은 값이므로
    # 자기들끼리 한 군집이 되고, 작으면 아래 흡수 단계가 정리한다.
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    degenerate = (norms == 0).ravel()
    if degenerate.any():
        log.warning("0 벡터 임베딩 %d개 — 군집화에서 한 덩어리로 묶는다", int(degenerate.sum()))
        matrix = matrix.copy()
        matrix[degenerate, 0] = 1.0
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    matrix = matrix / norms

    from sklearn.cluster import AgglomerativeClustering

    labels = AgglomerativeClustering(
        n_clusters=None,
        distance_threshold=float(threshold),
        metric="cosine",
        linkage="average",
    ).fit_predict(matrix)

    raw_count = len(set(labels.tolist()))
    merged = absorb_small_clusters(
        matrix, labels.tolist(), min_size=min_cluster_size, max_speakers=max_speakers
    )
    if len(set(merged)) != raw_count:
        log.info(
            "군집 정리: 임계값 %.2f 로 %d개 → 흡수 후 %d명 (외톨이·소수 군집을 흡수)",
            threshold,
            raw_count,
            len(set(merged)),
        )
    return renumber_by_first_appearance(merged)


def spread_labels(
    total: int, embedded_positions: Sequence[int], cluster_ids: Sequence[int]
) -> list[str | None]:
    """임베딩을 낸 자리의 군집 번호를 **전체 세그먼트 라벨**로 펼친다 (순수).

    너무 짧아 임베딩을 내지 못한 세그먼트("네", "음…")는 **시간상 가장 가까운**
    세그먼트의 라벨을 물려받는다. 세그먼트는 시간순이므로 인덱스 거리가 곧 시간 거리다.
    비우는 대신 물려받는 이유: 짧은 맞장구는 직전 발화자와 같은 사람일 확률이 높고,
    화면에서 라벨이 듬성듬성 빠지면 읽는 흐름이 끊긴다.

    임베딩이 하나도 없으면 전부 None 이다 — 근거 없이 `화자 1` 로 채우지 않는다.
    """
    if total <= 0:
        return []
    labels: list[str | None] = [None] * total
    if not embedded_positions:
        return labels

    positions = list(embedded_positions)
    for pos, cid in zip(positions, cluster_ids):
        if 0 <= pos < total:
            labels[pos] = speaker_label(int(cid))

    # 앞에서 뒤로 한 번, 뒤에서 앞으로 한 번. 두 방향 중 **가까운 쪽**을 택한다.
    forward: list[tuple[str, int] | None] = [None] * total
    last: tuple[str, int] | None = None
    for i in range(total):
        if labels[i] is not None:
            last = (labels[i], i)
        forward[i] = last

    backward: list[tuple[str, int] | None] = [None] * total
    nxt: tuple[str, int] | None = None
    for i in range(total - 1, -1, -1):
        if labels[i] is not None:
            nxt = (labels[i], i)
        backward[i] = nxt

    for i in range(total):
        if labels[i] is not None:
            continue
        prev, follow = forward[i], backward[i]
        if prev is None:
            labels[i] = follow[0] if follow else None
        elif follow is None:
            labels[i] = prev[0]
        else:
            labels[i] = prev[0] if (i - prev[1]) <= (follow[1] - i) else follow[0]
    return labels


def apply_speaker_labels(
    segments: Sequence[dict], labels: Sequence[str | None]
) -> list[dict]:
    """`[{start, end, text}]` + 라벨 → `[{start, end, text, speaker}]` (순수).

    **새 리스트를 만든다.** 원본을 제자리에서 고치면 SQLAlchemy 의 JSONB 변경 감지가
    놓치고, 실패 시 원본으로 되돌릴 수도 없다.

    라벨이 None 인 자리에는 `speaker` 키 자체를 넣지 않는다 — PRD 11장이 "speaker 는
    없을 수 있음"이라고 쓴 그대로다. `null` 을 넣으면 화면이 "화자 없음"을 그린다.
    """
    out: list[dict] = []
    for i, seg in enumerate(segments):
        item = dict(seg)
        label = labels[i] if i < len(labels) else None
        if label:
            item["speaker"] = label
        else:
            item.pop("speaker", None)
        out.append(item)
    return out


# ── ECAPA 임베딩 ─────────────────────────────────────────────────────────────


def get_encoder():
    """ECAPA 인코더를 한 번만 로드해 재사용한다 (전사 모델과 같은 규칙 — PRD 9.5).

    최초 호출에서 `speechbrain/spkrec-ecapa-voxceleb`(약 90MB)를 받는다. PRD 16장이
    허용한 "모델 최초 캐시 다운로드"다. `savedir` 을 compose 의 `model-cache`
    (`/root/.cache/torch`) 아래로 두어 컨테이너를 다시 만들어도 재다운로드가 없다.
    """
    global _encoder
    if _encoder is not None:
        return _encoder

    if DEVICE.strip().lower() != "cpu":
        # 전사와 같은 안전장치. 3090 은 사내 RAG 전용이다(PRD 8장).
        raise RuntimeError(
            f"DEVICE={DEVICE!r} 는 허용되지 않습니다. 화자분리는 CPU 고정입니다(PRD 8장)."
        )

    import torch
    from speechbrain.inference.speaker import EncoderClassifier

    # 물리 8코어만 쓴다 — 16스레드로 올리면 사내 RAG 컨테이너의 응답이 느려진다(PRD 8장).
    torch.set_num_threads(CPU_THREADS)

    started = time.monotonic()
    log.info(
        "ECAPA 인코더 로드 시작 source=%s savedir=%s device=cpu threads=%d "
        "(최초 실행은 약 90MB 다운로드가 포함된다)",
        ECAPA_SOURCE,
        SPEECHBRAIN_CACHE_DIR,
        CPU_THREADS,
    )
    _encoder = EncoderClassifier.from_hparams(
        source=ECAPA_SOURCE,
        savedir=SPEECHBRAIN_CACHE_DIR,
        run_opts={"device": "cpu"},
    )
    log.info("ECAPA 인코더 로드 완료 (%.1f초)", time.monotonic() - started)
    return _encoder


def embed_window(start_sec: float, end_sec: float) -> tuple[float, float] | None:
    """세그먼트에서 임베딩에 쓸 구간을 고른다 (순수).

    짧으면 None(이웃에서 물려받는다), 길면 가운데 `MAX_EMBED_SEC` 만 쓴다.
    """
    if end_sec is None or start_sec is None:
        return None
    span = float(end_sec) - float(start_sec)
    if span < MIN_EMBED_SEC:
        return None
    if span <= MAX_EMBED_SEC:
        return float(start_sec), float(end_sec)
    center = (float(start_sec) + float(end_sec)) / 2.0
    half = MAX_EMBED_SEC / 2.0
    return center - half, center + half


def _embed_segments(wav_path: Path, segments: Sequence[dict], encoder):
    """세그먼트별 ECAPA 임베딩. `(위치 리스트, (n, d) 배열)`.

    파일 전체를 메모리에 올리지 않는다 — 125분 wav 는 float32 로 480MB 다.
    `soundfile` 의 프레임 범위 읽기로 필요한 구간만 꺼낸다.
    """
    import numpy as np
    import soundfile as sf
    import torch

    info = sf.info(str(wav_path))
    total_frames = int(info.frames)
    rate = int(info.samplerate) or WAV_SAMPLE_RATE

    positions: list[int] = []
    vectors: list = []

    for i, seg in enumerate(segments):
        window = embed_window(seg.get("start"), seg.get("end"))
        if window is None:
            continue
        begin = max(0, int(window[0] * rate))
        finish = min(total_frames, int(window[1] * rate))
        if finish - begin < int(MIN_EMBED_SEC * rate):
            continue

        block = sf.read(str(wav_path), start=begin, stop=finish, dtype="float32")[0]
        if block.ndim > 1:  # 정규화 wav 는 mono 지만 방어적으로
            block = block.mean(axis=1)
        if not np.isfinite(block).all() or float(np.abs(block).max(initial=0.0)) == 0.0:
            continue  # 무음 구간 — 임베딩이 의미 없다

        with torch.no_grad():
            emb = encoder.encode_batch(torch.from_numpy(block).unsqueeze(0))
        vectors.append(emb.squeeze().detach().cpu().numpy())
        positions.append(i)

    if not vectors:
        return [], np.zeros((0, 0))
    return positions, np.vstack(vectors)


# ── 진입점 ───────────────────────────────────────────────────────────────────


def diarize(
    wav_path: str | Path,
    segments: Sequence[dict],
    *,
    backend: str | None = None,
    encoder=None,
) -> DiarizationResult:
    """세그먼트에 화자 라벨을 붙인다 (PRD 6.2 DIARIZING).

    **예외를 던지지 않는다.** 무엇이 실패하든 `backend="failed"` + `warning` 으로 돌아오고
    호출자는 라벨 없이 다음 단계로 간다(PRD 6.2 "실패 시 경고만 남기고 통과").
    `backend="none"` 은 **`DIARIZATION=none` 으로 끈 경우 하나뿐**이다.

    Args:
        wav_path: `worker.audio.to_wav` 가 만든 16kHz mono wav. **원본이 아니다** —
            이 함수는 `normalized_wav()` 블록 안에서 불려야 한다(밖에서는 이미 지워졌다).
        segments: 전사 산출물 `[{start, end, text}]`. 시간순이어야 한다.
        backend: 없으면 `DIARIZATION` 환경변수. 테스트가 값을 직접 넣는 구멍이다.
        encoder: 가짜 인코더 주입용. 기본은 warm 캐시.
    """
    total = len(segments)
    resolved, warning = resolve_backend(backend)

    if resolved == BACKEND_NONE:
        log.info("화자분리를 건너뛴다 (DIARIZATION=none) segments=%d", total)
        return DiarizationResult(backend=BACKEND_NONE, labels=[None] * total)
    if warning:
        log.warning("%s", warning)
    if total == 0:
        # 끈 것이 아니라 **붙일 곳이 없어 못 붙인 것**이다 — `none` 으로 기록하면 화면이
        # "화자분리를 하지 않음(설정)"으로 단정한다.
        return DiarizationResult(
            backend=BACKEND_FAILED, labels=[], warning="전사 세그먼트가 없어 화자분리를 생략했다."
        )

    started = time.monotonic()
    try:
        enc = encoder if encoder is not None else get_encoder()
        positions, matrix = _embed_segments(Path(wav_path), segments, enc)
        if not positions:
            return DiarizationResult(
                backend=BACKEND_FAILED,
                labels=[None] * total,
                elapsed_sec=time.monotonic() - started,
                warning=(
                    f"{MIN_EMBED_SEC}초 이상인 발화 구간이 없어 화자를 구분하지 못했다 "
                    f"(세그먼트 {total}개)."
                ),
            )
        cluster_ids = cluster_embeddings(matrix)
        labels = spread_labels(total, positions, cluster_ids)
        speakers = len({label for label in labels if label})
        elapsed = time.monotonic() - started
        log.info(
            "DIARIZING 완료 backend=%s 화자=%d명 세그먼트=%d(임베딩 %d) %.1f초",
            resolved,
            speakers,
            total,
            len(positions),
            elapsed,
        )
        return DiarizationResult(
            backend=resolved,
            labels=labels,
            speakers=speakers,
            elapsed_sec=elapsed,
            warning=warning,
            embedded=len(positions),
        )
    except Exception as exc:  # 모델 다운로드 실패·손상 wav·메모리 부족 등 전부
        # **경고만 남기고 통과한다** (PRD 6.2). 화자 라벨은 보조 정보이므로 이것 때문에
        # 45~80분짜리 전사와 요약을 잃지 않는다.
        log.exception("화자분리 실패 — 라벨 없이 계속 진행한다 wav=%s", Path(wav_path).name)
        return DiarizationResult(
            backend=BACKEND_FAILED,
            labels=[None] * total,
            elapsed_sec=time.monotonic() - started,
            warning=f"화자분리에 실패해 화자 라벨 없이 진행했습니다: {exc}",
        )
