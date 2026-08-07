"""요약 — 청킹 + refine 루프 + Ollama `/api/generate` JSON 스키마 호출 (PRD 9장).

이 모듈도 `worker/audio.py`·`worker/transcribe.py` 와 같은 규칙을 지킨다: **DB·celery 를
모르는 순수 함수만** 담는다. 진행률은 콜백으로만 밖에 알리고 DB 커밋은 호출자
(`worker/tasks.py`)의 책임이다. 그래서 `pipeline-benchmarker`·`korean-quality-judge` 가
컨테이너 없이 `chunk()` / `refine()` 을 직접 불러 검증할 수 있다.


자원 불변식 — 이 파일이 이 프로젝트에서 처음 GPU 를 (간접적으로) 건드리는 곳이다
────────────────────────────────────────────────────────────────────────────────
1. **요청에 `num_ctx` 를 절대 넣지 않는다.**
   `LLM_MODEL`(`qwen3.6:27b-wiki`)의 태그에 `num_ctx 8192` 가 이미 박혀 있고, 사내 RAG
   스택이 **같은 태그·같은 파라미터로 이미 띄워 둔 러너**를 그대로 재사용하는 것이 이
   설계의 전제다(PRD 8장, D3). 요청에 `num_ctx` 를 실으면 Ollama 는 파라미터가 다른
   **별도 러너**를 띄운다. 실측된 러너 크기는 23.2GB(`/api/ps` 의 `size_vram`)이고
   3090 은 24GB 이므로, 두 번째 러너는 곧 사내 RAG 러너의 축출을 뜻한다.
   PRD 8장이 "이 설계의 유일한 깨지기 쉬운 지점"이라 부르는 곳이 여기다.
   샘플링 파라미터(`temperature`/`top_p`/`presence_penalty`)는 러너를 분기시키지 않으므로
   요청 단위로 지정해도 안전하다.
2. **`/api/chat` 을 쓰지 않는다.** 이 서버 구성에서 `/api/chat` 은 `format` 을 무시하고
   코드펜스나 산문을 돌려준다(PRD 2장 #4 실측). `/api/generate` 만 JSON 스키마를 실제로
   강제한다. 그래서 이 모듈에는 `/api/generate` 호출 한 곳만 있다.
3. **`think: false` 는 필수다.** 이 모델은 thinking 기능이 있어 미지정 시 추론 토큰이
   8192 예산을 잠식한다(PRD 9.3).
4. **타임아웃을 반드시 건다.** 워커는 `--concurrency=1` 이므로 Ollama 응답을 무한정
   기다리면 큐 전체가 폐색된다. 실패는 D11 대로 `FAILED` 로 떨어뜨리고 사람이 재시도한다
   (자동 재시도 없음).


5단계에서 열린 것 — 동적 enum 두 개 (PRD 9.4)
────────────────────────────────────────────────────────────────────────────────
4단계는 태그 마스터가 없어 `owners` 를 항상 `None` 으로 받았고 `tags_existing.value` 도
평문 `string` 이었다. 5단계에서 태그 3테이블이 생기면서 둘 다 **요청 시점 마스터로 채우는
enum** 이 되었다. `/api/generate` 가 스키마를 실제로 강제하므로(PRD 2장 #4) 존재하지 않는
담당자·태그를 모델이 **문법 수준에서 만들어낼 수 없다**(환각의 구조적 차단).

주입 지점은 `refine(owners=…, owner_aliases=…, tag_categories=…, tag_values=…)` 하나이며,
모두 기본값 `None` 이라 **마스터가 비어 있으면 4단계와 똑같이 동작한다** — 항목을 아직
등록하지 않은 첫 사용자가 enum `[]` 때문에 아무 태그도 못 받는 상태에 빠지지 않는다.

`owner` 정규화 순서 — **별칭 → 존칭 제거 → 별칭 재조회 → enum 비교**
────────────────────────────────────────────────────────────────────────────────
enum 을 강제해도 모델이 항상 정확한 표기를 주지는 않고(4단계 실측: `민수님`), 스키마
강제만 믿으면 마스터 밖 표기가 그대로 저장된다. 그래서 코드로도 되돌린다. 순서가 핵심이다:
`tag_options.aliases` 흡수를 **enum 비교보다 먼저** 해야 마스터가 `민수` 인데 모델이
`민수님`·`김민수` 를 준 경우에 **담당자가 살아남는다.** 순서를 뒤집으면 마스터에 없다는
이유로 먼저 지워지고, 남은 정규화는 빈 문자열에 적용된다. 존칭을 뗀 뒤 별칭을 한 번 더
보는 이유는 `김민수님` → `김민수`(별칭) → `민수` 를 살리기 위해서다(`resolve_owner`).

그리고 그럼에도 되돌리지 못한 담당자는 **세지 않고 버리지 않는다.** `SummaryResult.
dropped_owners` 로 올려 보내 API·UI 가 "N건이 비워졌다"를 보여 준다. 조용히 사라지는 것이
4단계 심사가 지목한 결함 자체였다.

6단계에서 닫은 것 — owner 에도 **최소 근거 규칙**
────────────────────────────────────────────────────────────────────────────────
5단계는 태그에만 근거 검사를 걸었다. 그 결과 **참석자 태그는 녹취록에 이름이 없으면
폐기되는데, 같은 사람에게 일이 배정되는 것은 통과하는** 비대칭이 남았다 —
`민수` 가 전사본에 0회 등장해도 참석자 마스터에 있으면 `owner=민수` 가 그대로 저장된다.
동적 enum 은 "없는 이름을 지어내기"만 막고 "있는 이름을 근거 없이 고르기"는 막지 못한다
(5단계 실측: 모델이 마스터의 이름을 그대로 참석자로 붙였다).

그래서 `_dedupe_action_items` 가 enum 비교 뒤에 `worker.tagging.is_grounded` 를 한 번 더
건다. 검사 규칙을 여기에 다시 쓰지 않고 **태그와 같은 함수를 부른다** — 두 곳이 다른
규칙을 쓰면 "태그에서는 버려졌는데 담당자로는 남은 이름"이 다시 생긴다. 통과하지 못한
이름은 새 경로를 만들지 않고 기존 `dropped_owners` 로 보낸다(→ `summaries.owner_dropped`
→ 상세 화면 배너). 근거가 없으므로 `apply_tags` 의 같은 검사가 참석자 제안으로도 올리지
않는다 — 사람 눈에는 보이되 마스터는 오염되지 않는다.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable

import requests

from app.config import LLM_MODEL, LLM_TIMEOUT_SEC, OLLAMA_URL

# 대조 키는 api·worker 가 공유해야 하므로 `app/` 에 있다 (그쪽 주석 참조).
# 이 모듈은 여전히 DB·celery 를 모른다 — `app.models` 에서 가져오는 것은 순수 함수 하나뿐이다.
from app.models import CAT_PARTICIPANT, alias_key, strip_invisible

# 최소 근거 검사는 태그와 **같은 함수**를 쓴다(위 6단계 주석). `worker.tagging` 의
# 순수 함수 하나만 가져오며, 그쪽은 이 모듈을 import 하지 않으므로 순환이 없다.
from worker.tagging import is_grounded

log = logging.getLogger("meetingnote.worker.summarize")


# ── 청킹 파라미터 (PRD 9.1) ──────────────────────────────────────────────────
#
#   컨텍스트 8192 = 입력 + 출력. 예산: 출력 1,200토큰 + 지침 400토큰 + 누적요약
#   1,000토큰 → 청크 입력 ≈ 5,500토큰. 한국어는 토큰당 1.4~1.7자 수준이므로 4,000자가
#   그 예산에 들어간다. 환경변수로 열지 않는다 — 이 값들은 컨텍스트 8192 와 한 묶음이라
#   따로 바꾸면 조용히 컨텍스트를 넘긴다.
#
CHUNK_TARGET_CHARS = 4000
CHUNK_OVERLAP_CHARS = 300
# 청크 20개(≈5시간) 초과는 처리하지 않는다 — 무한 루프 방지 안전장치(PRD 9.1).
# 녹음 상한이 120분(D12)이므로 정상 경로에서는 9~10개가 최대다.
MAX_CHUNKS = 20

# 누적요약 상한 (PRD 9.2). 초과하면 다음 프롬프트에 압축 지시를 넣고, 동시에 코드로도
# 자른다 — 모델이 지시를 무시했을 때 컨텍스트가 계속 부푸는 것을 막아야 한다.
ROLLING_MAX_CHARS = 1500

# 되먹임 목록 상한 (4단계 korean-quality-judge 지적 ①).
#
#   앞 청크에서 이미 수집한 decisions·action_items 를 다음 프롬프트에 그대로 되먹인다.
#   그 전에는 모델에게 주는 앞 문맥이 산문 `rolling_summary` 뿐이어서 **무엇이 이미
#   수집되었는지 알 방법이 없었고**, 그래서 "앞 조각에서 이미 나온 것을 다시 넣지 않아도
#   된다"는 지시가 지켜질 수 없었다. `_norm_key` 는 문자열 정규화 기반이라(PRD 9.2 가
#   지정한 방법) 표현이 다른 재출력은 잡지 못한다. 그래서 **모델이 애초에 재출력하지
#   않게** 만드는 것이 유일하게 안전한 수단이다.
#
#   임계값 기반 의미 병합은 도입하지 않는다. 같은 회의에 "복합 인덱스 스테이징 적용"
#   (준호/내일 오전)과 "운영 환경에 복합 인덱스 반영"(준호/토요일 새벽)처럼 표현이 매우
#   비슷하지만 담당자·기한·대상이 다른 별개 작업이 실제로 존재한다. 병합하면 토요일
#   새벽 운영 작업이 회의록에서 사라진다 — 중복 한 줄은 사람이 30초에 지우지만 사라진
#   작업은 아무도 모른다.
#
#   상한은 컨텍스트 8192 예산에서 나온다: 청크 4,000자 + 누적요약 1,500자 + 되먹임
#   1,200자(두 목록 합계) ≈ 6,700자. 되먹임이 무한정 자라면 청크 입력이 밀려난다.
FEEDBACK_MAX_ITEMS = 15
FEEDBACK_MAX_CHARS = 600

# 태그 마스터 나열 상한 (글자).
#
#   프롬프트에 마스터를 나열하는 것은 "값은 맞고 카테고리가 틀린" 조합을 줄이는
#   장치지만(build_prompt 주석), **상한이 없으면 컨텍스트를 조용히 잡아먹는다.**
#   참석자 60 + 제품 80 + 프로젝트 60 을 등록한 회사에서 나열만 2,000~3,000자가 된다.
#   예산(8192 토큰 · 4단계 실측 0.52토큰/자)을 글자로 환산하면:
#       지침 1,400 + 청크 4,000 + 누적요약 1,500 + 되먹임 1,200 ≈ 8,100자 ≈ 4,200토큰
#       + 출력 1,200토큰 ≈ 5,400토큰 → 남는 여유 ≈ 2,700토큰 ≈ 5,100자
#   여기에서 안전 여유를 크게 남겨 태그 나열 전체 1,500자(≈780토큰), 카테고리당 600자,
#   참석자 400자로 묶는다. **Ollama 는 컨텍스트를 넘기면 프롬프트 앞부분(=지침)부터
#   잘라내므로** 넘겨도 오류가 나지 않고 요약 품질만 무너진다 — 추적이 거의 불가능한
#   고장이라 상한이 필수다. 잘라낼 때는 반드시 로그를 남긴다(조용한 절단 금지).
TAG_LIST_MAX_CHARS_PER_CATEGORY = 600
TAG_LIST_MAX_CHARS_TOTAL = 1500
OWNER_LIST_MAX_CHARS = 400

# 문장 경계. **글자 수로 문장 중간을 절단하는 것이 요약 품질을 가장 크게 망친다**(PRD 9.1).
# 전사본은 `worker/transcribe.py` 가 세그먼트를 줄바꿈으로 이어붙인 것이므로 줄 경계가
# 이미 사실상 문장 경계다. 줄 하나가 너무 길 때만 종결부호로 한 번 더 쪼갠다.
# (화자 턴 경계는 8단계 화자분리가 붙은 뒤에야 존재한다 — PRD 9.1 의 "없으면 문장" 경로다.)
_SENTENCE_RE = re.compile(r"[^.!?。．！？…]*[.!?。．！？…]+[\"'”’)\]]*\s*|[^.!?。．！？…]+$")

# 중복 제거용 정규화에서 지울 것: 앞뒤 공백·연속 공백·문장 끝 부호·목록 기호.
_WS_RE = re.compile(r"\s+")
_TRAILING_RE = re.compile(r"[\s.、,·…!?。．！？]+$")
# 목록 기호만 지운다. 숫자는 `1)` `2.` 처럼 **번호 뒤에 구두점과 공백이 올 때만** 기호로
# 본다. `\d+` 를 무조건 지우면 "3명 선정"과 "5명 선정"이 같은 키가 되어 **서로 다른
# 결정이 하나로 합쳐진다** — 중복이 남는 것보다 훨씬 나쁜 결과다.
_LEADING_RE = re.compile(r"^(?:[-*•·]|\d{1,2}[.)])\s+")

# owner 뒤에 붙는 존칭. 프롬프트로도 막지만(규칙 4) 모델이 흘리는 것이 실측되었고, 그
# 대가는 4단계에서는 중복 한 줄이지만 **5단계에서는 담당자 유실**이다 —
# `_dedupe_action_items` 가 참석자 마스터 밖의 owner 를 빈 문자열로 만들기 때문에
# 마스터가 `민수` 인데 모델이 `민수님` 을 주면 담당자가 조용히 사라진다.
# 그래서 enum 검증 **전에** 코드로 떼어낸다.
_HONORIFIC_RE = re.compile(r"\s*(?:님|씨|선생님)$")

# 한자(CJK 통합한자 + 확장 A) 혼입 관측용 (규칙 7). 코드포인트로 판정한다.
def _CJK_RANGES(ch: str) -> bool:  # noqa: N802 — 상수처럼 쓰는 판정 함수
    cp = ord(ch)
    return 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF


# 경고 임계값. 한자 2자 미만이거나 비율이 낮으면 정당한 고유명사일 수 있어 조용히 둔다.
_CJK_WARN_MIN = 2
_CJK_WARN_RATIO = 0.15


class SummarizeError(Exception):
    """요약 실패. 메시지는 그대로 `meetings.error` 에 들어가므로 사용자용 한국어 문장이다."""


# ── 산출물 ───────────────────────────────────────────────────────────────────


@dataclass
class SummaryResult:
    """refine 최종 산출물. `summaries` 한 행 + `action_items` 여러 행에 대응한다(PRD 11장)."""

    summary_md: str = ""
    discussion: list[dict] = field(default_factory=list)  # [{topic, detail}]
    decisions: list[str] = field(default_factory=list)
    action_items: list[dict] = field(default_factory=list)  # [{content, owner, due_date}]
    next_agenda: list[str] = field(default_factory=list)
    project_notes: list[str] = field(default_factory=list)

    # 마지막 청크가 남긴 누적요약. 저장하지 않는다 — refine 의 내부 상태이며,
    # "요약만 재시도"(7단계)는 전사본에서 처음부터 다시 만든다.
    rolling_summary: str = ""

    # 자동 태깅 후보 (PRD 10.2). 5단계부터 `worker/tagging.py::classify` 가 마스터와
    # 대조해 confirmed/suggested 로 가른 뒤 `meeting_tags` 에 저장한다.
    tags_existing: list[dict] = field(default_factory=list)
    tags_new: list[dict] = field(default_factory=list)

    # 별칭·존칭 정규화로도 참석자 마스터에 붙이지 못해 **비워진 담당자 원문**.
    # 세어서 올려 보내는 것이 5단계 필수 이월 항목("유실 가시화")이다 — 조용히
    # 사라지면 사용자는 회의록에 담당자가 원래 없었다고 믿는다.
    dropped_owners: list[str] = field(default_factory=list)

    chunk_total: int = 0
    elapsed_sec: float = 0.0
    # 청크별 소요시간(초). 벤치와 ETA 산출이 쓴다.
    chunk_elapsed_sec: list[float] = field(default_factory=list)


# 진행률 콜백: (완료 청크 수 k, 전체 청크 수 m, 이 청크에 걸린 초) -> None
ChunkCallback = Callable[[int, int, float], None]
# 호출 주입 지점: (프롬프트, JSON 스키마) -> 파싱된 응답 dict
GenerateFn = Callable[[str, dict], dict]


# ── 청킹 (PRD 9.1) ───────────────────────────────────────────────────────────


def _hard_split(text: str, limit: int) -> list[str]:
    """어떤 경계도 없는 초장문을 마지막 수단으로 자른다."""
    return [text[i : i + limit] for i in range(0, len(text), limit)]


def _units(text: str, *, limit: int) -> list[str]:
    """전사본을 `limit` 이하의 문장 단위 조각으로 나눈다.

    1) 줄 경계(= 전사 세그먼트 경계) → 2) 종결부호 → 3) 마지막 수단으로 글자 수.
    `limit` 은 `target - overlap` 이다. 이렇게 두면 "오버랩 꼬리 + 다음 조각" 이 항상
    목표 크기에 들어가므로 청킹 루프가 제자리를 돌 수 없다.
    """
    units: list[str] = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        if len(line) <= limit:
            units.append(line)
            continue
        # 줄 하나가 상한을 넘는다(구두점 없는 긴 발화). 종결부호로 한 번 더 쪼갠다.
        buf = ""
        for sent in (m.group(0) for m in _SENTENCE_RE.finditer(line)):
            sent = sent.strip()
            if not sent:
                continue
            if len(sent) > limit:
                if buf:
                    units.append(buf)
                    buf = ""
                units.extend(_hard_split(sent, limit))
                continue
            if buf and len(buf) + 1 + len(sent) > limit:
                units.append(buf)
                buf = sent
            else:
                buf = f"{buf} {sent}".strip() if buf else sent
        if buf:
            units.append(buf)
    return units


def chunk(
    text: str,
    *,
    target_chars: int = CHUNK_TARGET_CHARS,
    overlap_chars: int = CHUNK_OVERLAP_CHARS,
    max_chunks: int = MAX_CHUNKS,
) -> list[str]:
    """전사본을 refine 입력 청크로 나눈다 (PRD 9.1).

    - 목표 4,000자 / 오버랩 300자 / **경계는 문장 경계**.
    - 오버랩은 앞 청크의 **마지막 문장들**을 그대로 다시 붙인 것이다. 문맥이 청크
      경계에서 끊기면 "그래서 그렇게 하기로 했다" 같은 대명사 문장이 근거를 잃는다.
    - 청크 20개 초과는 `SummarizeError` — 호출자가 `FAILED` 로 떨군다(PRD 9.1 안전장치).

    Raises:
        SummarizeError: 청크 수가 `max_chunks` 를 넘었을 때.
    """
    unit_limit = max(1, target_chars - overlap_chars)
    units = _units(text or "", limit=unit_limit)
    if not units:
        return []

    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    fresh = 0  # 현재 청크에 들어간 "오버랩이 아닌" 조각 수

    for unit in units:
        extra = len(unit) + (1 if cur else 0)
        # fresh == 0 이면 아직 새 내용이 없다 — 여기서 끊으면 오버랩만 담긴 청크가
        # 만들어지고 루프가 제자리를 돈다. 조금 넘겨서라도 새 조각을 하나는 넣는다.
        if cur and fresh > 0 and cur_len + extra > target_chars:
            chunks.append("\n".join(cur))
            cur = _overlap_tail(cur, overlap_chars)
            cur_len = sum(len(u) + 1 for u in cur)
            fresh = 0
            extra = len(unit) + (1 if cur else 0)
        cur.append(unit)
        cur_len += extra
        fresh += 1

    if cur:
        chunks.append("\n".join(cur))

    if len(chunks) > max_chunks:
        raise SummarizeError(
            f"전사본이 너무 깁니다(청크 {len(chunks)}개 > 상한 {max_chunks}개). "
            "회의를 나누어 올려 주세요."
        )
    return chunks


def _overlap_tail(units: list[str], overlap_chars: int) -> list[str]:
    """다음 청크 앞에 다시 붙일 꼬리 문장들 (합계 `overlap_chars` 이하)."""
    tail: list[str] = []
    total = 0
    for unit in reversed(units):
        if total + len(unit) > overlap_chars:
            break
        tail.insert(0, unit)
        total += len(unit) + 1
    return tail


# ── JSON 스키마 (PRD 9.4) ────────────────────────────────────────────────────


def build_schema(
    owners: list[str] | None = None,
    *,
    tag_categories: list[str] | None = None,
    tag_values: list[str] | None = None,
) -> dict:
    """`/api/generate` 의 `format` 에 넣을 JSON 스키마 (PRD 9.4 그대로).

    Args:
        owners: 참석자 목록. 주면 `action_items[].owner` 가 **동적 enum** 이 되어
            목록에 없는 이름을 모델이 만들어낼 수 없다(PRD 9.4 환각의 구조적 차단).
            비면 자유 문자열을 허용한다 — enum 을 `[""]` 하나로 두면 전사에 이름이
            또렷하게 나온 액션 아이템의 담당자까지 지워진다.
        tag_categories: 활성 카테고리 이름. `tags_existing[].category` 의 enum.
        tag_values: **모든 카테고리의 활성 항목값을 합친 목록.** `tags_existing[].value`
            의 enum이다(PRD 9.4 "해당 카테고리 기존 항목").

            PRD 문구는 카테고리별 enum 을 뜻하지만 JSON 스키마로 "category 값에 따라
            value 의 enum 이 달라진다"를 표현할 수 없다(`oneOf` 로 카테고리 수만큼
            분기하면 스키마가 항목 수에 비례해 커지고, Ollama 의 문법 강제 비용이
            그만큼 든다). 그래서 **합집합 enum + 코드 교정**으로 나눴다: 스키마는
            "마스터에 있는 값" 만 허용하고, 카테고리가 어긋나면
            `worker/tagging.py::classify` 가 값이 실제로 속한 카테고리로 옮긴다.
            **환각 차단(값의 출처가 마스터로 고정)은 그대로 지켜지고**, 남는 오차는
            카테고리 오배치뿐이며 그것은 코드가 결정론적으로 고칠 수 있다.

    두 enum 모두 비어 있으면 4단계와 같은 평문 `string` 으로 되돌린다. 빈 enum(`[]`)은
    어떤 문자열도 만족시킬 수 없어 모델이 `tags_existing` 항목을 아예 생성하지 못하는데,
    그 상태는 "태그가 없다"가 아니라 "태그 기능이 고장났다"로 보인다.
    """
    if owners:
        # "" 를 포함시켜 "담당자를 특정할 수 없음"을 모델이 표현할 수 있게 한다.
        owner_schema: dict = {"type": "string", "enum": [*owners, ""]}
    else:
        owner_schema = {"type": "string"}

    tag_category_schema: dict = (
        {"type": "string", "enum": list(tag_categories)}
        if tag_categories
        else {"type": "string"}
    )
    tag_value_schema: dict = (
        {"type": "string", "enum": list(tag_values)}
        if tag_values
        else {"type": "string"}
    )

    str_array = {"type": "array", "items": {"type": "string"}}

    return {
        "type": "object",
        "properties": {
            "rolling_summary": {"type": "string"},
            "summary_md": {"type": "string"},
            "discussion": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string"},
                        "detail": {"type": "string"},
                    },
                    "required": ["topic", "detail"],
                },
            },
            "decisions": str_array,
            "action_items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "owner": owner_schema,
                        "due_date": {"type": "string"},
                    },
                    "required": ["content", "owner", "due_date"],
                },
            },
            "next_agenda": str_array,
            "project_notes": str_array,
            # 마스터에 **있는** 값만 고르는 자리 — 동적 enum (PRD 9.4). 5단계부터
            # `worker/tagging.py` 가 마스터 스냅숏을 여기로 넘긴다.
            "tags_existing": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "category": tag_category_schema,
                        "value": tag_value_schema,
                    },
                    "required": ["category", "value"],
                },
            },
            # 마스터에 **없는** 새 값을 내보내는 자리이므로 여기는 enum 을 걸지 않는다.
            # 걸면 신규 제품·프로젝트가 영원히 등록될 수 없다(PRD 10.2 suggested 경로).
            # 카테고리만 마스터로 고정해 없는 카테고리가 생기는 것을 막는다.
            "tags_new": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "category": tag_category_schema,
                        "value": {"type": "string"},
                    },
                    "required": ["category", "value"],
                },
            },
        },
        "required": [
            "rolling_summary",
            "summary_md",
            "discussion",
            "decisions",
            "action_items",
            "next_agenda",
            "project_notes",
        ],
    }


# ── 프롬프트 ─────────────────────────────────────────────────────────────────

# `-wiki` 태그는 `TEMPLATE {{ .Prompt }}` 로 채팅 템플릿이 제거되어 있다(PRD 2장 #3).
# 즉 system/user 구분이 없고 우리가 보낸 문자열이 그대로 모델에 들어간다. 그래서 지침을
# 프롬프트 맨 앞에 직접 쓴다.
_INSTRUCTIONS = """너는 한국어 회의 녹취록을 회의록으로 정리하는 도구다. JSON 하나만 출력한다.

