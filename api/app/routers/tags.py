"""태그 마스터 CRUD — PRD 12장의 `/api/tag-categories` · `/api/tag-options`.

  GET    /api/tag-categories            카테고리 + 항목 전부 (관리 화면 한 번에)
  POST   /api/tag-categories            카테고리 추가
  PATCH  /api/tag-categories/{id}       이름·kind·정렬·활성 수정
  DELETE /api/tag-categories/{id}       카테고리 삭제(항목·연결 태그 함께)
  GET    /api/tag-options?category_id   항목 목록
  POST   /api/tag-options               항목 추가
  PATCH  /api/tag-options/{id}          값·별칭·활성 수정
  DELETE /api/tag-options/{id}          항목 삭제(연결 태그 함께)

**카테고리 추가·삭제는 데이터 입력이며 스키마 변경이 아니다**(PRD 10.1). 그래서 이
라우터가 하는 일은 평범한 CRUD 뿐이고, 여기에 태깅 로직은 없다 — 자동 태깅은
`worker/tagging.py` 가 한다.

삭제와 비활성화를 둘 다 둔 이유
────────────────────────────────────────────────────────────────────────────────
`active=false`(PATCH)는 **과거를 지우지 않는다.** 자동 태깅·동적 enum·선택지에서만
빠지고 이미 붙은 태그는 회의록에 남는다. 반면 DELETE 는 `meeting_tags` 까지 함께
지운다(FK `ON DELETE CASCADE`) — 과거 회의록의 분류가 사라지므로 UI 는 비활성화를
기본 동작으로 두고 삭제에는 확인을 받는다. PRD 16장 인수기준이 요구하는 것은
"추가·수정·비활성화"이며, 삭제는 오타로 만든 항목을 치우기 위한 보조 수단이다.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_session
from app.models import (
    KIND_SINGLE,
    TAG_STATUS_CONFIRMED,
    TAG_STATUS_SUGGESTED,
    MeetingTag,
    TagCategory,
    TagOption,
    alias_key,
    strip_invisible,
)
from app.schemas import (
    TagCategoryCreate,
    TagCategoryOut,
    TagCategoryPatch,
    TagOptionCreate,
    TagOptionOut,
    TagOptionPatch,
)

log = logging.getLogger("meetingnote.api.tags")

router = APIRouter(tags=["tags"])


# ── 직렬화 ───────────────────────────────────────────────────────────────────


def _option_out(option: TagOption, warnings: list[str] | None = None) -> TagOptionOut:
    return TagOptionOut(
        id=option.id,
        category_id=option.category_id,
        value=option.value,
        aliases=list(option.aliases or []),
        active=option.active,
        warnings=warnings or [],
    )


def _category_out(
    category: TagCategory, options: list[TagOption], warnings: list[str] | None = None
) -> TagCategoryOut:
    return TagCategoryOut(
        id=category.id,
        name=category.name,
        kind=category.kind,
        sort=category.sort,
        active=category.active,
        options=[_option_out(opt) for opt in options],
        warnings=warnings or [],
    )


def _load_category(session: Session, category_id: int) -> TagCategory:
    category = session.get(TagCategory, category_id)
    if category is None:
        raise HTTPException(status_code=404, detail="카테고리를 찾을 수 없습니다.")
    return category


def _load_option(session: Session, option_id: int) -> TagOption:
    option = session.get(TagOption, option_id)
    if option is None:
        raise HTTPException(status_code=404, detail="항목을 찾을 수 없습니다.")
    return option


def _clean_aliases(values: list[str] | None) -> list[str]:
    """공백 정리 + 중복 제거. 순서는 사용자가 입력한 대로 남긴다.

    중복 판정은 `alias_key` 로 한다 — 값 대조에 쓰이는 것과 같은 키여야 `Word`/`word`,
    전각/제로폭 변형이 별칭 목록 안에서 중복으로 잡힌다. NUL 등 제어문자도 여기서 지운다
    (남으면 psycopg 가 `DataError` 를 던지고 라우터는 그것을 잡지 않는다).
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        alias = strip_invisible(raw).strip()
        key = alias_key(alias)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(alias)
    return out


