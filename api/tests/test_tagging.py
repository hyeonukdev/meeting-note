"""자동 태깅 회귀 — 최소 근거 규칙과 그 부작용들 (A-1 ~ A-3 · A-6 · B-13 · B-17).

`korean-quality-judge` 가 5단계 1회차에 지적한 것: 근거 검사는 함수 단위로만 확인됐고
**프로덕션 데이터로는 한 번도 발동한 적이 없으며 재발을 잡을 장치가 없었다.** 이 파일이
그 장치다. Ollama 를 부르지 않는다 — `classify`/`apply_tags` 는 순수 함수 + DB 다.
"""

from __future__ import annotations

from sqlalchemy import select

from app.models import (
    CAT_PARTICIPANT,
    CAT_PRODUCT,
    CAT_PROJECT,
    KIND_MULTI,
    KIND_SINGLE,
    TAG_SOURCE_HUMAN,
    TAG_SOURCE_LLM,
    TAG_STATUS_CONFIRMED,
    TAG_STATUS_SUGGESTED,
    Meeting,
    MeetingTag,
    TagCategory,
    TagOption,
)
from worker.tagging import (
    INITIAL_PROMPT_MAX_CHARS,
    apply_tags,
    build_initial_prompt,
    classify,
    load_master,
    meeting_type_value,
)

CAT_MEETING_TYPE = "회의 유형"

# 5단계 실측 전사본의 문제 구간. "워드"의 유일한 등장이 전사 오류 안이고,
# 이 회의의 실제 제품(한글과컴퓨터)은 ASR 이 깨뜨려 어떤 형태로도 남아 있지 않다.
TRANSCRIPT = (
    "90년대 중반 말까지만 해도 상당히 이제 대부분 워드프레서스 하면 이제 그 회사 걸 "
    "썼었어요. 그 h와 h와 이제 컴퓨터라는 그 회사가 있었는데요. "
    "민수가 홈페이지 구축 일정을 다시 잡기로 했습니다."
)


# ── 픽스처 헬퍼 ──────────────────────────────────────────────────────────────


def _category(session, name, kind=KIND_MULTI, sort=10):
    row = TagCategory(name=name, kind=kind, sort=sort, active=True)
    session.add(row)
    session.flush()
    return row


def _option(session, category, value, aliases=(), active=True):
    row = TagOption(
        category_id=category.id, value=value, aliases=list(aliases), active=active
    )
    session.add(row)
    session.flush()
    return row


def _meeting(session):
    row = Meeting(title="테스트", status="SUMMARIZING")
    session.add(row)
    session.flush()
    return row


def _tags_of(session, meeting_id):
    """`{값: (source, status)}`."""
    rows = session.execute(
        select(MeetingTag, TagOption)
        .join(TagOption, TagOption.id == MeetingTag.option_id)
        .where(MeetingTag.meeting_id == meeting_id)
    ).all()
    return {opt.value: (tag.source, tag.status) for tag, opt in rows}


# ── A-1 · A-2 근거 규칙 ──────────────────────────────────────────────────────