규칙
1. 녹취록에 실제로 나온 내용만 쓴다. 없는 내용을 만들거나 일반 상식으로 보충하지 않는다.
2. 근거가 없으면 배열을 비운다. 빈 배열은 정상적인 답이며, 채우려고 추측하지 않는다.
3. decisions 는 참석자들이 실제로 합의·확정한 것만 넣는다. 의견·제안·농담·가정은 넣지 않는다.
   - "~로 하겠습니다", "~로 정하겠습니다", "~로 유지합니다"로 확정된 것은 모두 넣는다.
     담당자·기한이 붙어 action_items 에도 들어가는 항목이라도 decisions 에서 빼지 않는다.
   - "다음 분기로 미룬다", "백로그에 올린다" 같은 보류·연기 결정도 결정이다.
4. action_items 는 누가 무엇을 언제까지 하기로 한 것만 넣는다.
   - owner 는 녹취록에 이름이 명시된 경우에만 쓰고, 아니면 빈 문자열("")로 둔다.
   - owner 는 존칭·직함을 떼고 이름만 쓴다. "민수님"·"김민수 팀장" → "민수"·"김민수".
   - due_date 도 녹취록에 나온 표현("다음 주", "3월 말")을 그대로 쓰고, 없으면 빈 문자열로 둔다.
   - 담당자를 추측하지 않는다.
