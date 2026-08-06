"""시드 태그 마스터의 idempotency 와 경합 내성 (PRD 10.1).

G2 2회차에서 `spec-reviewer` 와 `resource-sentinel` 이 **독립적으로** 같은 결함을
지적했다: 볼륨을 새로 만든 직후 api 와 worker 가 동시에 첫 부팅하면 둘 다
`_seeded()` 에서 "비어 있다"를 보고 같은 5개 카테고리를 넣으려 든다. 진 쪽은
`TagCategory.name` 의 UNIQUE 에 걸리는데, 그 예외가 api 의 lifespan 까지 올라가면
`restart:` 정책이 없는 컨테이너가 그대로 죽는다.
"""

from __future__ import annotations

from sqlalchemy import func, select

from app import seed as seed_mod
from app.models import CAT_MEETING_TYPE, TagCategory, TagOption
from app.seed import SEED_CATEGORIES, seed_tags


class TestSeedIdempotency:
    def test_first_boot_creates_the_prd_master(self, session):
        out = seed_tags(session)

        assert out == {"categories": 5, "options": 6}  # PRD 10.1 표
        names = list(
            session.scalars(select(TagCategory.name).order_by(TagCategory.sort))
        )
        assert names == [name for name, _, _, _ in SEED_CATEGORIES]

    def test_second_boot_changes_nothing(self, session):
        seed_tags(session)
        assert seed_tags(session) == {"categories": 0, "options": 0}
        assert session.scalar(select(func.count()).select_from(TagCategory)) == 5

    def test_a_deleted_seed_option_does_not_come_back(self, session):
        """사용자가 지운 `회고` 가 재기동으로 되살아나면 안 된다."""
        seed_tags(session)
        removed = session.scalar(
            select(TagOption).where(TagOption.value == "회고")
        )
        session.delete(removed)
        session.commit()

        seed_tags(session)

        values = set(session.scalars(select(TagOption.value)))
        assert "회고" not in values
        assert len(values) == 5


class TestSeedRace:
    """api·worker 동시 첫 부팅 — 진 쪽이 예외를 올리면 그 컨테이너가 죽는다."""

    def test_losing_the_race_is_treated_as_already_seeded(self, session, monkeypatch):
        # 이긴 쪽이 먼저 커밋한 상태를 만든다.
        seed_tags(session)

        # 진 쪽 재현: 자기 스냅숏에서는 아직 비어 보였으므로 `_seeded()` 가 False 다.
        # 이 stub 이 없으면 두 번째 호출이 "이미 시드됨"으로 빠져나가 경합 경로를
        # 타지 않는다 — 실제로 그 함정에 한 번 빠져서 이 테스트를 만들었다.
        monkeypatch.setattr(seed_mod, "_seeded", lambda _s: False)

        out = seed_tags(session)  # IntegrityError 가 올라오면 여기서 실패한다

        assert out == {"categories": 0, "options": 0}
        assert session.scalar(select(func.count()).select_from(TagCategory)) == 5

    def test_the_race_fires_at_flush_not_commit(self, session, monkeypatch):
        """UNIQUE 위반 지점을 고정한다.

        `seed_tags` 는 id 를 확정하려고 카테고리마다 `flush()` 한다. 따라서 충돌은
        commit 이 아니라 **첫 카테고리의 flush** 에서 터진다. try 가 commit 만
        감싸고 있으면 이 테스트가 IntegrityError 로 실패한다.
        """
        seed_tags(session)
        monkeypatch.setattr(seed_mod, "_seeded", lambda _s: False)

        commits: list[int] = []
        original_commit = session.commit
        monkeypatch.setattr(
            session, "commit", lambda: (commits.append(1), original_commit())[1]
        )

        assert seed_tags(session) == {"categories": 0, "options": 0}
        assert commits == [], "commit 에 도달하기 전에 flush 가 먼저 걸려야 한다"

    def test_the_winner_master_survives_intact(self, session, monkeypatch):
        seed_tags(session)
        monkeypatch.setattr(seed_mod, "_seeded", lambda _s: False)
        seed_tags(session)

        meeting_type = session.scalar(
            select(TagCategory).where(TagCategory.name == CAT_MEETING_TYPE)
        )
        options = list(
            session.scalars(
                select(TagOption.value).where(
                    TagOption.category_id == meeting_type.id
                )
            )
        )
        assert sorted(options) == sorted(
            ["주간 정례", "스프린트 계획", "회고", "디자인 리뷰", "이슈 대응", "킥오프"]
        )