class TestGroundingRule:
    def test_ungrounded_participant_is_dropped(self, session):
        """근거 없는 참석자는 폐기한다 — 없던 사람에게 일이 배정되면 안 된다."""
        cat = _category(session, CAT_PARTICIPANT)
        _option(session, cat, "민수")
        _option(session, cat, "지영")
        master = load_master(session)

        picked = classify(
            [{"category": CAT_PARTICIPANT, "value": "민수"},
             {"category": CAT_PARTICIPANT, "value": "지영"}],
            [],
            master,
            transcript=TRANSCRIPT,
        )
        assert [a.value for a in picked] == ["민수"]  # 지영은 전사본에 없다

    def test_ungrounded_product_is_demoted_not_dropped(self, session):
        """근거 없는 **제품**은 폐기가 아니라 `suggested` 로 내려간다 (A-1).

        폐기하면 오답과 함께 정답도 잃는다 — 이 회의의 실제 제품 `한글과컴퓨터` 는
        ASR 이 깨뜨려 어떤 근거 검사도 통과할 수 없다. 강등은 오답을 확정에서 빼면서
        정답을 사람 눈앞에 남긴다.
        """
        cat = _category(session, CAT_PRODUCT, sort=20)
        _option(session, cat, "워드")
        _option(session, cat, "한글과컴퓨터")
        master = load_master(session)

        picked = classify(
            [{"category": CAT_PRODUCT, "value": "워드"},
             {"category": CAT_PRODUCT, "value": "한글과컴퓨터"}],
            [],
            master,
            transcript=TRANSCRIPT,
        )
        assert {a.value: a.grounded for a in picked} == {
            "워드": False,
            "한글과컴퓨터": False,
        }

        meeting = _meeting(session)
        apply_tags(session, meeting.id, picked, transcript=TRANSCRIPT)
        session.commit()
        stored = _tags_of(session, meeting.id)
        # 저장은 되되 **확정이 아니다** — UI 가 점선 + 승인/거절로 보여 준다.
        assert stored["워드"] == (TAG_SOURCE_LLM, TAG_STATUS_SUGGESTED)
        assert stored["한글과컴퓨터"] == (TAG_SOURCE_LLM, TAG_STATUS_SUGGESTED)

    def test_grounded_product_stays_confirmed(self, session):
        """근거가 있으면 종전대로 확정된다 — 강등 규칙이 정상 경로를 망치지 않는다."""
        cat = _category(session, CAT_PROJECT, sort=40)
        _option(session, cat, "홈페이지 구축")
        master = load_master(session)

        picked = classify(
            [{"category": CAT_PROJECT, "value": "홈페이지 구축"}], [], master,
            transcript=TRANSCRIPT,
        )
        assert picked[0].grounded is True

        meeting = _meeting(session)
        apply_tags(session, meeting.id, picked, transcript=TRANSCRIPT)
        session.commit()
        assert _tags_of(session, meeting.id)["홈페이지 구축"] == (
            TAG_SOURCE_LLM,
            TAG_STATUS_CONFIRMED,
        )

    def test_short_value_inside_longer_word_is_not_evidence(self, session):
        """`워드` ⊄ `워드프레서스` · `키워드` (A-2). 부분문자열 오탐 차단."""
        cat = _category(session, CAT_PRODUCT, sort=20)
        _option(session, cat, "워드")
        master = load_master(session)

        for text in ("워드프레서스 얘기를 했다", "키워드 추출을 붙였다"):
            picked = classify(
                [{"category": CAT_PRODUCT, "value": "워드"}], [], master, transcript=text
            )
            assert picked[0].grounded is False, text

    def test_short_value_with_particle_is_evidence(self, session):
        """`워드가`·`워드를` 은 근거다 — 조사가 붙었다고 못 알아보면 안 된다."""
        cat = _category(session, CAT_PRODUCT, sort=20)
        _option(session, cat, "워드")
        master = load_master(session)

        for text in ("워드가 더 좋았다", "그때는 워드를 썼다", "결국 워드, 한글 둘 다"):
            picked = classify(
                [{"category": CAT_PRODUCT, "value": "워드"}], [], master, transcript=text
            )
            assert picked[0].grounded is True, text

    def test_participant_matching_stays_loose(self, session):
        """참석자는 느슨하게 본다 — `민수` ⊂ `김민수가` 를 놓치면 담당자가 사라진다."""
        cat = _category(session, CAT_PARTICIPANT)
        _option(session, cat, "민수")
        master = load_master(session)

        picked = classify(
            [{"category": CAT_PARTICIPANT, "value": "민수"}], [], master,
            transcript="김민수가 발표했다",
        )
        assert picked and picked[0].grounded is True

    def test_no_transcript_means_no_judgement(self, session):
        """전사본을 모르면 근거 없음으로 단정하지 않는다(4단계 호환)."""
        cat = _category(session, CAT_PRODUCT, sort=20)
        _option(session, cat, "워드")
        master = load_master(session)

        picked = classify(
            [{"category": CAT_PRODUCT, "value": "워드"}], [], master, transcript=None
        )
        assert picked[0].grounded is True

    def test_alias_counts_as_evidence(self, session):
        """별칭으로 불린 것도 근거다 — 마스터 표기만 찾으면 정답을 놓친다."""
        cat = _category(session, CAT_PROJECT, sort=40)
        _option(session, cat, "홈페이지 구축", aliases=["홈페이지"])
        master = load_master(session)

        picked = classify(
            [{"category": CAT_PROJECT, "value": "홈페이지 구축"}], [], master,
            transcript="홈페이지 일정을 다시 잡자",
        )
        assert picked[0].grounded is True


