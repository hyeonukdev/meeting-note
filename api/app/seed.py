"""시드 태그 마스터 (PRD 10.1) — **idempotent**.

앱 기동마다 실행된다(`app/db.py::init_db`). Alembic 은 Phase 2 이므로 MVP 에서는
`create_all` + 이 시드가 스키마 준비의 전부다(PRD 11장 마지막 줄).

idempotent 의 의미를 좁게 잡았다: **카테고리가 이미 있으면 그 카테고리에 손을 대지
않는다.** 항목 단위로 "없으면 넣는다"를 하면 사용자가 지운 `회고`·`킥오프` 가 다음
재기동에 되살아난다. 시드는 첫 부팅의 출발점이지 사용자 편집을 되돌리는 장치가 아니다.
카테고리 이름을 바꾼 경우도 같다 — 이름이 다르면 새 카테고리로 보고 만들지 않는다
(`_seeded()` 가 "카테고리가 하나라도 있으면 초기 시드는 끝났다"로 판정한다).
"""

from __future__ import annotations

import logging

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    CAT_MEETING_TYPE,
    CAT_PARTICIPANT,
    CAT_PRODUCT,
    CAT_PROJECT,
    CAT_RELEASE,
    KIND_MULTI,
    KIND_SINGLE,
    TagCategory,
    TagOption,
)

log = logging.getLogger("meetingnote.seed")

# (이름, kind, 정렬순서, 초기 항목) — PRD 10.1 표 그대로.
# 참석자·제품·프로젝트·릴리스는 **의도적으로 비어 있다**. 사내 고유명사를 우리가 지어낼
# 수 없고, 첫 사용 시 관리 화면에서 등록하는 것이 PRD 10.1 의 지시다.
SEED_CATEGORIES: tuple[tuple[str, str, int, tuple[str, ...]], ...] = (
    (CAT_PARTICIPANT, KIND_MULTI, 10, ()),
    (CAT_PRODUCT, KIND_MULTI, 20, ()),
    (
        CAT_MEETING_TYPE,
        KIND_SINGLE,
        30,
        ("주간 정례", "스프린트 계획", "회고", "디자인 리뷰", "이슈 대응", "킥오프"),
    ),
    (CAT_PROJECT, KIND_MULTI, 40, ()),
    (CAT_RELEASE, KIND_SINGLE, 50, ()),
)


def _seeded(session: Session) -> bool:
    """이미 한 번이라도 시드가 돌았는가.

    카테고리 행이 하나라도 있으면 True. 사용자가 시드 카테고리를 전부 지우고 자기
    체계를 만들었다면 그것도 "시드가 끝난 상태"다 — 재기동마다 되살리지 않는다.
    """
    return bool(session.scalar(select(func.count()).select_from(TagCategory)))


def seed_tags(session: Session) -> dict:
    """시드 카테고리·항목을 넣는다. 이미 있으면 아무것도 하지 않는다.

    Returns:
        `{"categories": 새로 만든 카테고리 수, "options": 새로 만든 항목 수}`
    """
    if _seeded(session):
        return {"categories": 0, "options": 0}

    # `_seeded()` 는 check-then-insert 라 경합에 열려 있다. 볼륨을 새로 만든 직후
    # api 와 worker 가 **동시에** 첫 부팅하면 둘 다 "비어 있다"를 보고 같은 5개
    # 카테고리를 넣으려 든다. 한쪽은 `TagCategory.name` 의 UNIQUE 에 걸리는데,
    # 그 예외가 api 의 lifespan 까지 올라가면 컨테이너가 그대로 죽는다
    # (`docker-compose.yml` 에 restart 정책이 없다 — STATUS.md 의 보류 결정).
    # 진 쪽은 이긴 쪽의 시드를 그대로 쓰면 되므로 "이미 시드됨"과 같게 취급한다.
    #
    # try 가 commit 뿐 아니라 **루프 전체**를 감싸는 이유: 아래 `flush()` 는 id 를
    # 확정하려고 INSERT 를 즉시 보낸다. 따라서 UNIQUE 위반은 commit 이 아니라
    # 첫 카테고리의 flush 에서 터진다. commit 만 감싸면 이 경로를 놓친다.
    made_categories = 0
    made_options = 0
    try:
        for name, kind, sort, values in SEED_CATEGORIES:
            category = TagCategory(name=name, kind=kind, sort=sort, active=True)
            session.add(category)
            session.flush()  # id 확정 — 항목이 참조한다
            made_categories += 1
            for value in values:
                session.add(
                    TagOption(
                        category_id=category.id, value=value, aliases=[], active=True
                    )
                )
                made_options += 1
        session.commit()
    except IntegrityError:
        session.rollback()
        log.info("태그 시드를 다른 프로세스가 먼저 넣었다 — 건너뛴다 (PRD 10.1)")
        return {"categories": 0, "options": 0}

    log.info(
        "태그 시드 완료 카테고리=%d 항목=%d (PRD 10.1)", made_categories, made_options
    )
    return {"categories": made_categories, "options": made_options}