def _find_by_key(session: Session, category_id: int, value: str) -> TagOption | None:
    """카테고리 안에서 **정규화 키가 같은** 항목을 찾는다.

    `UNIQUE(category_id, value)` 는 원문 비교라 전각 `ＰathQuant` 와 `PathQuant`,
    제로폭이 낀 `회​고` 와 `회고` 를 서로 다른 값으로 통과시킨다. 그렇게 들어간 중복은
    **화면에서 구별할 수 없는데 둘 다 동적 enum 에 실린다.** 등록 시점에 같은 키를
    막아 그 상태 자체를 만들지 않는다.
    """
    key = alias_key(value)
    if not key:
        return None
    rows = (
        session.execute(select(TagOption).where(TagOption.category_id == category_id))
        .scalars()
        .all()
    )
    for row in rows:
        if alias_key(row.value) == key:
            return row
    return None


def _alias_conflicts(session: Session, option: TagOption) -> list[str]:
    """같은 카테고리 안에서 정규화 키가 겹치는 별칭을 찾아 **사용자에게 돌려줄** 문장으로.

    `worker/tagging.py::alias_map` 은 충돌 시 **먼저 등록된 쪽만** 남긴다. 즉 뒤에 등록한
    항목은 어떤 표기로도 자동 태깅에 붙지 않는데, 예전에는 그 사실이 워커 로그에만
    남아 등록한 사람이 알 방법이 없었다.
    """
    mine = {
        alias_key(raw): raw
        for raw in (option.value, *(option.aliases or []))
        if alias_key(raw)
    }
    others = (
        session.execute(
            select(TagOption).where(
                TagOption.category_id == option.category_id, TagOption.id != option.id
            )
        )
        .scalars()
        .all()
    )
    out: list[str] = []
    for other in others:
        for raw in (other.value, *(other.aliases or [])):
            key = alias_key(raw)
            if key in mine:
                out.append(
                    f"'{mine[key]}' 이(가) 같은 카테고리의 '{other.value}' 와 겹칩니다 — "
                    "자동 태깅은 먼저 등록된 쪽에만 붙습니다."
                )
    return out


def _multi_tagged_meetings(session: Session, category_id: int) -> int:
    """이 카테고리 태그를 2개 이상 가진 회의 수 (`kind` 를 single 로 바꿀 때의 영향)."""
    counted = (
        select(MeetingTag.meeting_id)
        .join(TagOption, TagOption.id == MeetingTag.option_id)
        .where(TagOption.category_id == category_id)
        .group_by(MeetingTag.meeting_id)
        .having(func.count() > 1)
        .subquery()
    )
    return session.scalar(select(func.count()).select_from(counted)) or 0


# ── 카테고리 ─────────────────────────────────────────────────────────────────


@router.get("/api/tag-categories", response_model=list[TagCategoryOut])
def list_tag_categories(
    include_inactive: bool = Query(
        True, description="false 면 활성 카테고리·항목만 (선택 UI 용)"
    ),
    session: Session = Depends(get_session),
) -> list[TagCategoryOut]:
    """카테고리 + 항목 전부. 관리 화면(`/settings/tags`)이 이 하나만 부른다.

    기본값이 `include_inactive=True` 인 이유: 관리 화면은 비활성 항목까지 보여야
    다시 켜거나 지울 수 있다. 태그를 **고르는** 화면(업로드 폼)만 `false` 로 부른다.
    """
    cat_stmt = select(TagCategory).order_by(TagCategory.sort, TagCategory.id)
    opt_stmt = select(TagOption).order_by(TagOption.category_id, TagOption.value)
    if not include_inactive:
        cat_stmt = cat_stmt.where(TagCategory.active.is_(True))
        opt_stmt = opt_stmt.where(TagOption.active.is_(True))

    categories = session.execute(cat_stmt).scalars().all()
    options = session.execute(opt_stmt).scalars().all()

    by_category: dict[int, list[TagOption]] = {}
    for opt in options:
        by_category.setdefault(opt.category_id, []).append(opt)

    return [_category_out(cat, by_category.get(cat.id, [])) for cat in categories]


