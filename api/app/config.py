"""환경변수 일괄 수집. 다른 모듈은 os.environ 을 직접 읽지 않고 여기서만 가져온다."""

import os


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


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

# ── 전사·화자분리 (CPU 고정 — GPU 는 사내 RAG 전용) ──────────────────────────
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "large-v3")
DEVICE = os.environ.get("DEVICE", "cpu")
COMPUTE_TYPE = os.environ.get("COMPUTE_TYPE", "int8")
CPU_THREADS = _int("CPU_THREADS", 8)
BEAM_SIZE = _int("BEAM_SIZE", 5)
DIARIZATION = os.environ.get("DIARIZATION", "speechbrain")
HF_TOKEN = os.environ.get("HF_TOKEN", "")

# ── 수명주기·상한 ────────────────────────────────────────────────────────────
# 업로드 상한 300MB (PRD 12장). Caddy 의 `request_body max_size 300MB` 와 같은 값이어야
# 한다 — 프록시가 먼저 끊고(413), API 검사는 Caddy 를 우회하는 경로(개발용 127.0.0.1:8100)
# 를 위한 이중 방어다. 오디오 길이 125분 상한은 ffprobe 가 필요하므로 3단계 worker/audio.py.
MAX_UPLOAD_MB = _int("MAX_UPLOAD_MB", 300)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

AUDIO_RETENTION_DAYS = _int("AUDIO_RETENTION_DAYS", 7)
MAX_RECORD_MINUTES = _int("MAX_RECORD_MINUTES", 60)
MAX_EXTENSIONS = _int("MAX_EXTENSIONS", 1)
WARN_BEFORE_MINUTES = _int("WARN_BEFORE_MINUTES", 5)

# 진행률 DB 커밋 주기(초). 너무 짧으면 DB 를 때리고, 없으면 UI 가 멈춘 것처럼 보인다.
PROGRESS_COMMIT_SEC = _int("PROGRESS_COMMIT_SEC", 5)