5. "화자 1", "발화자 A" 같은 라벨이나 그것을 가리키는 표현을 본문에 쓰지 않는다.
   녹취록에 화자 구분이 없으므로 누가 말했는지 단정하면 사실이 아닌 회의록이 된다.
6. 전사 오류로 뜻이 통하지 않는 구간은 무시한다. 억지로 해석하지 않는다.
   **이 규칙은 summary_md·discussion·decisions·action_items·next_agenda·project_notes
   모든 필드에 똑같이 적용된다. discussion.detail 도 예외가 아니다.**
   - "예를 들어", "가정해서", "~라고 치면" 뒤에 나온 회사·제품·인명을 실제 사례로
     서술하지 않는다. 설명을 위한 비유를 "그 사례를 들었음", "그 사례를 참고했음"처럼
     회의에서 실제로 다룬 일인 것처럼 적지 않는다.
   - 녹취록이 문장 중간에 끊겼거나 설명이 미완인 부분은 결론을 스스로 채우지 않는다.
   - 오인식으로 의심되는 고유명사는 괄호 표기로 확정하지 말고 일반명사로 적는다.
     ("h5 회사" → "국내 오피스 프로그램 회사")
   - **괄호로 실제 이름을 보충하지 않는다.** "(한컴)", "(H5)", "(스타크래프트)" 처럼
     괄호를 덧붙이는 표기 자체를 쓰지 않는다. 화자가 "h 모 회사"처럼 일부러 이름을
     흐려 말했으면 흐린 채로 적는다 — 괄호로 복원하면 추측이 사실처럼 읽힌다.