# ── A-3 합집합 enum 의 유령 항목 ─────────────────────────────────────────────


class TestDuplicateValueAcrossCategories:
    def test_no_ghost_option_when_value_exists_in_two_categories(self, session):
        """값이 두 카테고리에 있으면 **신규 항목을 만들지 않고 버린다**.

        `tags_existing.value` 의 enum 은 전 카테고리 합집합이라 모델이 카테고리를
        틀리게 붙일 수 있다. 예전에는 그 경우 `_ensure_option` 이 모델이 말한
        카테고리에 같은 이름의 항목을 새로 만들어 `(참석자, 워드, active=False)`
        유령 행이 생겼다.
        """
        participants = _category(session, CAT_PARTICIPANT)
        products = _category(session, CAT_PRODUCT, sort=20)
        projects = _category(session, CAT_PROJECT, sort=40)
        _option(session, products, "워드")
        _option(session, projects, "워드")
        before = session.scalar(
            select(TagOption).where(TagOption.category_id == participants.id)
        )
        assert before is None

        master = load_master(session)
        picked = classify(
            [{"category": CAT_PARTICIPANT, "value": "워드"}], [], master,
            transcript="워드가 화제였다",
        )
        assert picked == []

        meeting = _meeting(session)
        apply_tags(session, meeting.id, picked)
        session.commit()
        ghost = session.scalar(
            select(TagOption).where(TagOption.category_id == participants.id)
        )
        assert ghost is None
        assert _tags_of(session, meeting.id) == {}

    def test_single_category_hit_is_corrected(self, session):
        """정확히 한 카테고리에만 있으면 그쪽으로 옮긴다(교정은 유지)."""
        _category(session, CAT_PARTICIPANT)
        products = _category(session, CAT_PRODUCT, sort=20)
        _option(session, products, "워드")
        master = load_master(session)

        picked = classify(
            [{"category": CAT_PARTICIPANT, "value": "워드"}], [], master,
            transcript="워드가 화제였다",
        )
        assert [(a.category, a.value) for a in picked] == [(CAT_PRODUCT, "워드")]


# ── source=human 우선 (PRD 10.2 인수기준) ────────────────────────────────────


class TestHumanTagsSurvive:
    def test_human_tag_survives_reprocessing(self, session):
        """사람이 지정한 태그는 재처리(apply_tags)가 지우지 않는다."""
        products = _category(session, CAT_PRODUCT, sort=20)
        mine = _option(session, products, "한글과컴퓨터")
        other = _option(session, products, "워드")
        meeting = _meeting(session)
        session.add(
            MeetingTag(
                meeting_id=meeting.id,
                option_id=mine.id,
                source=TAG_SOURCE_HUMAN,
                status=TAG_STATUS_CONFIRMED,
            )
        )
        session.commit()

        master = load_master(session)
        picked = classify(
            [{"category": CAT_PRODUCT, "value": "워드"}], [], master,
            transcript="워드가 화제였다",
        )
        apply_tags(session, meeting.id, picked, transcript="워드가 화제였다")
        session.commit()

        stored = _tags_of(session, meeting.id)
        assert stored["한글과컴퓨터"] == (TAG_SOURCE_HUMAN, TAG_STATUS_CONFIRMED)
        assert stored["워드"][0] == TAG_SOURCE_LLM
        assert other.id  # 정적 분석용 — 항목이 실제로 만들어졌다


# ── B-7 PUT /tags 와의 경합 ──────────────────────────────────────────────────


