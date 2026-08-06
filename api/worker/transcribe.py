"""전사 — faster-whisper large-v3, **CPU 고정** (PRD 8·9.5장).

이 모듈도 DB·celery 를 모르는 순수 함수다. 진행률은 콜백으로만 밖에 알린다 —
DB 커밋은 호출자(worker/tasks.py)의 책임이다. 그래서 `pipeline-benchmarker` 가
컨테이너 없이 `transcribe()` 를 직접 불러 RTF 를 잴 수 있다.

**GPU 를 쓰지 않는다.** 3090 은 사내 RAG 전용이다. `device="cpu"`, `compute_type="int8"`,
`cpu_threads=8`(물리 코어 수) — 16스레드로 올리면 사내 RAG 컨테이너의 응답이 느려진다.
속도가 문제면 PRD 9.5 가 정한 완화 수단은 `BEAM_SIZE=1`(환경변수)이다. 정확도는
GPU 와 동일하고 속도에만 영향한다(PRD 8장).

모델은 **워커 프로세스당 1회 로드해 warm 유지**한다(PRD 9.5). 3GB 모델을 매 회의마다
다시 읽으면 회의당 수십 초를 버린다. celery `--concurrency=1` 이므로 프로세스 전역
캐시 하나로 충분하다.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from app.config import BEAM_SIZE, COMPUTE_TYPE, CPU_THREADS, DEVICE, PROGRESS_COMMIT_SEC, WHISPER_MODEL

log = logging.getLogger("meetingnote.worker.transcribe")

# 진행률 콜백 시그니처: (처리된 오디오 초, 전체 오디오 초) -> None
ProgressCallback = Callable[[float, float], None]

# 모듈 전역 warm 캐시. 지연 로드이므로 import 만으로는 3GB 를 읽지 않는다
# (celery 기동 시간과 api 이미지 빌드에 영향을 주지 않는다).
_model = None
_model_key: tuple | None = None


@dataclass
class TranscriptResult:
    """전사 산출물. DB `transcripts` 한 행에 그대로 대응한다 (PRD 11장)."""

    # 세그먼트 줄바꿈으로 이어붙인 전문. 4단계 청킹이 이 줄 경계를 문장 경계로 쓴다.
    full_text: str = ""
    # [{start, end, text}] — **speaker 키는 넣지 않는다.** 화자분리는 8단계이고,
    # PRD 11장이 "speaker 는 없을 수 있음"을 명시한다. 없는 라벨을 빈 값으로 채우면
    # 소비자가 "화자 미상"과 "화자분리 미구현"을 구분할 수 없다.
    segments: list[dict] = field(default_factory=list)
    language: str | None = None
    # faster-whisper 가 보고한 오디오 길이(초). ffprobe 값과의 교차 확인용.
    audio_duration_sec: float | None = None
    # 전사에만 쓴 벽시계 시간(초). 모델 로드는 제외 — RTF 계산의 분자.
    elapsed_sec: float = 0.0


def get_model():
    """WhisperModel 을 한 번만 로드해 재사용한다 (PRD 9.5).

    최초 호출에서 `Systran/faster-whisper-large-v3`(약 3GB)를 HF 캐시로 받는다.
    캐시는 compose 의 `hf-cache:/root/.cache/huggingface` 볼륨에 떨어지므로 컨테이너를
    다시 만들어도 재다운로드가 없다. PRD 7장에서 **유일하게 허용된 신규 다운로드**다.
    """
    global _model, _model_key

    if DEVICE.strip().lower() != "cpu":
        # 안전장치. GPU 는 사내 RAG 전용이며 이 프로젝트는 어떤 경로로도 GPU 를 잡지
        # 않는다. 설정이 잘못 들어오면 조용히 GPU 를 먹는 대신 즉시 실패한다.
        raise RuntimeError(
            f"DEVICE={DEVICE!r} 는 허용되지 않습니다. 전사는 CPU 고정입니다(PRD 8장)."
        )

    key = (WHISPER_MODEL, DEVICE, COMPUTE_TYPE, CPU_THREADS)
    if _model is not None and _model_key == key:
        return _model

    from faster_whisper import WhisperModel  # 지연 import — 모듈 로드 비용을 미룬다

    started = time.monotonic()
    log.info(
        "Whisper 모델 로드 시작 model=%s device=%s compute_type=%s cpu_threads=%d "
        "(최초 실행은 약 3GB 다운로드가 포함된다)",
        WHISPER_MODEL,
        DEVICE,
        COMPUTE_TYPE,
        CPU_THREADS,
    )
    _model = WhisperModel(
        WHISPER_MODEL,
        device=DEVICE,
        compute_type=COMPUTE_TYPE,
        cpu_threads=CPU_THREADS,
        num_workers=1,  # concurrency=1 이므로 내부 병렬도 1
    )
    _model_key = key
    log.info("Whisper 모델 로드 완료 (%.1f초) — 이후 회의는 warm 상태로 시작한다", time.monotonic() - started)
    return _model


def transcribe(
    wav_path: str | Path,
    *,
    language: str = "ko",
    beam_size: int = BEAM_SIZE,
    initial_prompt: str | None = None,
    duration_sec: float | None = None,
    on_progress: ProgressCallback | None = None,
    progress_interval_sec: int = PROGRESS_COMMIT_SEC,
    model=None,
) -> TranscriptResult:
    """16kHz mono wav 를 전사한다 (PRD 9.5).

    Args:
        wav_path: `worker.audio.to_wav` 산출물.
        language: 한국어 회의이므로 자동 감지를 쓰지 않는다 — 감지 실패 시 통째로 망친다.
        beam_size: 기본 5(정확도 우선). `BEAM_SIZE=1` 로 약 2배 단축 가능(PRD 9.5).
        initial_prompt: 사내 고유명사 인식률을 올리는 힌트.
            **PRD 9.5 는 이 값을 태그 마스터(제품·프로젝트 항목명)에서 동적 생성하라고
            정한다. 그런데 태그 3테이블은 5단계 산출물이다.** 그래서 3단계는 None 으로
            두고 이 인자를 주입 지점으로 열어 둔다 — 5단계 `worker/tagging.py` 가
            태그 마스터에서 문자열을 만들어 tasks.py 를 통해 여기로 넘긴다.
        duration_sec: 진행률 분모. 없으면 faster-whisper 가 보고한 길이를 쓴다.
        on_progress: `(처리된 초, 전체 초)`. **`progress_interval_sec` 주기로만 호출**한다 —
            세그먼트마다 부르면 호출자가 DB 를 초당 여러 번 때린다(PRD 6.3 "5초마다 갱신").
            이 값은 **하한(스로틀)** 이다. 진행률은 세그먼트가 끝날 때만 값이 바뀌므로
            실제 갱신 간격은 `max(5초, 세그먼트 1개 생산시간)` 이다. 3단계 실측에서
            `beam_size=5` · 8스레드 CPU 의 세그먼트 생산시간이 12~18초여서 그만큼으로
            벌어졌다. 세그먼트 사이에 값이 변하지 않으므로 더 자주 커밋할 이유가 없다.
        model: 테스트·벤치에서 가짜 모델을 주입하기 위한 구멍. 기본은 warm 캐시.

    Returns:
        TranscriptResult
    """
    mdl = model if model is not None else get_model()
    started = time.monotonic()

    # faster-whisper 는 세그먼트를 **제너레이터로 스트리밍**한다. 그래서 아래 for 루프가
    # 도는 동안 실제 전사가 진행되고, 세그먼트 종료시각으로 진행률을 낼 수 있다(PRD 6.3).
    segment_iter, info = mdl.transcribe(
        str(wav_path),
        language=language,
        vad_filter=True,  # 무음 구간을 건너뛴다 — 속도와 환각(무음에서의 반복) 모두 개선
        beam_size=beam_size,
        initial_prompt=initial_prompt,
    )

    total = float(duration_sec or getattr(info, "duration", 0.0) or 0.0)

    segments: list[dict] = []
    texts: list[str] = []
    last_notify = time.monotonic()

    for seg in segment_iter:
        text = (seg.text or "").strip()
        if not text:
            continue  # VAD 로 걸러진 빈 구간은 저장하지 않는다
        segments.append(
            {
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": text,
            }
        )
        texts.append(text)

        if on_progress is None or total <= 0:
            continue
        now = time.monotonic()
        if now - last_notify >= progress_interval_sec:
            last_notify = now
            on_progress(min(float(seg.end), total), total)

    result = TranscriptResult(
        full_text="\n".join(texts),
        segments=segments,
        language=getattr(info, "language", None) or language,
        audio_duration_sec=float(getattr(info, "duration", 0.0) or 0.0) or None,
        elapsed_sec=time.monotonic() - started,
    )
    log.info(
        "전사 완료 segments=%d chars=%d audio=%.1f초 처리=%.1f초 RTF=%.2f",
        len(result.segments),
        len(result.full_text),
        total,
        result.elapsed_sec,
        (result.elapsed_sec / total) if total > 0 else 0.0,
    )
    return result
