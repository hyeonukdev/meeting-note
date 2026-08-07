"""자동 태깅 — 동적 enum 재료 생성 + confirmed/suggested 반영 (PRD 9.4·9.5·10.2).

**이 모듈은 Ollama 를 부르지 않는다.** 태그는 4단계에서 이미 요약 스키마 안에
`tags_existing`/`tags_new` 로 들어 있고, refine 이 청크마다 그것을 수집한다. 5단계가 하는
일은 (a) 그 스키마의 enum 을 요청 시점 마스터로 채우고, (b) 돌아온 값을 마스터와 대조해
저장하는 것뿐이다. **요약 LLM 호출 횟수는 4단계와 같다(청크당 1회).** 태깅 전용 호출을
따로 만들면 회의 1건당 GPU 왕복이 한 번 더 늘어나는데, 이 서버는 요약 1건만으로 GPU
전력이 상한(390W)에 붙는다 — 늘릴 이유가 없다.

모듈 구조는 다른 worker 모듈의 규칙을 따르되 한 가지가 다르다: PRD 14장이 이 파일에
"confirmed/suggested 반영"을 배정했으므로 **DB 를 쓰는 함수가 여기 있다.** 대신
`SessionLocal` 을 만들지 않고 세션을 인자로 받는다 — celery 없이도 부를 수 있고,
순수 함수부(`alias_map`·`resolve_option`·`classify`·`build_initial_prompt`)는 DB 없이
그대로 검증할 수 있다.

규칙 두 가지
────────────────────────────────────────────────────────────────────────────────
1. 정규화 순서:  별칭(aliases) 흡수  →  존칭 제거  →  enum(마스터) 비교
2. 최소 근거:    녹취록에 없는 값은 확정하지 않는다 (`DROP_IF_UNGROUNDED` 주석)

`tag_options.aliases` 는 PRD 11장이 이 목적으로 둔 컬럼이다. 순서를 뒤집으면 마스터가
`민수` 인데 모델이 `민수님` 을 준 순간 **담당자가 조용히 사라진다**(4단계 심사가 5단계
필수 이월로 못박은 결함). 담당자 쪽 구현은 `worker/summarize.py::resolve_owner` 에 있고
(그쪽이 enum 비교를 하는 자리라서), 이 모듈은 그 함수가 쓸 별칭 표를 만들어 넘긴다.
키 정규화 함수(`app.models.alias_key`)는 api·worker·요약이 **모두 같은 것 하나**를 쓴다 —
표를 만드는 쪽과 조회하는 쪽이 다른 정규화를 쓰면 표가 있는데도 조회가 빗나간다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import (
    CAT_MEETING_TYPE,
    CAT_PARTICIPANT,
    KIND_SINGLE,
    PROPER_NOUN_CATEGORIES,
    TAG_SOURCE_HUMAN,
    TAG_SOURCE_LLM,
    TAG_STATUS_CONFIRMED,
    TAG_STATUS_SUGGESTED,
    MeetingTag,
    TagCategory,
    TagOption,
    alias_key,
)

log = logging.getLogger("meetingnote.worker.tagging")

# 전사 `initial_prompt` 상한(글자). Whisper 의 initial_prompt 는 컨텍스트 앞부분을
# 차지하므로(모델 상한 224토큰) 길면 오히려 전사 품질을 해친다. 항목이 많아지면
# 앞에서부터 넣을 수 있는 만큼만 넣는다.
INITIAL_PROMPT_MAX_CHARS = 200

# ── 최소 근거 규칙 (카테고리 무관) ───────────────────────────────────────────
#
#   동적 enum 은 "마스터에 없는 값을 지어내는 것"을 막지만 "마스터에 있는 값을 근거
#   없이 고르는 것"은 막지 못한다. 5단계 실측이 두 번 그것을 보여 줬다.
#     (1) 참석자 마스터에 `민수·지영·준호` 를 등록하자 모델이 **이름이 한 번도 나오지
#         않은 녹취록에 지영·준호를 참석자로 붙였다**(전사본 등장 0회).
#     (2) 제품 마스터의 `워드` 가 `confirmed` 로 저장됐는데, 녹취록에서 "워드"의 유일한
#         등장은 `워드프레서스`("워드프로세서"의 전사 오류) 안이었다. **같은 실행이
#         요약 본문에서는 규칙 6을 지켜 그 회사를 "국내 오피스 프로그램 회사"로 썼다** —
#         모델 스스로 신뢰할 수 없다고 판단한 고유명사를, 태그 자리에서는 enum 이
#         제시했다는 이유로 확정한 것이다.
#
#   그래서 근거 확인을 **모든 카테고리**에 걸되, 근거가 없을 때의 처분을 둘로 나눈다.
#
#       근거 있음(값 또는 별칭이 녹취록에 등장) → confirmed
#       근거 없음 → 참석자 : 폐기
#                   그 외  : suggested (점선 + 승인/거절로 사람에게 노출)
#
#   **폐기 일변도로는 정답을 함께 잃는다.** 이 회의의 실제 제품 `한글과컴퓨터` 는 ASR 이
#   `"h 모 회사"`·`"그 h와 h와 이제 컴퓨터라는 그 회사"` 로 깨뜨려 어떤 근거 검사도
#   통과할 수 없다. 강등(suggested)은 오답을 확정에서 빼면서 정답을 사람 눈앞에 남긴다.
#
#   참석자만 폐기하는 이유: "누가 회의에 있었다"는 **사실 진술**이고, 틀리면 그 회의에
#   없던 사람에게 일이 배정된 회의록이 된다. 이름은 제안으로도 남길 가치가 없다.
DROP_IF_UNGROUNDED = (CAT_PARTICIPANT,)

# 근거 검사를 **느슨하게** 하는 카테고리. 한국어 이름은 짧아 조사·복합어에 섞여
# 들어가므로(`민수` ⊂ `김민수가`) 단순 포함이 오히려 덜 지운다.
LOOSE_MATCH_CATEGORIES = (CAT_PARTICIPANT,)

# 이 길이 이하의 값은 **더 긴 낱말의 일부로만 등장하면 근거로 보지 않는다**(엄격 검사).
#   `워드` ⊂ `워드프레서스`, `워드` ⊂ `키워드` 가 근거로 통과한 것이 위 (2) 의 직접
#   원인이다. 세 글자부터는 우연한 부분일치가 급격히 줄어 단순 포함으로 충분하다.
SHORT_VALUE_MAX_CHARS = 2

# 짧은 값 뒤에 붙어도 "그 낱말이 불렸다"로 인정할 한국어 조사·어미.
#   `워드가`·`워드를` 은 근거이고 `워드프레서스`·`키워드` 는 근거가 아니다. 이 구분을
#   형태소 분석 없이 하는 가장 값싼 방법이 조사 목록이다. 목록에 없는 조사가 있으면
#   근거를 놓칠 뿐(→ suggested 로 강등) 잘못 확정하지는 않는다 — 안전한 방향의 오차다.
_PARTICLES = (
    "이라고", "이라는", "으로", "에서", "에게", "한테", "부터", "까지", "보다", "처럼",
    "조차", "마저", "밖에", "이나", "이든", "이랑", "라고", "라는", "이다", "입니다",
    "은", "는", "이", "가", "을", "를", "에", "의", "도", "와", "과", "로", "만",
    "뿐", "랑", "나", "든", "야", "아", "여", "요",
)


# ── 마스터 스냅숏 (읽기 전용) ────────────────────────────────────────────────


@dataclass(frozen=True)
class OptionMaster:
    """활성 항목 1개."""

    id: int
    value: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class CategoryMaster:
    """활성 카테고리 1개 + 그 활성 항목들."""

    id: int
    name: str
    kind: str
    options: tuple[OptionMaster, ...] = ()

    @property
    def values(self) -> list[str]:
        return [opt.value for opt in self.options]


@dataclass
class TagMaster:
    """요청 시점의 태그 마스터 스냅숏.

    **활성(active) 카테고리·항목만 담는다.** 비활성 항목이 동적 enum 에 들어가면
    "더 이상 쓰지 않기로 한 값"을 모델이 계속 고른다.
    """

    categories: tuple[CategoryMaster, ...] = ()

    def category(self, name: str) -> CategoryMaster | None:
        key = alias_key(name)
        for cat in self.categories:
            if alias_key(cat.name) == key:
                return cat
        return None

    @property
    def category_names(self) -> list[str]:
        return [cat.name for cat in self.categories]

    @property
    def all_values(self) -> list[str]:
        """모든 카테고리의 항목값(중복 제거, 순서 유지) — `tags_existing.value` 의 enum."""
        seen: set[str] = set()
        out: list[str] = []
        for cat in self.categories:
            for opt in cat.options:
                if opt.value in seen:
                    continue
                seen.add(opt.value)
                out.append(opt.value)
        return out

    @property
    def owners(self) -> list[str]:
        """참석자 카테고리의 항목값 — `action_items[].owner` 의 동적 enum (PRD 9.4)."""
        cat = self.category(CAT_PARTICIPANT)
        return cat.values if cat else []

    @property
    def owner_aliases(self) -> dict[str, str]:
        """참석자 별칭 표 `{정규화 키: 정식값}`. `summarize.resolve_owner` 가 쓴다."""
        cat = self.category(CAT_PARTICIPANT)
        return alias_map(cat.options if cat else ())


def alias_map(options) -> dict[str, str]:
    """`{정규화 키: 정식값}`. 정식값 자신도 키에 넣어 조회를 한 번으로 끝낸다.

    같은 별칭이 두 항목에 등록되어 있으면 **먼저 등록된 쪽**을 남긴다(사전순 안정).
    별칭 충돌은 사람이 마스터를 잘못 만든 것이므로 조용히 덮지 않고 경고한다.
    """
    table: dict[str, str] = {}
    for opt in options:
        for raw in (opt.value, *(opt.aliases or ())):
            key = alias_key(raw)
            if not key:
                continue
            if key in table and table[key] != opt.value:
                log.warning(
                    "별칭 충돌: %r 이 %r 과 %r 에 함께 등록되어 있다 — 앞의 것을 쓴다",
                    raw,
                    table[key],
                    opt.value,
                )
                continue
            table[key] = opt.value
    return table


def load_master(session: Session) -> TagMaster:
    """활성 카테고리·항목을 한 번에 읽어 스냅숏으로 만든다.

    회의 1건 처리 중에 마스터가 바뀌어도 스키마·프롬프트·저장이 서로 다른 마스터를
    보지 않도록, 태스크 시작 시 한 번만 읽어 끝까지 그 스냅숏을 쓴다.
    """
    categories = (
        session.execute(
            select(TagCategory)
            .where(TagCategory.active.is_(True))
            .order_by(TagCategory.sort, TagCategory.id)
        )
        .scalars()
        .all()
    )
    options = (
        session.execute(
            select(TagOption)
            .where(TagOption.active.is_(True))
            .order_by(TagOption.category_id, TagOption.id)
        )
        .scalars()
        .all()
    )

    by_category: dict[int, list[OptionMaster]] = {}
    for opt in options:
        by_category.setdefault(opt.category_id, []).append(
            OptionMaster(id=opt.id, value=opt.value, aliases=tuple(opt.aliases or ()))
        )

    return TagMaster(
        categories=tuple(
            CategoryMaster(
                id=cat.id,
                name=cat.name,
                kind=cat.kind,
                options=tuple(by_category.get(cat.id, ())),
            )
            for cat in categories
        )
    )


# ── 전사 힌트 (PRD 9.5) ──────────────────────────────────────────────────────


def build_initial_prompt(
    master: TagMaster, *, max_chars: int = INITIAL_PROMPT_MAX_CHARS
) -> str | None:
    """태그 마스터의 제품·프로젝트 항목명으로 `initial_prompt` 을 만든다 (PRD 9.5).

    사내 고유명사 인식률을 올리는 가장 저렴한 장치다. 3단계 전사본에서
    `한글과컴퓨터` → `h5` 오인식이 실제로 관측됐다.

    항목이 하나도 없으면 **None 을 돌려준다.** 빈 힌트 문장("고유명사: .")을 넣으면
    Whisper 가 그 문장 자체를 문맥으로 삼아 전사 첫머리를 흔든다 — 없느니만 못하다.

    상한은 **첫 항목에도 적용된다.** 예전에는 `if picked and …` 라 첫 항목만 무조건
    담았는데, 제품명 하나가 3,000자면 `initial_prompt` 이 그대로 3,000자가 되어
    Whisper 의 224토큰 예산을 통째로 넘긴다. 상한을 넘는 항목만 있으면 힌트를 포기한다
    (`None`) — 잘린 고유명사는 힌트가 아니라 잡음이다.
    """
    names: list[str] = []
    seen: set[str] = set()
    for cat_name in PROPER_NOUN_CATEGORIES:
        cat = master.category(cat_name)
        if cat is None:
            continue
        for value in cat.values:
            key = alias_key(value)
            if not key or key in seen:
                continue
            seen.add(key)
            names.append(value)
    if not names:
        return None

    head = "이 회의에서 언급되는 고유명사: "
    picked: list[str] = []
    length = len(head)
    for name in names:
        extra = len(name) + (2 if picked else 0)
        if length + extra + 1 > max_chars:  # 첫 항목도 예외가 아니다
            break
        picked.append(name)
        length += extra
    if not picked:
        log.warning(
            "initial_prompt 를 만들지 않는다 — 첫 항목(%d자)이 이미 상한 %d자를 넘는다",
            len(names[0]),
            max_chars,
        )
        return None
    prompt = f"{head}{', '.join(picked)}."
    log.info("initial_prompt 생성 %d/%d개 %d자", len(picked), len(names), len(prompt))
    return prompt


# ── 분류 (PRD 10.2) ──────────────────────────────────────────────────────────


@dataclass
class TagAssignment:
    """회의에 붙일 태그 1건.

    **두 판단을 분리해서 싣는다.**
      - `option_id`: 마스터에 있는 항목인가 (없으면 신규 값 → 항목 행을 새로 만든다)
      - `grounded`: 녹취록에 근거가 있는가

    `confirmed` 는 **둘 다 참일 때만**이다. 한 필드로 합치면 "마스터에 있으니 확정"이
    되어 근거 없는 값이 사실처럼 굳는다(A-1 의 `제품:워드`).
    """

    category: str
    value: str
    option_id: int | None = None
    # 녹취록에 값·별칭이 실제로 등장했는가. False 면 `suggested` 로 강등된다.
    grounded: bool = True
    # 진단용. 어디서 온 값인지 로그에만 쓴다.
    origin: str = "llm"

    @property
    def known(self) -> bool:
        return self.option_id is not None


def resolve_option(
    value: str, category: CategoryMaster | None, table: dict[str, str] | None = None
) -> OptionMaster | None:
    """카테고리 안에서 값 하나를 마스터 항목으로 되돌린다 (별칭 흡수 포함).

    표기 차이(공백·대소문자)와 `aliases` 만 흡수한다. 의미 유사도로 붙이지 않는다 —
    잘못 붙은 태그는 잘못된 분류를 만들고, 그것은 태그가 없는 것보다 나쁘다.
    """
    if category is None:
        return None
    key = alias_key(value)
    if not key:
        return None
    canonical = (table if table is not None else alias_map(category.options)).get(key)
    if canonical is None:
        return None
    for opt in category.options:
        if opt.value == canonical:
            return opt
    return None


def _is_word_char(ch: str) -> bool:
    """낱말을 이어 가는 문자인가 (한글·라틴·숫자). 공백·부호는 낱말 경계로 본다."""
    return ch.isalnum()


def _mentioned_strict(key: str, transcript_key: str) -> bool:
    """짧은 값이 **낱말로서** 등장하는가.

    앞뒤가 낱말 문자가 아니거나, 뒤가 조사(`_PARTICLES`)이고 그 조사 뒤가 경계일 때만
    등장으로 본다. `워드프레서스`·`키워드` 는 떨어지고 `워드가`·`워드는 좋다` 는 통과한다.
    """
    start = 0
    while True:
        at = transcript_key.find(key, start)
        if at < 0:
            return False
        start = at + 1

        before = transcript_key[at - 1] if at > 0 else ""
        if before and _is_word_char(before):
            continue  # `키워드` — 앞말에 붙어 있다

        rest = transcript_key[at + len(key) :]
        if not rest or not _is_word_char(rest[0]):
            return True  # `워드,` `워드 ` `…워드`
        if any(
            rest.startswith(p) and not _is_word_char(rest[len(p) : len(p) + 1] or " ")
            for p in _PARTICLES
        ):
            return True  # `워드가 ` — 조사까지가 낱말이다
    # 도달하지 않는다


def _mentioned(value: str, aliases, transcript_key: str, *, loose: bool) -> bool:
    """값이나 별칭이 녹취록에 실제로 나오는가. 표기차(`alias_key`)만 흡수한다.

    Args:
        loose: True 면 단순 포함으로 본다(참석자). 한국어 이름은 짧아 조사·복합어에
            섞여 들어가므로(`민수` ⊂ `김민수가`) 단순 포함이 오히려 **덜 지운다** —
            참석자 검사의 목적은 애매한 것을 걸러내는 것이 아니라 **아예 등장하지 않는
            것**을 걸러내는 것이다.
            False 면 `SHORT_VALUE_MAX_CHARS` 이하의 짧은 값에만 낱말 경계를 요구한다.
            제품·프로젝트명은 사람 이름과 달리 앞뒤에 다른 말이 붙지 않는다.
    """
    for candidate in (value, *(aliases or ())):
        key = alias_key(candidate)
        if not key or key not in transcript_key:
            continue
        if loose or len(key) > SHORT_VALUE_MAX_CHARS:
            return True
        if _mentioned_strict(key, transcript_key):
            return True
    return False


def is_grounded(
    value: str, aliases, category_name: str, transcript_key: str | None
) -> bool:
    """녹취록에 근거가 있는가. 전사본을 모르면(`None`) 판단하지 않고 True.

    전사본 없이 부르는 경로(업로드 draft, 4단계 호환)에서 전부 "근거 없음"이 되면
    사람이 고른 태그까지 제안으로 강등된다 — 모르는 것을 아니라고 말하지 않는다.
    """
    if transcript_key is None:
        return True
    return _mentioned(
        value, aliases, transcript_key, loose=category_name in LOOSE_MATCH_CATEGORIES
    )


def classify(
    tags_existing: list[dict] | None,
    tags_new: list[dict] | None,
    master: TagMaster,
    transcript: str | None = None,
    dropped_out: list[str] | None = None,
) -> list[TagAssignment]:
    """LLM 이 낸 태그 후보를 마스터와 대조해 `confirmed`/`suggested` 로 가른다.

    `tags_existing` 와 `tags_new` 를 **분리해서 믿지 않는다.** 모델이 어느 배열에
    넣었는지가 아니라 **마스터에 실제로 있는지**가 판정 기준이다(PRD 10.2). 모델은
    자주 신규 값을 `tags_existing` 에, 있는 값을 `tags_new` 에 넣는다.

    카테고리가 어긋난 경우도 한 번 구제한다. `tags_existing.value` 의 enum 은 모든
    카테고리의 항목을 합친 하나의 목록이라(JSON 스키마로 카테고리별 enum 을 나눌 수
    없다) 모델이 값은 맞게 고르고 카테고리를 틀리게 붙이는 일이 생긴다. 값이 **정확히
    한 카테고리에만** 있으면 그 카테고리로 옮긴다. **두 곳 이상이면 폐기한다** — 예전에는
    손대지 않고 통과시켰는데, 그러면 `_ensure_option` 이 **모델이 말한 잘못된 카테고리에
    같은 이름의 신규 항목을 만들었다**(실측: `워드` 가 제품·프로젝트 양쪽에 있을 때
    모델이 `참석자` 를 지정하자 `(참석자, 워드, active=False)` 유령 행이 생겼다).
    어느 카테고리인지 모르는 값은 붙이지 않는 것이 유령 항목을 만드는 것보다 낫다.

    Args:
        transcript: 전사본. 주면 **모든 카테고리**에 최소 근거 규칙을 적용한다
            (`DROP_IF_UNGROUNDED` 는 폐기, 그 외는 `grounded=False` 로 강등).
            주지 않으면 확인하지 않는다.
        dropped_out: 주면 **폐기한 값의 원문을 여기에 담는다**(7단계 이월).
            `DROP_IF_UNGROUNDED`(참석자) 폐기는 지금까지 로그 한 줄만 남겼다. 제품·
            프로젝트는 `suggested` 로 사람 눈에 남는데 참석자만 흔적 없이 사라지고,
            **ASR 이 이름을 깨뜨리는 것이 관측된 환경**(`한글과컴퓨터` → `h5`)에서는
            실제 참석자가 조용히 유실될 수 있다. 반환 타입을 바꾸지 않고 out 파라미터를
            쓰는 이유는 이 함수의 호출부가 여럿이고(회귀 테스트 포함) 전부 목록을
            기대하기 때문이다 — 새 경로를 만들지 않는다는 이월 지시와도 맞는다.
    """
    out: list[TagAssignment] = []
    seen: set[tuple[str, str]] = set()
    tables = {cat.name: alias_map(cat.options) for cat in master.categories}
    transcript_key = alias_key(transcript) if transcript else None

    for origin, items in (("existing", tags_existing or []), ("new", tags_new or [])):
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_category = str(item.get("category") or "").strip()
            raw_value = str(item.get("value") or "").strip()
            if not raw_category or not raw_value:
                continue

            category = master.category(raw_category)
            option = resolve_option(raw_value, category, tables.get(category.name) if category else None)

            if option is None:
                # 카테고리 구제: 값이 정확히 한 카테고리에만 있으면 그쪽으로 옮긴다.
                hits = [
                    (cat, hit)
                    for cat in master.categories
                    if (hit := resolve_option(raw_value, cat, tables.get(cat.name)))
                ]
                if len(hits) == 1:
                    moved_cat, option = hits[0]
                    if category is None or moved_cat.name != category.name:
                        log.info(
                            "태그 카테고리 교정 %r: %r → %r",
                            raw_value,
                            raw_category,
                            moved_cat.name,
                        )
                    category = moved_cat
                elif len(hits) > 1:
                    # 값이 여러 카테고리에 있다 → 모델이 지정한 카테고리를 믿을 근거가
                    # 없다. 신규 항목으로 만들면 유령 행이 된다(위 docstring).
                    log.info(
                        "태그 값 %r 이 카테고리 %s 에 중복 존재 — 모델이 지정한 %r 를 "
                        "믿을 수 없어 버린다",
                        raw_value,
                        [cat.name for cat, _ in hits],
                        raw_category,
                    )
                    continue

            if category is None:
                # 없는 카테고리는 만들지 않는다. 카테고리 추가는 사람의 결정이며
                # 자유 태그 카테고리를 두지 않는 것이 PRD 10.1 의 명시적 결정이다.
                log.info("모르는 카테고리라 버린다: %r / %r", raw_category, raw_value)
                continue

            value = option.value if option is not None else raw_value

            aliases = option.aliases if option is not None else ()
            grounded = is_grounded(value, aliases, category.name, transcript_key)
            if not grounded:
                if category.name in DROP_IF_UNGROUNDED:
                    log.info(
                        "근거 없는 %s 태그라 버린다: %r (녹취록에 등장하지 않음)",
                        category.name,
                        value,
                    )
                    # 폐기했다는 사실만은 남긴다 — 호출자가 상세 화면 배너로 노출한다.
                    if dropped_out is not None and value not in dropped_out:
                        dropped_out.append(value)
                    continue
                log.info(
                    "근거 없는 %s 태그라 제안으로 내린다: %r (녹취록에 등장하지 않음)",
                    category.name,
                    value,
                )

            key = (category.name, alias_key(value))
            if key in seen:
                continue
            seen.add(key)
            out.append(
                TagAssignment(
                    category=category.name,
                    value=value,
                    option_id=option.id if option is not None else None,
                    grounded=grounded,
                    origin=origin,
                )
            )
    return out


def draft_assignments(draft: list[dict] | None, master: TagMaster) -> list[TagAssignment]:
    """업로드 multipart 의 태그 draft(PRD 10.3)를 태그 지정으로 바꾼다.

    사람이 고른 값이므로 카테고리를 그대로 믿는다(LLM 출력과 달리 교정하지 않는다).
    **근거 검사도 하지 않는다**(`grounded=True`) — 회의에 무엇이 관련되는지는 사람이
    아는 것이고, 녹취록에 그 낱말이 나오지 않았다는 이유로 사람의 입력을 제안으로
    강등하면 안 된다. 마스터에 없는 값만 `suggested` 로 남겨 승인받게 한다.
    """
    out: list[TagAssignment] = []
    seen: set[tuple[str, str]] = set()
    for item in draft or []:
        if not isinstance(item, dict):
            continue
        raw_category = str(item.get("category") or "").strip()
        raw_value = str(item.get("value") or "").strip()
        if not raw_category or not raw_value:
            continue
        category = master.category(raw_category)
        if category is None:
            log.info("draft: 모르는 카테고리라 버린다 %r / %r", raw_category, raw_value)
            continue
        option = resolve_option(raw_value, category)
        value = option.value if option is not None else raw_value
        key = (category.name, alias_key(value))
        if key in seen:
            continue
        seen.add(key)
        out.append(
            TagAssignment(
                category=category.name,
                value=value,
                option_id=option.id if option is not None else None,
                origin="draft",
            )
        )
    return out


# ── 저장 (PRD 10.2) ──────────────────────────────────────────────────────────


@dataclass
class TagApplyResult:
    """저장 결과 요약. 로그와 제출 증거용."""

    confirmed: int = 0
    suggested: int = 0
    kept_human: int = 0
    skipped_single: int = 0
    dropped_owner_suggestions: int = 0
    values: list[str] = field(default_factory=list)


def _ensure_option(session: Session, category_id: int, value: str) -> TagOption:
    """`(category_id, value)` 항목을 찾고 없으면 **비활성으로** 만든다.

    비활성으로 만드는 이유는 PRD 10.2 의 "승인 시 `tag_options` 에 등록" 때문이다.
    `meeting_tags` 의 PK 가 `(meeting_id, option_id)` 라 행 없이는 제안을 저장할 수
    없으므로, 행은 미리 만들되 `active=False` 로 두어 마스터 밖에 세워 둔다.
    승인(`PUT /api/meetings/{id}/tags`)이 `active=True` 로 올린다.
    """
    row = session.scalar(
        select(TagOption).where(
            TagOption.category_id == category_id, TagOption.value == value
        )
    )
    if row is None:
        row = TagOption(category_id=category_id, value=value, aliases=[], active=False)
        session.add(row)
        session.flush()  # id 확정 — meeting_tags 가 참조한다
    return row


def _category_ids(session: Session) -> dict[str, tuple[int, str]]:
    """`{카테고리명: (id, kind)}` — 활성 여부와 무관하게 전부(교정 없이 그대로 저장)."""
    rows = session.execute(select(TagCategory)).scalars().all()
    return {cat.name: (cat.id, cat.kind) for cat in rows}


def apply_tags(
    session: Session,
    meeting_id: int,
    assignments: list[TagAssignment],
    *,
    source: str = TAG_SOURCE_LLM,
    dropped_owners: list[str] | None = None,
    transcript: str | None = None,
) -> TagApplyResult:
    """태그를 회의에 반영한다 (PRD 10.2). 커밋은 호출자가 한다.

    규칙 다섯 가지.

    1. **`source='human'` 우선.** 사람이 손댄 행은 읽지도 지우지도 않는다. LLM 이
       같은 항목을 다시 제안해도 그 행을 건드리지 않는다. 이 규칙이 없으면 재처리
       한 번에 사람의 수정이 전부 사라진다 — PRD 16장 인수기준 항목이다.
    2. **마스터에 있고 근거도 있으면 `confirmed`**, 그 밖에는 `suggested`.
       마스터에 없는 값은 비활성 항목 행을 만들어 제안으로 남기고(PRD 10.2), 마스터에
       있어도 녹취록에 근거가 없으면(`grounded=False`) 확정하지 않고 제안으로 내린다.
    3. `kind='single'` 카테고리는 1개만 남긴다. 사람이 이미 그 카테고리에 태그를
       달아 두었으면 LLM 것은 **하나도** 넣지 않는다(1번 규칙의 연장).
    4. 참석자 마스터에 없어 비워진 담당자(`dropped_owners`)도 참석자 카테고리의
       `suggested` 로 남긴다. 승인하면 마스터에 등록되어 **다음 재처리부터는 유실이
       일어나지 않는다** — 유실을 보여 주는 데서 끝내지 않고 고칠 손잡이를 준다.
       단 `classify` 와 **같은 근거 검사를 통과한 이름만** 남긴다. 이 루프는 `classify`
       를 거치지 않으므로, 검사를 빼먹으면 환각 이름이 참석자 마스터에 영구히 남는다.
    5. 삽입은 `ON CONFLICT DO NOTHING`. 사용자가 상세 화면에서 `PUT /tags` 를 하는
       것과 이 함수가 겹치면 같은 `(meeting_id, option_id)` 를 두 트랜잭션이 넣어
       PK 위반이 난다. 예전에는 호출자의 넓은 `except` 가 그것을 삼켜 **그 회의의
       자동 태그 전부와 자동 생성 제목이 조용히 사라졌다.**

    Args:
        transcript: 전사본. `dropped_owners` 의 근거 검사에만 쓴다(4번 규칙).
    """
    result = TagApplyResult()
    transcript_key = alias_key(transcript) if transcript else None

    existing = (
        session.execute(select(MeetingTag).where(MeetingTag.meeting_id == meeting_id))
        .scalars()
        .all()
    )
    human_option_ids = {
        row.option_id for row in existing if row.source == TAG_SOURCE_HUMAN
    }
    result.kept_human = len(human_option_ids)

    # 같은 source 의 기존 행만 지우고 새로 넣는다. `source='human'` 행은 남는다.
    if source != TAG_SOURCE_HUMAN and human_option_ids:
        log.info(
            "meeting_id=%s 사람이 지정한 태그 %d건은 유지한다(source=human 우선)",
            meeting_id,
            len(human_option_ids),
        )
    session.execute(
        delete(MeetingTag).where(
            MeetingTag.meeting_id == meeting_id, MeetingTag.source == source
        )
    )

    categories = _category_ids(session)
    # 사람이 이미 채운 single 카테고리를 알아내려면 기존 행의 카테고리가 필요하다.
    human_single_categories = {
        opt.category_id
        for opt in session.execute(
            select(TagOption).where(
                TagOption.id.in_(human_option_ids or {-1})
            )
        )
        .scalars()
        .all()
    }

    used_single: set[int] = set()
    inserted: set[int] = set()

    def add(
        category_name: str, value: str, option_id: int | None, grounded: bool = True
    ) -> None:
        meta = categories.get(category_name)
        if meta is None:
            log.info("meeting_id=%s 모르는 카테고리라 버린다 %r", meeting_id, category_name)
            return
        category_id, kind = meta

        if kind == KIND_SINGLE:
            if category_id in human_single_categories and source != TAG_SOURCE_HUMAN:
                result.skipped_single += 1
                return
            if category_id in used_single:
                result.skipped_single += 1
                return

        if option_id is None:
            option = _ensure_option(session, category_id, value)
            option_id = option.id
            status = TAG_STATUS_SUGGESTED
        else:
            # 마스터에 있어도 근거가 없으면 확정하지 않는다 (규칙 2).
            status = TAG_STATUS_CONFIRMED if grounded else TAG_STATUS_SUGGESTED

        if option_id in human_option_ids or option_id in inserted:
            return

        # ON CONFLICT DO NOTHING (규칙 5). 같은 회의에 `PUT /tags` 가 동시에 들어와
        # 같은 행을 먼저 넣었더라도 여기서 IntegrityError 로 트랜잭션 전체를 잃지 않는다.
        session.execute(
            pg_insert(MeetingTag)
            .values(
                meeting_id=meeting_id,
                option_id=option_id,
                source=source,
                status=status,
            )
            .on_conflict_do_nothing(index_elements=["meeting_id", "option_id"])
        )
        inserted.add(option_id)
        if kind == KIND_SINGLE:
            used_single.add(category_id)
        if status == TAG_STATUS_CONFIRMED:
            result.confirmed += 1
        else:
            result.suggested += 1
        result.values.append(f"{category_name}:{value}")

    for item in assignments:
        add(item.category, item.value, item.option_id, item.grounded)

    for name in dropped_owners or []:
        clean = (name or "").strip()
        if not clean:
            continue
        # `classify` 와 같은 근거 검사 (규칙 4). 이 루프만 검사를 건너뛰면 환각 이름이
        # 참석자 마스터에 항목 행으로 영구히 남는다.
        if not is_grounded(clean, (), CAT_PARTICIPANT, transcript_key):
            log.info(
                "meeting_id=%s 근거 없는 담당자라 참석자 제안으로 남기지 않는다: %r",
                meeting_id,
                clean,
            )
            continue
        before = result.suggested
        add(CAT_PARTICIPANT, clean, None)
        if result.suggested > before:
            result.dropped_owner_suggestions += 1

    log.info(
        "태그 반영 meeting_id=%s source=%s confirmed=%d suggested=%d "
        "(사람 지정 %d건 유지, single 중복 %d건 제외, 유실 담당자 제안 %d건) %s",
        meeting_id,
        source,
        result.confirmed,
        result.suggested,
        result.kept_human,
        result.skipped_single,
        result.dropped_owner_suggestions,
        result.values,
    )
    return result


def meeting_type_value(session: Session, meeting_id: int) -> str | None:
    """이 회의에 확정된 회의 유형 태그 값. 제목 자동 생성(PRD 10.3)이 쓴다.

    `suggested` 는 쓰지 않는다 — 아직 사람이 승인하지 않은 추정으로 제목을 바꾸면
    목록에서 잘못된 분류가 사실처럼 보인다.
    """
    row = session.execute(
        select(TagOption.value)
        .join(MeetingTag, MeetingTag.option_id == TagOption.id)
        .join(TagCategory, TagCategory.id == TagOption.category_id)
        .where(
            MeetingTag.meeting_id == meeting_id,
            MeetingTag.status == TAG_STATUS_CONFIRMED,
            TagCategory.name == CAT_MEETING_TYPE,
        )
        .order_by(MeetingTag.created_at, TagOption.id)
        .limit(1)
    ).first()
    return row[0] if row else None