class TestConcurrentInsert:
    def test_insert_uses_on_conflict_do_nothing(self, session):
        """사용자의 `PUT /tags` 와 워커가 같은 행을 넣어도 트랜잭션을 잃지 않는다.

        예전에는 PK 위반이 나고 호출자의 넓은 `except` 가 그것을 삼켜 **그 회의의
        자동 태그 전부와 자동 생성 제목이 아무 표시 없이 사라졌다.** 실제 경합을
        테스트로 재현하면 잠금 순서에 따라 교착이 날 수 있으므로, 방출되는 SQL 이
        충돌을 흡수하는 형태인지를 확정적으로 확인한다.
        """
        from sqlalchemy import event

        products = _category(session, CAT_PRODUCT, sort=20)
        option = _option(session, products, "한글과컴퓨터")
        meeting = _meeting(session)
        session.commit()

        statements: list[str] = []

        def record(conn, cursor, statement, params, context, executemany):
            statements.append(statement)

        event.listen(session.bind, "before_cursor_execute", record)
        try:
            apply_tags(
                session,
                meeting.id,
                classify(
                    [{"category": CAT_PRODUCT, "value": "한글과컴퓨터"}],
                    [],
                    load_master(session),
                    transcript="한글과컴퓨터 얘기를 했다",
                ),
            )
            session.commit()
        finally:
            event.remove(session.bind, "before_cursor_execute", record)

        inserts = [s for s in statements if "INSERT INTO meeting_tags" in s]
        assert inserts, statements
        assert all(
            "ON CONFLICT (meeting_id, option_id) DO NOTHING" in s for s in inserts
        ), inserts
        assert _tags_of(session, meeting.id)["한글과컴퓨터"] == (
            TAG_SOURCE_LLM,
            TAG_STATUS_CONFIRMED,
        )
        assert option.id


# ── B-13 유실 담당자 제안 ────────────────────────────────────────────────────


class TestDroppedOwners:
    def test_grounded_dropped_owner_becomes_suggestion(self, session):
        """마스터 밖 담당자는 참석자 `suggested` 로 남아 승인 손잡이가 된다."""
        _category(session, CAT_PARTICIPANT)
        meeting = _meeting(session)
        applied = apply_tags(
            session, meeting.id, [], dropped_owners=["민수"], transcript=TRANSCRIPT
        )
        session.commit()

        assert applied.dropped_owner_suggestions == 1
        assert _tags_of(session, meeting.id)["민수"] == (
            TAG_SOURCE_LLM,
            TAG_STATUS_SUGGESTED,
        )

    def test_ungrounded_dropped_owner_is_not_registered(self, session):
        """근거 없는 이름은 참석자 마스터에 항목조차 만들지 않는다 (B-13).

        `classify` 는 참석자에 근거 검사를 하는데 이 경로만 검사를 건너뛰어,
        환각 이름이 `tag_options` 에 영구히 남았다.
        """
        participants = _category(session, CAT_PARTICIPANT)
        meeting = _meeting(session)
        applied = apply_tags(
            session, meeting.id, [], dropped_owners=["도현"], transcript=TRANSCRIPT
        )
        session.commit()

        assert applied.dropped_owner_suggestions == 0
        assert _tags_of(session, meeting.id) == {}
        assert (
            session.scalar(
                select(TagOption).where(TagOption.category_id == participants.id)
            )
            is None
        )


# ── A-6 제목 자동 생성 ───────────────────────────────────────────────────────