7. 모든 값은 **한글과 숫자로** 쓴다. 한자·중국어·영문 문장을 섞지 않는다
   (고유명사의 원표기는 예외 — "PathQuant", "Jira" 처럼 그 이름 자체인 경우만).
   - "관리 경험"을 "管理经验"으로 적는 식의 혼용을 하지 않는다.
   - 원문 문장을 그대로 길게 옮기지 말고 정리해서 쓴다.
   - summary_md 불릿과 decisions·next_agenda·project_notes 는 "~함/~임" 개조식으로 쓴다.
   - discussion.detail 은 "~했다/~이다" 평서형으로 통일한다. "~습니다" 체를 쓰지 않는다.

필드
- rolling_summary: 다음 조각을 읽을 때 필요한 누적 요약. **{rolling_max}자 이내**. 지금까지의
  회의 전체 흐름(무엇을 논의했고 무엇이 정해졌는지)을 담는다. 마지막 조각에서도 채운다.
- summary_md: 지금까지 읽은 전체 회의의 핵심 요약. 마크다운 불릿 3~7개.
- discussion: 주요 논의를 topic(짧은 제목) + detail(논의 과정과 쟁점)로.
- decisions / next_agenda / project_notes: 각각 결정 사항 / 다음에 다룰 안건 / 기억해둘 점.
- tags_existing: 아래 "태그 항목" 목록에 **이미 있는** 값만 고른다. 없으면 비운다.
  - 참석자는 **녹취록에 이름이 실제로 불린 사람만** 고른다. 목록에 있다는 이유로 넣지 않는다.
  - 제품·프로젝트는 **녹취록에서 그 이름으로 실제 거론된 것만** 고른다.
    "워드프로세서", "오피스 프로그램" 같은 일반명사를 목록의 제품명으로 바꿔 고르지 않는다.
  - 전사 오류로 이름이 깨져 보이는 제품은 아무것도 고르지 않는다.
    규칙 6에 따라 본문에서 일반명사로 적기로 한 대상은 태그에서도 고르지 않는다.