@router.post("/api/tag-categories", status_code=201, response_model=TagCategoryOut)
def create_tag_category(
    body: TagCategoryCreate, session: Session = Depends(get_session)
) -> TagCategoryOut:
    category = TagCategory(
        name=body.name, kind=body.kind, sort=body.sort or 0, active=True
    )
    session.add(category)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="같은 이름의 카테고리가 이미 있습니다.")
    log.info("카테고리 추가 id=%s name=%r kind=%s", category.id, category.name, category.kind)
    return _category_out(category, [])


@router.patch("/api/tag-categories/{category_id}", response_model=TagCategoryOut)
def patch_tag_category(
    category_id: int, body: TagCategoryPatch, session: Session = Depends(get_session)
) -> TagCategoryOut:
    category = _load_category(session, category_id)

    warnings: list[str] = []
    if body.kind is not None and body.kind != category.kind and body.kind == KIND_SINGLE:
        # multi → single 로 좁히면 **이미 2개 이상 붙어 있는 회의**는 그대로 남는데,
        # 그 회의의 태그 편집기는 "하나만 지정할 수 있습니다"(400)로 막힌다. 막지는
        # 않되(과거 분류를 지우는 것은 더 나쁘다) 몇 건이 그렇게 되는지는 알려 준다.
        affected = _multi_tagged_meetings(session, category.id)
        if affected:
            warnings.append(
                f"이 카테고리 태그가 2개 이상 붙은 회의가 {affected}건 있습니다. "
                "단일 선택으로 바꾸면 그 회의들의 태그 편집이 하나만 남길 때까지 저장되지 "
                "않습니다."
            )
            log.warning(
                "카테고리 %r 을 single 로 변경 — 태그 2개 이상인 회의 %d건 영향",
                category.name,
                affected,
            )

    if body.name is not None:
        category.name = body.name
    if body.kind is not None:
        category.kind = body.kind
    if body.sort is not None:
        category.sort = body.sort
    if body.active is not None:
        category.active = body.active
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="같은 이름의 카테고리가 이미 있습니다.")

    options = (
        session.execute(
            select(TagOption)
            .where(TagOption.category_id == category.id)
            .order_by(TagOption.value)
        )
        .scalars()
        .all()
    )
    log.info("카테고리 수정 id=%s name=%r active=%s", category.id, category.name, category.active)
    return _category_out(category, options, warnings)


@router.delete("/api/tag-categories/{category_id}", status_code=204)
def delete_tag_category(category_id: int, session: Session = Depends(get_session)) -> None:
    """카테고리 삭제. 항목과 회의에 붙은 태그가 함께 사라진다(FK CASCADE).

    과거 회의록의 분류를 지우는 동작이므로 화면에서 확인을 받는다. 분류를 남기면서
    더 이상 쓰지 않으려면 `PATCH {"active": false}` 를 쓴다.
    """
    category = _load_category(session, category_id)
    name = category.name
    session.delete(category)
    session.commit()
    log.warning("카테고리 삭제 id=%s name=%r (항목·연결 태그 함께)", category_id, name)


# ── 항목 ─────────────────────────────────────────────────────────────────────


@router.get("/api/tag-options", response_model=list[TagOptionOut])
def list_tag_options(
    category_id: int | None = Query(None),
    include_inactive: bool = Query(True),
    session: Session = Depends(get_session),
) -> list[TagOptionOut]:
    stmt = select(TagOption).order_by(TagOption.category_id, TagOption.value)
    if category_id is not None:
        stmt = stmt.where(TagOption.category_id == category_id)
    if not include_inactive:
        stmt = stmt.where(TagOption.active.is_(True))
    return [_option_out(opt) for opt in session.execute(stmt).scalars().all()]