class TestMeetingTypeForTitle:
    def test_suggested_meeting_type_is_not_used_for_title(self, session):
        """근거 없는 회의 유형은 `suggested` 라 제목에 쓰이지 않는다.

        실측: 전사본에 "킥오프"가 0회인데 confirmed 로 통과해 제목이
        `2026-08-06 킥오프` 로 굳었다. 제목을 되돌릴 UI 는 아직 없다(7단계).
        """
        cat = _category(session, CAT_MEETING_TYPE, kind=KIND_SINGLE, sort=30)
        _option(session, cat, "킥오프")
        master = load_master(session)
        meeting = _meeting(session)

        picked = classify(
            [{"category": CAT_MEETING_TYPE, "value": "킥오프"}], [], master,
            transcript=TRANSCRIPT,
        )
        apply_tags(session, meeting.id, picked, transcript=TRANSCRIPT)
        session.commit()

        assert _tags_of(session, meeting.id)["킥오프"][1] == TAG_STATUS_SUGGESTED
        assert meeting_type_value(session, meeting.id) is None

    def test_grounded_meeting_type_is_used(self, session):
        cat = _category(session, CAT_MEETING_TYPE, kind=KIND_SINGLE, sort=30)
        _option(session, cat, "회고")
        master = load_master(session)
        meeting = _meeting(session)

        picked = classify(
            [{"category": CAT_MEETING_TYPE, "value": "회고"}], [], master,
            transcript="오늘은 회고를 합니다",
        )
        apply_tags(session, meeting.id, picked, transcript="오늘은 회고를 합니다")
        session.commit()

        assert meeting_type_value(session, meeting.id) == "회고"


# ── B-17 전사 힌트 상한 ──────────────────────────────────────────────────────


class TestInitialPrompt:
    def test_first_item_also_respects_the_cap(self, session):
        """첫 항목도 상한을 지킨다 — 예전에는 무조건 담아 224토큰 예산을 넘겼다."""
        products = _category(session, CAT_PRODUCT, sort=20)
        _option(session, products, "가" * 3000)
        master = load_master(session)
        assert build_initial_prompt(master) is None

    def test_fits_within_cap(self, session):
        products = _category(session, CAT_PRODUCT, sort=20)
        for i in range(50):
            _option(session, products, f"제품{i:02d}이름")
        master = load_master(session)
        prompt = build_initial_prompt(master)
        assert prompt is not None
        assert len(prompt) <= INITIAL_PROMPT_MAX_CHARS


# ── 7단계 이월: 참석자 폐기의 흔적 ──────────────────────────────────────────


class TestDroppedParticipantsAreVisible:
    """`DROP_IF_UNGROUNDED`(참석자 폐기)가 로그 한 줄 말고는 흔적을 남기지 않았다.

    제품·프로젝트는 `suggested` 로 사람 눈에 남는데 참석자만 조용히 사라진다.
    **ASR 이 이름을 깨뜨리는 것이 관측된 환경**(`한글과컴퓨터` → `h5`)에서는 실제
    참석자가 유실될 수 있고, 사용자는 그런 일이 있었다는 사실조차 알 수 없다.
    """

    def test_classify_reports_what_it_discarded(self, session):
        cat = _category(session, CAT_PARTICIPANT, sort=10)
        _option(session, cat, "지영")
        _option(session, cat, "데니스")
        master = load_master(session)

        dropped = []
        picked = classify(
            [
                {"category": CAT_PARTICIPANT, "value": "지영"},   # 전사본에 없다
                {"category": CAT_PARTICIPANT, "value": "데니스"},  # 있다
            ],
            [],
            master,
            transcript="데니스가 배포 일정을 정리했습니다",
            dropped_out=dropped,
        )

        assert [a.value for a in picked] == ["데니스"]
        assert dropped == ["지영"], "폐기 사실이 호출자에게 전달되어야 한다"

    def test_out_param_is_optional(self, session):
        """기존 호출부(회귀 테스트 포함)는 그대로 동작한다 — 반환 타입을 바꾸지 않았다."""
        cat = _category(session, CAT_PARTICIPANT, sort=10)
        _option(session, cat, "지영")
        master = load_master(session)
        picked = classify(
            [{"category": CAT_PARTICIPANT, "value": "지영"}], [], master,
            transcript="아무도 이름을 부르지 않았다",
        )
        assert picked == []

    def test_grounded_participants_are_not_reported(self, session):
        cat = _category(session, CAT_PARTICIPANT, sort=10)
        _option(session, cat, "데니스")
        master = load_master(session)
        dropped = []
        classify(
            [{"category": CAT_PARTICIPANT, "value": "데니스"}], [], master,
            transcript="데니스가 말했다", dropped_out=dropped,
        )
        assert dropped == []
