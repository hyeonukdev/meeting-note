"""환경변수 일괄 수집. 다른 모듈은 os.environ 을 직접 읽지 않고 여기서만 가져온다."""

import logging
import os

log = logging.getLogger("meetingnote.config")


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _sanitize_secret(name: str) -> str:
    """토큰류 환경변수를 정리하고 **os.environ 에도 되써서** 오염을 무력화한다.

    3단계 실측 사고: `.env` 에 `HF_TOKEN=   # 선택. 넣으면 pyannote…` 처럼 **빈 값 뒤에
    한국어 인라인 주석**이 붙어 있었다. docker compose 는 값이 있는 줄(`BEAM_SIZE=5 # …`)
    에서는 주석을 떼지만 값이 비어 있으면 `# …` 전체를 값으로 넘긴다. 그 결과
    huggingface_hub 가 `Authorization: Bearer # 선택…` 헤더를 만들고, httpx 가 헤더를
    ascii 로 인코딩하다 `UnicodeEncodeError: 'ascii' codec can't encode characters` 로
    죽어 전사가 FAILED 로 끝났다.

    `.env`·`.env.example` 을 고쳐 원인은 제거했지만, 여기서 한 번 더 막는다.
    **huggingface_hub 는 우리 config 를 거치지 않고 os.environ 을 직접 읽으므로**
    파이썬 변수만 비워서는 소용이 없다. worker 는 이 모듈을 faster_whisper 보다 먼저
    import 하므로(모델 로드는 지연 import) 되쓰기가 항상 먼저 적용된다.

    비ASCII 나 `#` 로 시작하는 값은 실제 토큰일 수 없다 — 조용히 무시하지 않고 경고를
    남긴다. 진짜 토큰을 넣었는데 오타로 버려지면 사용자가 원인을 못 찾는다.
    """
    raw = os.environ.get(name, "")
    token = raw.strip()
    if token and (not token.isascii() or token.startswith("#")):
        log.warning(
            "%s 값이 토큰 형식이 아니어서 무시한다(%r). "
            ".env 에서 빈 값 뒤에 인라인 주석을 붙이지 않았는지 확인하라.",
            name,
            token[:40],
        )
        token = ""
    os.environ[name] = token
    return token


# ── 인프라 ───────────────────────────────────────────────────────────────────
DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql+psycopg://app:app@db:5432/notes"
)
REDIS_URL = os.environ.get("REDIS_URL", "redis://valkey:6379/0")
AUDIO_DIR = os.environ.get("AUDIO_DIR", "/data/audio")

# ── 요약 LLM (호스트 Ollama · 사내 RAG와 러너 공유) ──────────────────────────
#
#   요약 요청에 num_ctx 를 절대 넣지 않는다.
#   LLM_MODEL 의 -wiki 태그에 num_ctx 8192 가 이미 박혀 있어 RAG 가 이미 띄운
#   러너를 그대로 재사용한다(추가 VRAM 0, RAG 지연 0). 요청에 num_ctx 를 실으면
#   Ollama 가 파라미터가 다른 별도 러너(약 17GB)를 띄우고, 24GB VRAM 을 초과해
#   사내 RAG 러너가 축출된다. 이것이 이 설계의 유일한 깨지기 쉬운 지점이다.
#   또한 호출은 /api/generate 만 쓴다 — 이 서버 구성에서 /api/chat 은 format 을
#   무시한다(실측 확인).
#
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434")
LLM_MODEL = os.environ.get("LLM_MODEL", "qwen3.6:27b-wiki")

# 요약 호출 1회(청크 1개)의 읽기 타임아웃(초). **반드시 유한해야 한다** — 워커가
# `--concurrency=1` 이라 Ollama 응답을 무한정 기다리면 뒤에 쌓인 회의가 전부 멈춘다.
# 900초는 러너 콜드 로드(실측 약 5초) + 8192 컨텍스트 생성에 충분하고, 사내 RAG 와
# 러너를 공유해 요청이 대기하는 경우까지 흡수한다. 청크 20개 상한과 곱해도 최악 5시간이라
# 전사(45~80분)와 같은 자리수에 머문다.
LLM_TIMEOUT_SEC = _int("LLM_TIMEOUT_SEC", 900)

# ── 전사·화자분리 (CPU 고정 — GPU 는 사내 RAG 전용) ──────────────────────────
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "large-v3")
DEVICE = os.environ.get("DEVICE", "cpu")
COMPUTE_TYPE = os.environ.get("COMPUTE_TYPE", "int8")
CPU_THREADS = _int("CPU_THREADS", 8)
BEAM_SIZE = _int("BEAM_SIZE", 5)
DIARIZATION = os.environ.get("DIARIZATION", "speechbrain")
# ECAPA 가중치를 푸는 자리. compose 의 `model-cache:/root/.cache/torch` 볼륨 아래라
# 컨테이너를 다시 만들어도 재다운로드가 없다. speechbrain 은 기본값이 **작업
# 디렉터리(`/srv/pretrained_models`)** 라 그대로 두면 컨테이너 수명마다 90MB 를 다시
# 받는다. `.env` 표면을 늘리지 않으려고 compose 에는 노출하지 않는다(기본값이 정답).
SPEECHBRAIN_CACHE_DIR = os.environ.get(
    "SPEECHBRAIN_CACHE_DIR", "/root/.cache/torch/speechbrain-ecapa"
)
# HF_TOKEN 은 8·10단계(pyannote 승격)에서만 쓰인다. 전사 모델
# `Systran/faster-whisper-large-v3` 는 게이트가 없어 토큰이 아예 필요 없다(PRD 2장 #5).
# 그런데 huggingface_hub 는 값이 있으면 무조건 Authorization 헤더에 실으므로, 쓰이지도
# 않는 오염된 값 하나가 전사를 죽인다. 그래서 여기서 정리한다.
HF_TOKEN = _sanitize_secret("HF_TOKEN")

# ── 수명주기·상한 ────────────────────────────────────────────────────────────
# 업로드 상한 300MB (PRD 12장). Caddy 의 `request_body max_size 300MiB` 와 **바이트까지
# 같은 값**이어야 한다 — 프록시가 먼저 끊고(413), API 검사는 Caddy 를 우회하는 경로
# (개발용 127.0.0.1:8100)를 위한 이중 방어다. 2단계에서는 Caddy 가 10진 300MB
# (300,000,000B)로, 여기가 2진 300MiB(314,572,800B)로 어긋나 API 가드가 절대 도달할 수
# 없는 죽은 코드였다. 3단계에서 Caddyfile 을 300MiB 로 바꿔 통일했다.
MAX_UPLOAD_MB = _int("MAX_UPLOAD_MB", 300)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

# 오디오 길이 상한(분) — PRD 12장 "오디오 길이 125분 초과는 거부".
# 녹음 상한 120분(D12) + 여유 5분. 검사는 ffprobe 가 있는 워커에서 한다(worker/audio.py).
MAX_AUDIO_MINUTES = _int("MAX_AUDIO_MINUTES", 125)

AUDIO_RETENTION_DAYS = _int("AUDIO_RETENTION_DAYS", 7)
MAX_RECORD_MINUTES = _int("MAX_RECORD_MINUTES", 60)
MAX_EXTENSIONS = _int("MAX_EXTENSIONS", 1)
WARN_BEFORE_MINUTES = _int("WARN_BEFORE_MINUTES", 5)

# 진행률 DB 커밋 주기(초). 너무 짧으면 DB 를 때리고, 없으면 UI 가 멈춘 것처럼 보인다.
PROGRESS_COMMIT_SEC = _int("PROGRESS_COMMIT_SEC", 5)