@router.post("/api/tag-options", status_code=201, response_model=TagOptionOut)
def create_tag_option(
    body: TagOptionCreate, session: Session = Depends(get_session)
) -> TagOptionOut:
    _load_category(session, body.category_id)  # 없는 카테고리면 404

    # 이미 있는데 비활성(= LLM 제안이었거나 예전에 껐던 항목)이면 되살린다. 그냥 409 를
    # 주면 사용자는 "없는 항목을 추가할 수 없다"는 모순된 화면을 보게 된다.
    # 대조는 **정규화 키**로 한다 — 원문 비교만 하면 전각·제로폭 변형이 중복으로 들어온다.
    existing = _find_by_key(session, body.category_id, body.value)
    if existing is not None:
        if existing.active:
            raise HTTPException(status_code=409, detail="같은 항목이 이미 있습니다.")
        existing.active = True
        if body.aliases:
            existing.aliases = _clean_aliases(body.aliases)
        # **정식 등록은 이 값에 대한 제안을 승인한 것이다.** 여기서 승격하지 않으면
        # 상세 화면에 그 태그가 계속 점선 + 승인/거절로 남아, 사용자는 마스터에 등록한
        # 값을 회의마다 다시 승인해야 한다. `source` 는 그대로 둔다 — 값의 등록을
        # 사람이 한 것이지 그 회의의 태그를 사람이 지정한 것은 아니다.
        promoted = session.execute(
            MeetingTag.__table__.update()
            .where(
                MeetingTag.option_id == existing.id,
                MeetingTag.status == TAG_STATUS_SUGGESTED,
            )
            .values(status=TAG_STATUS_CONFIRMED)
        ).rowcount
        session.commit()
        log.info(
            "비활성 항목을 되살렸다 id=%s value=%r (제안 %s건을 확정으로 승격)",
            existing.id,
            existing.value,
            promoted,
        )
        return _option_out(existing, _alias_conflicts(session, existing))

    option = TagOption(
        category_id=body.category_id,
        value=body.value,
        aliases=_clean_aliases(body.aliases),
        active=True,
    )
    session.add(option)
    session.commit()
    conflicts = _alias_conflicts(session, option)
    log.info(
        "항목 추가 id=%s category_id=%s value=%r 충돌=%d건",
        option.id,
        option.category_id,
        option.value,
        len(conflicts),
    )
    return _option_out(option, conflicts)


@router.patch("/api/tag-options/{option_id}", response_model=TagOptionOut)
def patch_tag_option(
    option_id: int, body: TagOptionPatch, session: Session = Depends(get_session)
) -> TagOptionOut:
    option = _load_option(session, option_id)
    if body.value is not None:
        option.value = body.value
    if body.aliases is not None:
        option.aliases = _clean_aliases(body.aliases)
    if body.active is not None:
        option.active = body.active
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="같은 항목이 이미 있습니다.")
    conflicts = _alias_conflicts(session, option)
    log.info(
        "항목 수정 id=%s value=%r aliases=%s active=%s 충돌=%d건",
        option.id,
        option.value,
        option.aliases,
        option.active,
        len(conflicts),
    )
    return _option_out(option, conflicts)


@router.delete("/api/tag-options/{option_id}", status_code=204)
def delete_tag_option(option_id: int, session: Session = Depends(get_session)) -> None:
    """항목 삭제. 회의에 붙은 그 태그도 함께 사라진다(FK CASCADE)."""
    option = _load_option(session, option_id)
    value = option.value
    session.delete(option)
    session.commit()
    log.warning("항목 삭제 id=%s value=%r (연결 태그 함께)", option_id, value)