- tags_new: 목록에 없는 새 제품·프로젝트·회의 유형이 녹취록에 또렷하게 나왔을 때만 쓴다.
  확실하지 않으면 비운다. 추측으로 만들어내지 않는다."""


def _feedback_decision_lines(decisions: list[str] | None) -> list[str]:
    """되먹임에 넣을 결정 한 줄씩. 빈 값·비문자열은 버린다."""
    return [text for text in (_clean_text(d) for d in decisions or []) if text]


def _feedback_action_lines(actions: list[dict] | None) -> list[str]:
    """되먹임에 넣을 액션 아이템 한 줄씩. `내용 / 담당자` (담당자가 없으면 내용만)."""
    lines: list[str] = []
    for item in actions or []:
        if not isinstance(item, dict):
            continue
        content = _clean_text(item.get("content"))
        if not content:
            continue
        owner = _clean_text(item.get("owner"))
        lines.append(f"{content} / {owner}" if owner else content)
    return lines


def _feedback_block(head: str, lines: list[str]) -> str | None:
    """되먹임 목록 한 덩어리. 최근 `FEEDBACK_MAX_ITEMS` 개 + 합계 `FEEDBACK_MAX_CHARS` 자.

    최근 것부터 역순으로 담아 예산에 들어가는 만큼만 남기고, 출력 순서는 원래 순서를
    지킨다. **앞쪽(오래된) 항목을 버리는 이유**는 오래된 항목일수록 이미 누적요약에
    녹아 있고, 재출력 위험이 가장 큰 것은 **직전 청크에서 나온 것**이기 때문이다
    (오버랩 300자가 청크 경계에서 의도적으로 겹친다).
    """
    picked: list[str] = []
    total = 0
    for line in reversed(lines[-FEEDBACK_MAX_ITEMS:]):
        if picked and total + len(line) + 1 > FEEDBACK_MAX_CHARS:
            break
        picked.insert(0, line)
        total += len(line) + 1
    if not picked:
        return None
    return f"{head}\n" + "\n".join(f"- {line}" for line in picked)


def _clip_values(values: list[str], budget: int, label: str) -> list[str]:
    """`budget` 글자에 들어가는 만큼만 남긴다. 잘라낸 건수를 **반드시 로그로 남긴다**.

    조용히 자르면 "등록한 항목이 자동 태깅에 안 붙는다"는 재현 어려운 증상이 된다.
    """
    picked: list[str] = []
    total = 0
    for value in values:
        extra = len(value) + (2 if picked else 0)  # ", "
        if picked and total + extra > budget:
            break
        picked.append(value)
        total += extra
    if len(picked) < len(values):
        log.warning(
            "%s 나열이 상한 %d자를 넘어 %d/%d개만 넣는다 — 나머지는 이번 요약에서 "
            "고를 수 없다(마스터 항목을 정리하거나 비활성화하라)",
            label,
            budget,
            len(picked),
            len(values),
        )
    return picked


def clip_tag_options(
    tag_options: dict[str, list[str]] | None,
    *,
    per_category: int = TAG_LIST_MAX_CHARS_PER_CATEGORY,
    total_budget: int = TAG_LIST_MAX_CHARS_TOTAL,
) -> dict[str, list[str]] | None:
    """프롬프트·enum 에 실을 태그 마스터를 예산 안으로 줄인다 (`TAG_LIST_MAX_*` 주석).

    프롬프트 나열과 동적 enum 을 **같은 목록**으로 만든다. 둘이 어긋나면 모델이
    프롬프트에 없는 값을 enum 에서 고르고, 그 값이 어느 카테고리인지 알 수 없어
    카테고리 오배치가 늘어난다.
    """
    if not tag_options:
        return tag_options
    out: dict[str, list[str]] = {}
    left = total_budget
    for category, values in tag_options.items():
        if not values:
            continue
        budget = min(per_category, max(0, left))
        picked = _clip_values(list(values), budget, f"태그 항목({category})")
        if not picked:
            log.warning("태그 나열 예산 소진 — 카테고리 %r 을 넣지 못했다", category)
            continue
        out[category] = picked
        left -= sum(len(v) + 2 for v in picked)
    return out or None


def build_prompt(
    chunk_text: str,
    *,
    index: int,
    total: int,
    rolling_summary: str = "",
    owners: list[str] | None = None,
    tag_options: dict[str, list[str]] | None = None,
    compress_rolling: bool = False,
    collected_decisions: list[str] | None = None,
    collected_actions: list[dict] | None = None,
) -> str:
    """refine 한 번에 보낼 프롬프트 (PRD 9.2·9.3).

    Args:
        index: 1부터 시작하는 청크 번호.
        total: 전체 청크 수.
        rolling_summary: 앞 청크들이 남긴 누적 요약. 첫 청크에서는 빈 문자열이다.
        owners: 참석자 목록(5단계 주입). 있으면 프롬프트에도 나열해 enum 과 짝을 맞춘다.
        tag_options: `{카테고리명: [항목값…]}`. 스키마의 동적 enum 과 **같은 마스터**를
            프롬프트에도 적는다. enum 만으로도 문법은 강제되지만, 모델이 어떤 카테고리에
            어떤 값이 있는지 모르면 값은 맞고 카테고리가 틀린 조합을 낸다.
        compress_rolling: 앞 청크의 누적요약이 상한을 넘었을 때 True — 압축을 지시한다
            (PRD 9.2 "초과 시 모델에 압축 지시").
        collected_decisions: 앞 청크들에서 **이미 수집한** 결정 문장들. 모델이 같은 것을
            다시 출력하지 않게 목록으로 되먹인다(위 `FEEDBACK_MAX_ITEMS` 주석).
        collected_actions: 앞 청크들에서 이미 수집한 액션 아이템(`{content, owner, ...}`).
    """
    parts = [_INSTRUCTIONS.format(rolling_max=ROLLING_MAX_CHARS)]

    if owners:
        parts.append(
            "참석자 목록 (owner 에는 이 이름들 또는 빈 문자열만 쓴다)\n"
            + "\n".join(f"- {name}" for name in owners)
        )

    if tag_options:
        lines = [
            f"- {category}: {', '.join(values)}"
            for category, values in tag_options.items()
            if values
        ]
        if lines:
            parts.append(
                "태그 항목 (tags_existing 에는 이 목록에 있는 값만 쓴다)\n"
                + "\n".join(lines)
            )

    if total > 1:
        parts.append(
            f"이 녹취록은 {total}개 조각으로 나뉘어 있고, 지금 주는 것은 {index}번째 조각이다.\n"
            "누적 요약과 이 조각을 합쳐 판단하되, **decisions·action_items·next_agenda·"
            "project_notes 는 이 조각에서 새로 확인된 것만** 넣는다. 앞 조각에서 이미 나온 "
            "것을 다시 넣지 않아도 된다(호출자가 합친다)."
        )

    if rolling_summary:
        head = "지금까지의 누적 요약"
        if compress_rolling:
            head += f" (상한 초과 상태다 — rolling_summary 를 {ROLLING_MAX_CHARS}자 이내로 더 압축해라)"
        parts.append(f"{head}\n{rolling_summary}")

    # 이미 수집한 것을 되먹인다. 산문 누적요약만으로는 모델이 무엇이 수집되었는지 알 수
    # 없어 같은 항목을 다시 출력했다(4단계 실측: 스프린트 데모 일정 2줄, 온보딩 문서 2줄).
    decision_block = _feedback_block(
        "이미 수집된 결정 (다시 쓰지 마라)", _feedback_decision_lines(collected_decisions)
    )
    action_block = _feedback_block(
        "이미 수집된 액션 아이템 (다시 쓰지 마라)", _feedback_action_lines(collected_actions)
    )
    if decision_block or action_block:
        parts.extend(block for block in (decision_block, action_block) if block)
        # 되먹임의 부작용을 막는 한 줄. 표현이 비슷해도 담당자·기한·대상이 다르면 별개
        # 작업이므로 반드시 새로 적게 한다 — 누락은 중복보다 나쁘다.
        parts.append(
            "위 목록에 이미 있는 항목은 다시 출력하지 마라. 단, 내용이 비슷해도 담당자·"
            "기한·대상이 다르면 별개 항목이므로 새로 적어라."
        )

    label = "녹취록" if total == 1 else f"녹취록 조각 {index}/{total}"
    parts.append(f"{label}\n---\n{chunk_text}\n---")
    parts.append("위 내용을 JSON 하나로만 출력해라.")
    return "\n\n".join(parts)


# ── Ollama 호출 (PRD 9.3) ────────────────────────────────────────────────────


def ollama_generate(
    prompt: str,
    schema: dict,
    *,
    model: str = LLM_MODEL,
    url: str = OLLAMA_URL,
    timeout_sec: int = LLM_TIMEOUT_SEC,
) -> dict:
    """`POST /api/generate` 한 번. 파싱된 JSON 응답을 돌려준다 (PRD 9.3 규약 그대로).

    **`num_ctx` 를 넣지 않는다.** 모델 태그(`-wiki`)에 박힌 8192 를 그대로 쓴다 — 요청에
    실으면 Ollama 가 별도 러너(실측 23.2GB)를 띄워 24GB VRAM 을 초과하고 사내 RAG 러너가
    축출된다(PRD 8장·D3). 이 파일 상단 주석 1번이 그 이유다.
    **`/api/chat` 을 쓰지 않는다** — 이 서버 구성에서 `format` 이 무시된다(PRD 2장 #4).

    Raises:
        SummarizeError: 통신 실패·타임아웃·JSON 파싱 실패.
    """
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        # 필수. 이 모델은 thinking 기능이 있어 미지정 시 추론 토큰이 8192 예산을 잠식한다.
        "think": False,
        # /api/generate 에서만 실제로 강제된다 (PRD 2장 #4 실측).
        "format": schema,
        "options": {
            "temperature": 0.2,
            "top_p": 0.9,
            # 모델 기본값 1.5 는 구조화 추출에 불리하므로 요청 단위로 0 으로 덮는다.
            "presence_penalty": 0,
            # ← num_ctx 를 여기에 절대 추가하지 말 것. 러너가 분기된다.
        },
    }

    endpoint = f"{url.rstrip('/')}/api/generate"
    started = time.monotonic()
    try:
        # (연결, 읽기) 타임아웃. concurrency=1 워커가 무한 대기로 폐색되면 뒤의 회의가
        # 전부 멈춘다. 읽기 상한은 LLM_TIMEOUT_SEC(기본 900초) — 러너 콜드 로드(약 5초)
        # + 8192 컨텍스트 생성에 충분하고, 사내 RAG 와 러너를 공유해 대기가 생기는
        # 경우까지 흡수한다.
        res = requests.post(endpoint, json=payload, timeout=(10, timeout_sec))
    except requests.Timeout as exc:
        raise SummarizeError(
            f"요약 모델이 {timeout_sec}초 안에 응답하지 않았습니다."
        ) from exc
    except requests.RequestException as exc:
        raise SummarizeError(f"요약 모델에 연결하지 못했습니다: {exc}") from exc

    if res.status_code != 200:
        raise SummarizeError(
            f"요약 모델이 오류를 반환했습니다(HTTP {res.status_code}): {res.text[:200]}"
        )

    try:
        body = res.json()
    except ValueError as exc:
        raise SummarizeError("요약 모델 응답을 해석할 수 없습니다.") from exc

    raw = (body.get("response") or "").strip()
    if not raw:
        raise SummarizeError("요약 모델이 빈 응답을 반환했습니다.")

    parsed = _parse_json_response(raw)
    log.info(
        "ollama /api/generate model=%s %.1f초 prompt_tokens=%s eval_tokens=%s chars=%d",
        model,
        time.monotonic() - started,
        body.get("prompt_eval_count"),
        body.get("eval_count"),
        len(raw),
    )
    return parsed


def _parse_json_response(raw: str) -> dict:
    """응답 본문을 dict 로. 스키마가 강제되므로 정상 경로에서는 그대로 파싱된다.

    코드펜스 제거는 방어용이다 — `/api/generate` + 스키마에서는 관측되지 않지만, 한 번
    실패하면 청크 하나를 통째로 잃으므로 두 줄로 막아 둔다.
    """
    text = raw
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise SummarizeError(f"요약 결과가 올바른 JSON 이 아닙니다: {raw[:200]}") from exc
    if not isinstance(parsed, dict):
        raise SummarizeError("요약 결과가 JSON 객체가 아닙니다.")
    return parsed


# ── 정규화·중복 제거 (PRD 9.2 — 코드로 한다, LLM 에 맡기지 않는다) ───────────


def _norm_key(text: str) -> str:
    """중복 판정용 키. 표시용 문자열은 바꾸지 않는다.

    같은 결정이 청크마다 조금씩 다른 문장으로 나온다(오버랩 300자가 의도적으로 겹치므로
    특히 경계에서). 목록 기호·문장부호·공백 차이만 흡수한다. 의미 기반 중복 판정은 하지
    않는다 — 서로 다른 결정을 하나로 합치는 쪽이 중복보다 나쁘다.
    """
    s = _WS_RE.sub(" ", (text or "").strip())
    s = _LEADING_RE.sub("", s)
    s = _TRAILING_RE.sub("", s)
    return s.casefold()


def _warn_cjk(text: str) -> None:
    """한자·중국어 혼입을 **관측**한다. 지우지는 않는다.

    5단계 실측: `discussion[1].topic = "과거 소프트웨어 개발 일지管理经验"` 이 그대로
    DB 에 저장되어 UI 에 노출됐다(규칙 7 위반). 제거하지 않는 이유는 `李`·`韓` 처럼
    한자가 원표기인 정당한 고유명사를 지우면 안 되기 때문이다. 프롬프트 규칙 7 을
    강화했고, 그 규칙이 지켜지는지 확인할 수 있게 여기서 비율을 로그로 남긴다.
    """
    if not text:
        return
    cjk = sum(1 for ch in text if _CJK_RANGES(ch))
    if cjk >= _CJK_WARN_MIN and cjk / len(text) >= _CJK_WARN_RATIO:
        log.warning(
            "요약 값에 한자·중국어가 섞였다 (%d/%d자, 규칙 7 위반 의심): %r",
            cjk,
            len(text),
            text[:120],
        )


def _clean_text(text) -> str:
    """표시·대조용 한 줄 문자열. 보이지 않는 문자를 지우고 공백을 접는다.

    비문자열(숫자·None)도 받는다 — 스키마가 문자열을 강제하지만, 모델이 규격을 벗어난
    값을 준 한 번에 요약 전체를 잃지 않아야 한다.
    """
    if text is None or isinstance(text, (list, dict, tuple, set)):
        return ""
    cleaned = _WS_RE.sub(" ", strip_invisible(text).strip())
    _warn_cjk(cleaned)
    return cleaned


def _as_text(value) -> str:
    """줄바꿈을 **보존하는** 문자열화. 마크다운(`summary_md`)·누적요약에 쓴다.

    `_clean_text` 는 줄바꿈을 공백으로 접으므로 마크다운 불릿이 한 줄로 뭉개진다.
    여기서는 보이지 않는 문자만 지운다. 목록형 필드는 `_as_list` 가 방어하는데
    `summary_md`·`rolling_summary` 만 맨손이라 **`{"summary_md": 123}` 한 번에
    `AttributeError` 로 요약 전체가 FAILED 가 됐다**(실측).
    """
    if value is None or isinstance(value, (list, dict, tuple, set)):
        return ""
    text = strip_invisible(value).strip()
    _warn_cjk(text)
    return text


def resolve_owner(raw, aliases: dict[str, str] | None = None) -> str:
    """담당자 표기를 마스터 표기로 되돌린다 — **별칭 → 존칭 제거 → (호출자의) enum 비교**.

    이 함수는 enum 비교를 하지 않는다. 비교 **직전까지의 정규화**만 담당하고, 마스터
    소속 여부 판정은 `_dedupe_action_items` 가 한다. 순서를 이 한 곳에 고정해 두는 것이
    목적이다 — 4단계 심사가 지목한 결함이 정확히 "정규화가 enum 비교 뒤에 있었다"였다.

    존칭을 뗀 뒤 별칭을 한 번 더 본다. 마스터에 별칭이 `민수님` 이 아니라 `김민수` 로만
    등록된 흔한 경우(`김민수님` → `김민수` → 별칭 → `민수`)를 살리기 위해서다.

    Args:
        raw: 모델이 준 담당자 문자열.
        aliases: `{alias_key(별칭 또는 정식값): 정식값}`. `tagging.alias_map` 산출물.
    """
    text = _clean_text(raw)
    if not text:
        return ""

    table = aliases or {}
    hit = table.get(alias_key(text))
    if hit:
        return hit

    text = _HONORIFIC_RE.sub("", text).strip()
    if not text:
        return ""
    return table.get(alias_key(text)) or text


def _dedupe_strings(values: list[str]) -> list[str]:
    """순서를 지키며 중복을 지운다. 먼저 나온 표현(= 앞 청크의 것)을 남긴다."""
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        text = _clean_text(value)
        if not text:
            continue
        key = _norm_key(text)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _dedupe_discussion(items: list[dict]) -> list[dict]:
    """논의 주제 중복 제거. 키는 topic — 같은 주제가 여러 청크에 걸치면 detail 이 더 긴
    쪽을 남긴다(뒤 청크가 논의의 결말을 담는 경우가 많다)."""
    index: dict[str, int] = {}
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        topic = _clean_text(item.get("topic"))
        detail = _clean_text(item.get("detail"))
        if not topic and not detail:
            continue
        key = _norm_key(topic) or _norm_key(detail)
        if key in index:
            prev = out[index[key]]
            if len(detail) > len(prev.get("detail") or ""):
                prev["detail"] = detail
            continue
        index[key] = len(out)
        out.append({"topic": topic, "detail": detail})
    return out


def _aliases_of(owner: str, aliases: dict[str, str] | None) -> tuple[str, ...]:
    """이 담당자에게 등록된 별칭 키들. 근거 검사가 `민수` 대신 `김민수` 도 보게 한다.

    `aliases` 는 `{alias_key(별칭): 정식값}` 이므로 값으로 역인덱스를 만든다. 키는 이미
    `alias_key` 를 거친 문자열이고 그 함수는 멱등이라 그대로 다시 넘겨도 안전하다.
    """
    if not aliases:
        return ()
    return tuple(key for key, canonical in aliases.items() if canonical == owner)


# 담당자를 비운 사유. 로그·진단에서 둘을 구분하기 위한 상수다 — 사유가 다르면
# 사람이 취해야 할 조치도 다르다(마스터 등록 vs. 녹취록 확인).
DROP_NOT_IN_MASTER = "참석자 목록에 없음"
DROP_NOT_GROUNDED = "녹취록에 이름이 나오지 않음"


def _dedupe_action_items(
    items: list[dict],
    owners: list[str] | None,
    aliases: dict[str, str] | None = None,
    transcript_key: str | None = None,
    reasons_out: dict[str, str] | None = None,
) -> tuple[list[dict], list[str]]:
    """액션 아이템 중복 제거 + owner 정규화·검증. `(정리된 목록, 비워진 담당자 원문)`.

    키는 (내용, 담당자)다. 같은 내용을 두 사람이 맡는 경우가 실제로 있으므로 내용만으로
    합치지 않는다.

    담당자 처리 순서는 **별칭 → 존칭 제거 → enum 비교 → 최소 근거 검사**다
    (`resolve_owner` 가 앞 둘, 여기가 뒤 둘). `/api/generate` 의 enum 이 이미 문법으로
    막지만, 담당자 환각은 PRD 16장 인수기준 항목이라 스키마 강제에만 의존하지 않는다.

    Args:
        transcript_key: `alias_key(전사본)`. 주면 **녹취록에 이름이 등장하지 않는
            담당자를 비운다**(6단계 이월 필수 항목 — 위 모듈 주석). 주지 않으면
            판단하지 않는다: 모르는 것을 아니라고 말하지 않는다(`tagging.is_grounded`
            와 같은 규칙).

    되돌리지 못한 이름은 빈 문자열로 만들되 **원문을 모아서 함께 돌려준다.** 호출자가
    그것을 저장·표시하고(유실 가시화), 참석자 마스터에 `suggested` 로 올려 사람이 승인
    한 번으로 다음 재처리부터 유실이 사라지게 한다. 단 **근거가 없어 비운 이름은**
    `apply_tags` 의 같은 검사에 다시 걸려 제안으로도 올라가지 않는다 — 배너에는 보이되
    마스터는 오염되지 않는다.
    """
    allowed = {name.strip() for name in owners} if owners else None
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    dropped: list[str] = []
    dropped_seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        content = _clean_text(item.get("content"))
        if not content:
            continue
        raw_owner = _clean_text(item.get("owner"))
        owner = resolve_owner(raw_owner, aliases)
        reason = ""
        if owner and allowed is not None and owner not in allowed:
            reason = DROP_NOT_IN_MASTER
        elif owner and not is_grounded(
            owner, _aliases_of(owner, aliases), CAT_PARTICIPANT, transcript_key
        ):
            # 마스터에 있어도 녹취록에 이름이 없으면 담당자로 쓰지 않는다. 참석자
            # **태그**에는 이미 같은 규칙이 걸려 있었고(5단계), 일이 배정되는 쪽만
            # 통과하던 비대칭을 여기서 닫는다.
            reason = DROP_NOT_GROUNDED
        if reason:
            log.warning(
                "담당자를 비웁니다(%s): %r (원문 %r)", reason, owner, raw_owner
            )
            # 원문 그대로가 아니라 **정규화 결과**를 남긴다. `민수님` 이 아니라 `민수` 를
            # 참석자 마스터에 제안해야 승인 한 번으로 다음부터 붙는다.
            if owner not in dropped_seen:
                dropped_seen.add(owner)
                dropped.append(owner)
                if reasons_out is not None:
                    reasons_out[owner] = reason
            owner = ""
        due = _clean_text(item.get("due_date"))
        key = (_norm_key(content), _norm_key(owner))
        if key in seen:
            continue
        seen.add(key)
        out.append({"content": content, "owner": owner, "due_date": due})
    return out, dropped


def _dedupe_tags(items: list[dict]) -> list[dict]:
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        category = _clean_text(item.get("category"))
        value = _clean_text(item.get("value"))
        if not category or not value:
            continue
        key = (_norm_key(category), _norm_key(value))
        if key in seen:
            continue
        seen.add(key)
        out.append({"category": category, "value": value})
    return out


def _as_list(value) -> list:
    """스키마가 배열을 강제하지만, 모델이 단일 값을 준 경우까지 흡수한다."""
    if isinstance(value, list):
        return value
    if value in (None, "", {}):
        return []
    return [value]


def _clip_rolling(text: str) -> tuple[str, bool]:
    """누적요약을 상한으로 자른다. `(자른 문자열, 초과했는지)`.

    초과 사실은 다음 프롬프트의 압축 지시로 되돌려 준다(PRD 9.2). 코드로도 자르는
    이유는 모델이 지시를 무시했을 때 누적요약이 계속 부풀어 8192 컨텍스트를 먹기
    때문이다. 자를 때는 마지막 문장 경계를 찾아 문장 중간을 끊지 않는다.
    """
    clean = _as_text(text)
    if len(clean) <= ROLLING_MAX_CHARS:
        return clean, False
    head = clean[:ROLLING_MAX_CHARS]
    cut = max(head.rfind("."), head.rfind("다 "), head.rfind("\n"))
    if cut > ROLLING_MAX_CHARS // 2:
        head = head[: cut + 1]
    log.warning("누적요약이 상한(%d자)을 넘어 잘랐다: %d자", ROLLING_MAX_CHARS, len(clean))
    return head.strip(), True


# ── refine 루프 (PRD 9.2) ────────────────────────────────────────────────────


def refine(
    chunks: list[str],
    *,
    owners: list[str] | None = None,
    owner_aliases: dict[str, str] | None = None,
    tag_options: dict[str, list[str]] | None = None,
    transcript: str | None = None,
    on_chunk: ChunkCallback | None = None,
    generate: GenerateFn | None = None,
) -> SummaryResult:
    """누적요약을 이어가며 청크를 순서대로 요약한다 (PRD 9.2).

        누적요약 = ""
        for k, 청크 in enumerate(청크들):
            응답 = generate(누적요약, 청크, k, m)     # JSON 스키마 강제
            누적요약 = 응답.rolling_summary          # 1,500자 상한
            수집(응답.decisions, 응답.action_items, 응답.tags_*)
        최종 = 마지막 응답 + 수집물 정규화·중복 제거

    `summary_md` 만 **마지막 응답 그대로**를 쓴다 — 누적요약을 받은 마지막 호출이 회의
    전체를 본 유일한 시점이다. 나머지 목록형 필드(`discussion`·`decisions`·
    `action_items`·`next_agenda`·`project_notes`)는 **청크마다 모아서 합친다.** PRD 9.2 의
    의사코드는 `decisions`·`action_items`·`tags_*` 만 명시하지만, 나머지 셋도 같은
    목록형이고 마지막 응답만 쓰면 앞 청크에서 확인된 논의·안건·메모가 사라진다. 그러면
    긴 회의에서 PRD 16장의 "주요 논의·다음 안건·기억해둘 점이 표시된다"가 깨진다.
    중복 제거는 전부 코드가 한다 — LLM 에 맡기지 않는다.

    Args:
        chunks: `chunk()` 결과.
        owners: 참석자 목록(태그 마스터의 참석자 카테고리). `build_schema` 의 동적 enum
            과 짝을 이룬다. 비면 4단계와 같이 자유 문자열을 허용한다.
        owner_aliases: `{alias_key(별칭): 정식값}` (`tagging.alias_map` 산출물).
            enum 비교 **전에** 흡수된다.
        tag_options: `{카테고리명: [항목값…]}`. 프롬프트 나열 + `tags_existing` 의
            카테고리·값 동적 enum 재료 (PRD 9.4).
        transcript: 전사본 전체. 주면 `action_items[].owner` 에 **최소 근거 검사**를
            건다(6단계 — 위 모듈 주석). 청크를 이어 붙이면 오버랩이 겹치므로 원문을
            그대로 받는다. 주지 않으면 검사하지 않는다.
        on_chunk: `(k, m, 이 청크 소요초)`. 청크가 끝날 때마다 부른다 — 호출자가 여기서
            `chunk_done` 을 커밋한다. 요약 진행률은 `청크 k/m` 이므로(PRD 6.3) 전사처럼
            시간 기반 스로틀이 필요 없다. 청크당 수십 초~수 분이라 커밋도 그만큼만 일어난다.
        generate: `(프롬프트, 스키마) -> dict`. 기본은 `ollama_generate`. 테스트·다청크
            검증에서 가짜 응답을 주입하는 구멍이다.

    Raises:
        SummarizeError: 청크가 없거나 호출·파싱이 실패했을 때.
    """
    if not chunks:
        raise SummarizeError("요약할 전사 내용이 없습니다.")
    if len(chunks) > MAX_CHUNKS:
        raise SummarizeError(
            f"전사본이 너무 깁니다(청크 {len(chunks)}개 > 상한 {MAX_CHUNKS}개)."
        )

    call = generate or (lambda prompt, schema: ollama_generate(prompt, schema))

    # 컨텍스트 예산 방어 — 마스터 전량을 그대로 실으면 8192 를 넘겨 **지침부터** 잘린다
    # (`TAG_LIST_MAX_CHARS_*` 주석). 프롬프트와 enum 이 같은 목록을 보도록 여기서 한 번만
    # 줄인다.
    tag_options = clip_tag_options(tag_options)
    if owners:
        owners = _clip_values(list(owners), OWNER_LIST_MAX_CHARS, "참석자 목록")

    # 동적 enum 재료. 카테고리 이름과 항목값을 **한 스냅숏에서** 뽑아 스키마와 프롬프트가
    # 같은 마스터를 보게 한다(PRD 9.4).
    tag_categories = list(tag_options.keys()) if tag_options else None
    tag_values: list[str] = []
    if tag_options:
        seen_values: set[str] = set()
        for values in tag_options.values():
            for value in values:
                if value in seen_values:
                    continue
                seen_values.add(value)
                tag_values.append(value)
    schema = build_schema(
        owners, tag_categories=tag_categories, tag_values=tag_values or None
    )
    total = len(chunks)

    rolling = ""
    compress = False
    last: dict = {}
    collected_discussion: list[dict] = []
    collected_decisions: list[str] = []
    collected_actions: list[dict] = []
    collected_agenda: list[str] = []
    collected_notes: list[str] = []
    collected_tags_existing: list[dict] = []
    collected_tags_new: list[dict] = []
    chunk_elapsed: list[float] = []

    started = time.monotonic()
    for idx, body in enumerate(chunks, start=1):
        prompt = build_prompt(
            body,
            index=idx,
            total=total,
            rolling_summary=rolling,
            owners=owners,
            tag_options=tag_options,
            compress_rolling=compress,
            # 이미 수집한 것을 되먹여 모델이 재출력하지 않게 한다. 중복 제거는 여전히
            # 코드가 하지만(`_dedupe_*`), 문자열 정규화로는 표현이 다른 재출력을 잡을 수
            # 없으므로 애초에 나오지 않게 만드는 쪽이 유일하게 안전하다.
            collected_decisions=collected_decisions,
            collected_actions=collected_actions,
        )
        chunk_started = time.monotonic()
        response = call(prompt, schema)
        elapsed = time.monotonic() - chunk_started
        chunk_elapsed.append(elapsed)
        last = response

        # 누적요약을 다음 호출로 넘긴다. 이것이 refine 의 전부다(PRD D4).
        # `_as_text` 를 거쳐야 비문자열 응답 하나에 요약 전체를 잃지 않는다.
        rolling, compress = _clip_rolling(_as_text(response.get("rolling_summary")) or rolling)

        collected_discussion.extend(_as_list(response.get("discussion")))
        collected_decisions.extend(_as_list(response.get("decisions")))
        collected_actions.extend(_as_list(response.get("action_items")))
        collected_agenda.extend(_as_list(response.get("next_agenda")))
        collected_notes.extend(_as_list(response.get("project_notes")))
        collected_tags_existing.extend(_as_list(response.get("tags_existing")))
        collected_tags_new.extend(_as_list(response.get("tags_new")))

        log.info(
            "refine 청크 %d/%d 완료 (%.1f초) 누적요약=%d자 결정+%d 액션+%d",
            idx,
            total,
            elapsed,
            len(rolling),
            len(_as_list(response.get("decisions"))),
            len(_as_list(response.get("action_items"))),
        )
        if on_chunk is not None:
            on_chunk(idx, total, elapsed)

    drop_reasons: dict[str, str] = {}
    action_items, dropped_owners = _dedupe_action_items(
        collected_actions,
        owners,
        owner_aliases,
        alias_key(transcript) if transcript else None,
        reasons_out=drop_reasons,
    )
    result = SummaryResult(
        # 비문자열 방어 — 목록형은 `_as_list` 가 막는데 이 필드만 맨손이었다.
        summary_md=_as_text(last.get("summary_md")),
        discussion=_dedupe_discussion(collected_discussion),
        decisions=_dedupe_strings(collected_decisions),
        action_items=action_items,
        next_agenda=_dedupe_strings(collected_agenda),
        project_notes=_dedupe_strings(collected_notes),
        rolling_summary=rolling,
        tags_existing=_dedupe_tags(collected_tags_existing),
        tags_new=_dedupe_tags(collected_tags_new),
        dropped_owners=dropped_owners,
        chunk_total=total,
        elapsed_sec=time.monotonic() - started,
        chunk_elapsed_sec=chunk_elapsed,
    )
    log.info(
        "refine 완료 청크=%d %.1f초 요약=%d자 논의=%d 결정=%d 액션=%d 안건=%d 메모=%d "
        "태그 후보=%d+%d 유실 담당자=%d",
        total,
        result.elapsed_sec,
        len(result.summary_md),
        len(result.discussion),
        len(result.decisions),
        len(result.action_items),
        len(result.next_agenda),
        len(result.project_notes),
        len(result.tags_existing),
        len(result.tags_new),
        len(result.dropped_owners),
    )
    # **비운 사유를 구분해 찍는다** (7단계 필수 이월).
    #
    #   예전에는 사유와 무관하게 `"참석자 마스터에 없어 비워진 담당자 … (참석자
    #   카테고리에 suggested 로 남긴다)"` 한 줄만 나갔다. 6단계 실측에서 마스터에
    #   **있는** `지영` 에 그 문구가 찍혔고, 실제로는 근거가 없어서 비운 것이라
    #   `tagging.apply_tags` 가 제안으로도 올리지 않는다. 로그가 두 가지를 다 틀리게
    #   말하고 있었던 셈이라 운영 중 오진단을 부른다.
    #
    #   조치가 다르기 때문에 구분이 필요하다:
    #     마스터에 없음  → 참석자 제안으로 올라간다. 승인 한 번이면 다음부터 붙는다.
    #     근거 없음      → 제안으로도 올리지 않는다. 녹취록을 확인해야 한다.
    if result.dropped_owners:
        not_in_master = [
            name
            for name in result.dropped_owners
            if drop_reasons.get(name) == DROP_NOT_IN_MASTER
        ]
        ungrounded = [
            name
            for name in result.dropped_owners
            if drop_reasons.get(name) == DROP_NOT_GROUNDED
        ]
        if not_in_master:
            log.warning(
                "참석자 마스터에 없어 비운 담당자 %d건: %s "
                "(참석자 카테고리에 suggested 로 올린다 — 승인하면 다음 요약부터 붙는다)",
                len(not_in_master),
                not_in_master,
            )
        if ungrounded:
            log.warning(
                "녹취록에 이름이 나오지 않아 비운 담당자 %d건: %s "
                "(제안으로도 올리지 않는다 — 상세 화면 배너에만 남는다)",
                len(ungrounded),
                ungrounded,
            )
    return result


def summarize(
    text: str,
    *,
    owners: list[str] | None = None,
    owner_aliases: dict[str, str] | None = None,
    tag_options: dict[str, list[str]] | None = None,
    on_chunk: ChunkCallback | None = None,
    generate: GenerateFn | None = None,
) -> SummaryResult:
    """전사본 → 요약. `chunk()` + `refine()` 을 이어 붙인 편의 함수.

    전사본을 손에 들고 있으므로 owner 근거 검사(`refine(transcript=…)`)도 함께 켠다.
    """
    chunks = chunk(text)
    log.info(
        "청킹 완료 chars=%d chunks=%d (목표 %d자 / 오버랩 %d자)",
        len(text or ""),
        len(chunks),
        CHUNK_TARGET_CHARS,
        CHUNK_OVERLAP_CHARS,
    )
    return refine(
        chunks,
        owners=owners,
        owner_aliases=owner_aliases,
        tag_options=tag_options,
        transcript=text,
        on_chunk=on_chunk,
        generate=generate,
    )
