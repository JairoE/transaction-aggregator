"""Guarded owner merge over current migrated subscription evidence."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.models import BankConnection, CardAccount, Owner, Transaction
from app.reporting.domain import Evidence, Frequency, Money
from app.subscriptions.decisions import DecisionCommand, ResolveMergeExclusionCommand
from app.subscriptions.detection import ALGORITHM_VERSION, DetectionConfig, detect
from app.subscriptions.eligibility import to_evidence
from app.subscriptions.grouping import Candidate, Grouping, group
from app.subscriptions.models import (
    Assignment,
    Decision,
    EvidenceVersion,
    Lineage,
    Membership,
    Source,
    State,
    Stream,
)
from app.subscriptions.reconcile import (
    Conflict,
    NotFound,
    apply_decision,
    apply_merge_exclusion_release,
    reconcile,
)
from app.subscriptions.store import load_evidence

DAY = date(2026, 3, 20)
OBSERVED = datetime(2026, 3, 20, 12, tzinfo=UTC)
CANONICAL = ("a-1", "a-2", "a-3")


def _observation(card: str, month: int) -> Evidence:
    return Evidence(
        f"{card}-{month}",
        f"card-{card}",
        "institution",
        date(2026, month, 5),
        1200,
        "USD",
        "explicit",
        None,
        "Streamly",
        "STREAMLY",
        "subscription",
        None,
        OBSERVED,
    )


def _command(*, canonical=CANONICAL, **overrides) -> DecisionCommand:
    fields = {
        "stream_id": "left",
        "version": 0,
        "decision_version": 0,
        "generation": 1,
        "action": "merge",
        "effective_date": DAY,
        "related_id": "right",
        "related_version": 0,
        "canonical_ids": canonical,
    }
    fields.update(overrides)
    return DecisionCommand(**fields)


async def _seed(database) -> None:
    rows = tuple(
        _observation(card, month) for card in ("a", "b") for month in (1, 2, 3)
    )
    predictions = detect(group(rows, DAY), DAY, DetectionConfig())
    assert len(predictions) == 2
    by_card = {p.evidence_ids[0][0]: p for p in predictions}
    assert all(
        p.expected is None and p.frequency is Frequency.MONTHLY for p in predictions
    )
    async with database.session() as session:
        for owner in ("owner", "other"):
            session.add(
                Owner(id=owner, email=f"{owner}@example.org", password_hash="fake")
            )
            session.add(
                State(
                    owner_id=owner,
                    id="state",
                    generation=1,
                    processed_generation=1,
                    decision_version=0,
                    processed_date=DAY,
                    algorithm_version=ALGORITHM_VERSION,
                    config_version=DetectionConfig().version,
                )
            )
        for card, stream_id in (("a", "left"), ("b", "right")):
            prediction = by_card[card]
            session.add(
                Stream(
                    owner_id="owner",
                    id=stream_id,
                    version=0,
                    status="unsupported",
                    prediction_key=prediction.key,
                    kind=prediction.kind.value,
                    confidence=prediction.confidence.value,
                    frequency=prediction.frequency.value,
                    anchor=prediction.anchor,
                    duplicate_keys=list(prediction.duplicate_keys),
                )
            )
        session.add(
            Stream(owner_id="other", id="foreign", version=0, status="unsupported")
        )
        session.add(
            BankConnection(
                id="bank",
                owner_id="owner",
                bank_slug="example",
                institution_id="institution",
                institution_name="Example",
                plaid_environment="sandbox",
                last_successful_sync_at=OBSERVED,
            )
        )
        for card in ("a", "b"):
            session.add(
                CardAccount(
                    id=f"card-{card}",
                    connection_id="bank",
                    plaid_account_id=f"account-{card}",
                    name=f"Card {card}",
                )
            )
        await session.flush()
        for row in rows:
            session.add(
                Transaction(
                    id=f"tx-{row.id}",
                    plaid_transaction_id=row.id,
                    card_account_id=row.card_id,
                    name="Streamly",
                    posted_date=row.posted_date,
                    amount_cents=1200,
                    currency_code="USD",
                    pending=False,
                )
            )
        await session.flush()
        for row in rows:
            session.add(
                Source(
                    id=row.id,
                    owner_id="owner",
                    connection_id="bank",
                    card_id=row.card_id,
                    provider_id=row.id,
                )
            )
        await session.flush()
        for row in rows:
            session.add(
                EvidenceVersion(
                    id=f"version-{row.id}",
                    owner_id="owner",
                    source_id=row.id,
                    valid_from=1,
                    connection_id="bank",
                    card_id=row.card_id,
                    institution_id="institution",
                    posted_date=row.posted_date,
                    amount_cents=1200,
                    currency="USD",
                    currency_source="explicit",
                    merchant="Streamly",
                    descriptor="STREAMLY",
                    category="subscription",
                    observed_at=OBSERVED,
                )
            )
            session.add(
                Membership(
                    id=f"membership-{row.id}",
                    owner_id="owner",
                    stream_id="left" if row.id.startswith("a-") else "right",
                    source_id=row.id,
                    valid_from=1,
                )
            )
        await session.commit()


async def _counts(session) -> tuple[int, int, int, int]:
    result = []
    for model in (Decision, Lineage, Assignment, Membership):
        result.append(
            int(
                await session.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(model.owner_id == "owner")
                )
            )
        )
    return tuple(result)


async def _merged_corrected(
    database,
    corrected_sources=("b-1", "b-2", "b-3"),
    *,
    merchant="Different Vendor",
    amount=1200,
    currency="USD",
) -> None:
    await _seed(database)
    async with database.session() as session:
        await apply_decision(session, "owner", _command())
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 2, decision_version=1)
        await reconcile(
            session,
            "owner",
            2,
            DAY,
            detect(
                group(tuple(to_evidence(row) for row in rows), DAY),
                DAY,
                DetectionConfig(),
            ),
        )
        await session.commit()
    async with database.session() as session:
        for source_id in corrected_sources:
            old = await session.get(EvidenceVersion, ("owner", f"version-{source_id}"))
            assert old is not None
            old.valid_to = 3
            tx = await session.get(Transaction, f"tx-{source_id}")
            assert tx is not None
            tx.amount_cents = amount
            tx.currency_code = currency
            await session.flush()
            session.add(
                EvidenceVersion(
                    id=f"corrected-{source_id}",
                    owner_id="owner",
                    source_id=source_id,
                    valid_from=3,
                    connection_id="bank",
                    card_id=old.card_id,
                    institution_id="institution",
                    posted_date=old.posted_date,
                    amount_cents=amount,
                    currency=currency,
                    currency_source="explicit",
                    merchant=merchant,
                    descriptor=merchant.upper(),
                    category="subscription",
                    observed_at=OBSERVED + timedelta(hours=1),
                )
            )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 3
        await session.commit()


async def _release_command(session, sources=("b-1", "b-2", "b-3"), **overrides):
    left = await session.get(Stream, ("owner", "left"))
    right = await session.get(Stream, ("owner", "right"))
    assert left is not None and right is not None
    fields = {
        "generation": 3,
        "decision_version": 1,
        "survivor_id": "left",
        "survivor_version": left.version,
        "retired_id": "right",
        "retired_version": right.version,
        "evidence_version_ids": tuple(f"corrected-{source}" for source in sources),
        "effective_date": DAY,
    }
    fields.update(overrides)
    return ResolveMergeExclusionCommand(**fields)


@pytest.mark.parametrize(
    "override",
    [
        {"generation": True},
        {"survivor_id": "right"},
        {"evidence_version_ids": ()},
        {"evidence_version_ids": ("same", "same")},
        {"evidence_version_ids": ["version"]},
        {"disposition": "keep_duplicate"},
        {"effective_date": OBSERVED},
    ],
)
def test_merge_release_command_rejects_malformed_shape(override) -> None:
    fields = {
        "generation": 3,
        "decision_version": 1,
        "survivor_id": "left",
        "survivor_version": 2,
        "retired_id": "right",
        "retired_version": 1,
        "evidence_version_ids": ("corrected-b-1",),
        "effective_date": DAY,
    }
    fields.update(override)
    with pytest.raises((TypeError, ValueError)):
        ResolveMergeExclusionCommand(**fields)


async def test_merge_requires_canonical_charges_and_rerun_counts_once(database) -> None:
    await _seed(database)
    async with database.session() as session:
        with pytest.raises(Conflict, match="canonical"):
            await apply_decision(session, "owner", _command(canonical=()))
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (0, 0, 0, 6)
        survivor, retired = await apply_decision(session, "owner", _command())
        assert (survivor.id, survivor.status, survivor.decision_version) == (
            "left",
            "unsupported",
            1,
        )
        assert (retired.id, retired.status) == ("right", "merged")
        state = await session.get(State, ("owner", "state"))
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (2, 1, 1)
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (1, 1, 6, 9)
        assert (await session.get(Stream, ("owner", "right"))).survivor_id == "left"
        assert (await session.get(Stream, ("owner", "left"))).expected_cents is None
        assert (await session.get(State, ("other", "state"))).decision_version == 0
        assignments = (
            await session.scalars(
                select(Assignment).where(Assignment.owner_id == "owner")
            )
        ).all()
        assert {row.source_id for row in assignments if row.action == "exclude"} == {
            "b-1",
            "b-2",
            "b-3",
        }
        assert {row.source_id for row in assignments if row.action == "pin"} == set(
            CANONICAL
        )
        current = await load_evidence(session, "owner", 2, decision_version=1)
        predictions = detect(
            group(tuple(to_evidence(row) for row in current), DAY),
            DAY,
            DetectionConfig(),
        )
        assert len(predictions) == 2
        await reconcile(session, "owner", 2, DAY, predictions)
        await session.commit()
    async with database.session() as session:
        left = await session.get(Stream, ("owner", "left"))
        right = await session.get(Stream, ("owner", "right"))
        assert (left.status, left.expected_cents, left.expected_currency) == (
            "active",
            1200,
            "USD",
        )
        assert right.status == "merged" and right.expected_cents is None
        assert await _counts(session) == (1, 1, 6, 9)


async def test_corrected_excluded_track_can_be_released_for_money_null_review(
    database,
) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=1)
        raw = detect(
            group(tuple(to_evidence(row) for row in rows), DAY), DAY, DetectionConfig()
        )
        with pytest.raises(Conflict, match="excluded source evidence changed"):
            await reconcile(session, "owner", 3, DAY, raw)
        await session.commit()
    async with database.session() as session:
        chosen = await apply_merge_exclusion_release(
            session,
            "owner",
            await _release_command(session),
        )
        assert chosen.id == "left" and chosen.decision_version == 2
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (3, 2, 2)
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=2)
        raw = detect(
            group(tuple(to_evidence(row) for row in rows), DAY), DAY, DetectionConfig()
        )
        await reconcile(session, "owner", 3, DAY, raw)
        await session.commit()
    async with database.session() as session:
        streams = (
            await session.scalars(select(Stream).where(Stream.owner_id == "owner"))
        ).all()
        left = next(row for row in streams if row.id == "left")
        right = next(row for row in streams if row.id == "right")
        review = [row for row in streams if row.id not in {"left", "right"}]
        assert left.expected_cents == 1200 and right.status == "merged"
        assert len(review) == 1
        assert review[0].expected_cents is None and review[0].next_date is None
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "owner", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {row.stream_id for row in members if row.source_id.startswith("a-")} == {
            "left"
        }
        assert {row.stream_id for row in members if row.source_id.startswith("b-")} == {
            review[0].id
        }
        version = review[0].version
        review_id = review[0].id
        assert await _counts(session) == (2, 1, 9, 12)
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=2)
        await reconcile(
            session,
            "owner",
            3,
            DAY,
            detect(
                group(tuple(to_evidence(row) for row in rows), DAY),
                DAY,
                DetectionConfig(),
            ),
        )
        assert (await session.get(Stream, ("owner", review_id))).version == version
        assert await _counts(session) == (2, 1, 9, 12)
        await session.commit()
    async with database.session() as session:
        await apply_decision(
            session,
            "owner",
            DecisionCommand(
                stream_id=review_id,
                version=version,
                decision_version=2,
                generation=3,
                action="confirm",
                effective_date=DAY,
            ),
        )
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=3)
        raw = detect(
            group(tuple(to_evidence(row) for row in rows), DAY), DAY, DetectionConfig()
        )
        await reconcile(session, "owner", 3, DAY, raw)
        await session.commit()
    async with database.session() as session:
        left = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        assert left is not None and review is not None
        assert left.expected_cents == review.expected_cents == 1200
        assert review.next_date is not None


async def test_one_corrected_exclusion_releases_only_its_own_source(database) -> None:
    await _merged_corrected(database, corrected_sources=("b-2",))
    async with database.session() as session:
        await apply_merge_exclusion_release(
            session, "owner", await _release_command(session, ("b-2",))
        )
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=2)
        await reconcile(
            session,
            "owner",
            3,
            DAY,
            detect(
                group(tuple(to_evidence(row) for row in rows), DAY),
                DAY,
                DetectionConfig(),
            ),
        )
        await session.commit()
    async with database.session() as session:
        streams = (
            await session.scalars(select(Stream).where(Stream.owner_id == "owner"))
        ).all()
        review = [row for row in streams if row.id not in {"left", "right"}]
        assert len(review) == 1
        assert review[0].expected_cents is None and review[0].next_date is None
        assert (await session.get(Stream, ("owner", "left"))).expected_cents == 1200
        latest = (
            await session.scalars(
                select(Assignment)
                .where(Assignment.owner_id == "owner")
                .order_by(Assignment.decision_version)
            )
        ).all()
        by_source = {row.source_id: row.action for row in latest}
        assert {by_source[source] for source in ("b-1", "b-3")} == {"exclude"}
        assert by_source["b-2"] == "release"
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "owner", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {row.stream_id for row in members if row.source_id == "b-2"} == {
            review[0].id
        }
        assert {
            row.stream_id for row in members if row.source_id in {"b-1", "b-3"}
        } == {"left"}


async def test_new_charge_joins_released_review_without_changing_canonical_id(
    database,
) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        await apply_merge_exclusion_release(
            session, "owner", await _release_command(session)
        )
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=2)
        await reconcile(
            session,
            "owner",
            3,
            DAY,
            detect(
                group(tuple(to_evidence(row) for row in rows), DAY),
                DAY,
                DetectionConfig(),
            ),
        )
        await session.commit()
    async with database.session() as session:
        review_id = (
            await session.scalars(
                select(Stream.id).where(
                    Stream.owner_id == "owner", Stream.id.not_in(("left", "right"))
                )
            )
        ).one()
        session.add(
            Transaction(
                id="tx-b-4",
                plaid_transaction_id="b-4",
                card_account_id="card-b",
                name="Different Vendor",
                posted_date=date(2026, 4, 5),
                amount_cents=1200,
                currency_code="USD",
                pending=False,
            )
        )
        await session.flush()
        session.add(
            Source(
                id="b-4",
                owner_id="owner",
                connection_id="bank",
                card_id="card-b",
                provider_id="b-4",
            )
        )
        await session.flush()
        session.add(
            EvidenceVersion(
                id="version-b-4",
                owner_id="owner",
                source_id="b-4",
                valid_from=4,
                connection_id="bank",
                card_id="card-b",
                institution_id="institution",
                posted_date=date(2026, 4, 5),
                amount_cents=1200,
                currency="USD",
                currency_source="explicit",
                merchant="Different Vendor",
                descriptor="DIFFERENT VENDOR",
                category="subscription",
                observed_at=OBSERVED + timedelta(days=17),
            )
        )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 4
        await session.commit()
    as_of = date(2026, 4, 20)
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 4, decision_version=2)
        await reconcile(
            session,
            "owner",
            4,
            as_of,
            detect(
                group(tuple(to_evidence(row) for row in rows), as_of),
                as_of,
                DetectionConfig(),
            ),
        )
        await session.commit()
    async with database.session() as session:
        review = await session.get(Stream, ("owner", review_id))
        assert review is not None
        assert review.expected_cents is None and review.next_date is None
        assert (await session.get(Stream, ("owner", "left"))).expected_cents == 1200
        assert (
            await session.scalar(
                select(Membership.stream_id).where(
                    Membership.owner_id == "owner",
                    Membership.source_id == "b-4",
                    Membership.valid_to.is_(None),
                )
            )
        ) == review_id


@pytest.mark.parametrize(
    "override",
    [
        {"generation": 2},
        {"decision_version": 0},
        {"survivor_version": 0},
        {"retired_version": 0},
        {"survivor_id": "foreign"},
        {"retired_id": "foreign"},
        {"effective_date": DAY - timedelta(days=1)},
        {"evidence_version_ids": ("version-b-1", "corrected-b-2", "corrected-b-3")},
        {"evidence_version_ids": ("corrected-b-1",)},
        {"evidence_version_ids": ("corrected-b-1", "corrected-b-2", "version-a-3")},
    ],
)
async def test_merge_release_rejects_stale_foreign_or_partial_choice(
    database, override
) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        command = await _release_command(session, **override)
        with pytest.raises((Conflict, NotFound, ValueError)):
            await apply_merge_exclusion_release(session, "owner", command)
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (3, 2, 1)
        assert await _counts(session) == (1, 1, 6, 9)


@pytest.mark.parametrize(
    ("merchant", "amount", "currency"),
    [
        ("Streamly", 1200, "USD"),
        ("Different Vendor", -1200, "USD"),
        ("Different Vendor", 1200, "XXX"),
    ],
)
async def test_merge_release_rejects_duplicate_or_unsupported_bank_facts(
    database, merchant, amount, currency
) -> None:
    await _merged_corrected(
        database, merchant=merchant, amount=amount, currency=currency
    )
    async with database.session() as session:
        with pytest.raises(Conflict):
            await apply_merge_exclusion_release(
                session, "owner", await _release_command(session)
            )
        await session.commit()


async def test_merge_release_rejects_corrected_canonical_source(database) -> None:
    await _merged_corrected(database, corrected_sources=("a-1", "b-1", "b-2", "b-3"))
    async with database.session() as session:
        with pytest.raises(Conflict):
            await apply_merge_exclusion_release(
                session, "owner", await _release_command(session)
            )
        await session.commit()


async def test_merge_release_rejects_later_competing_assignment(database) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        session.add(
            Decision(
                owner_id="owner",
                stream_id="left",
                version=2,
                action="merge",
                effective_date=DAY,
                confirmed=False,
                dismissed=False,
                cadence_confirmation_pending=False,
            )
        )
        await session.flush()
        session.add(
            Assignment(
                owner_id="owner",
                source_id="b-1",
                stream_id="left",
                decision_version=2,
                action="pin",
            )
        )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.decision_version = 2
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="source choice changed"):
            await apply_merge_exclusion_release(
                session,
                "owner",
                await _release_command(session, decision_version=2),
            )
        await session.commit()


async def test_merge_release_accepts_retired_card_but_rejects_disconnected_bank(
    database,
) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        card = await session.get(CardAccount, "card-b")
        assert card is not None
        card.is_active = False
        await session.commit()
    async with database.session() as session:
        await apply_merge_exclusion_release(
            session, "owner", await _release_command(session)
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict):
            await apply_merge_exclusion_release(
                session,
                "owner",
                await _release_command(session, decision_version=2),
            )
        await session.commit()


async def test_merge_release_rejects_disconnected_bank(database) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        bank = await session.get(BankConnection, "bank")
        assert bank is not None
        bank.lifecycle_status = "removed"
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict):
            await apply_merge_exclusion_release(
                session, "owner", await _release_command(session)
            )
        await session.commit()


async def test_merge_release_rejects_nearby_credit(database) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        session.add(
            Transaction(
                id="tx-credit",
                plaid_transaction_id="credit",
                card_account_id="card-b",
                name="Different Vendor refund",
                posted_date=date(2026, 3, 6),
                amount_cents=-1200,
                currency_code="USD",
                pending=False,
            )
        )
        await session.flush()
        session.add(
            Source(
                id="credit",
                owner_id="owner",
                connection_id="bank",
                card_id="card-b",
                provider_id="credit",
            )
        )
        await session.flush()
        session.add(
            EvidenceVersion(
                id="version-credit",
                owner_id="owner",
                source_id="credit",
                valid_from=3,
                connection_id="bank",
                card_id="card-b",
                institution_id="institution",
                posted_date=date(2026, 3, 6),
                amount_cents=-1200,
                currency="USD",
                currency_source="explicit",
                merchant="Different Vendor",
                descriptor="DIFFERENT VENDOR",
                category="subscription",
                predecessor_id=None,
                observed_at=OBSERVED + timedelta(hours=1),
            )
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict):
            await apply_merge_exclusion_release(
                session, "owner", await _release_command(session)
            )
        await session.commit()


async def test_released_plan_correction_cannot_inherit_prior_confirmation(
    database,
) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        await apply_merge_exclusion_release(
            session, "owner", await _release_command(session)
        )
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=2)
        await reconcile(
            session,
            "owner",
            3,
            DAY,
            detect(
                group(tuple(to_evidence(row) for row in rows), DAY),
                DAY,
                DetectionConfig(),
            ),
        )
        await session.commit()
    async with database.session() as session:
        review = (
            await session.scalars(
                select(Stream).where(
                    Stream.owner_id == "owner", Stream.id.not_in(("left", "right"))
                )
            )
        ).one()
        await apply_decision(
            session,
            "owner",
            DecisionCommand(
                stream_id=review.id,
                version=review.version,
                decision_version=2,
                generation=3,
                action="confirm",
                effective_date=DAY,
            ),
        )
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=3)
        await reconcile(
            session,
            "owner",
            3,
            DAY,
            detect(
                group(tuple(to_evidence(row) for row in rows), DAY),
                DAY,
                DetectionConfig(),
            ),
        )
        await session.commit()
    async with database.session() as session:
        for source_id in ("b-1", "b-2", "b-3"):
            old = await session.get(
                EvidenceVersion, ("owner", f"corrected-{source_id}")
            )
            assert old is not None
            old.valid_to = 4
            session.add(
                EvidenceVersion(
                    id=f"restored-{source_id}",
                    owner_id="owner",
                    source_id=source_id,
                    valid_from=4,
                    connection_id="bank",
                    card_id="card-b",
                    institution_id="institution",
                    posted_date=old.posted_date,
                    amount_cents=1200,
                    currency="USD",
                    currency_source="explicit",
                    merchant="Streamly",
                    descriptor="STREAMLY",
                    category="subscription",
                    observed_at=OBSERVED + timedelta(hours=2),
                )
            )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 4
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 4, decision_version=3)
        with pytest.raises(Conflict, match="released source evidence changed"):
            await reconcile(
                session,
                "owner",
                4,
                DAY,
                detect(
                    group(tuple(to_evidence(row) for row in rows), DAY),
                    DAY,
                    DetectionConfig(),
                ),
            )
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (4, 3, 3)


@pytest.mark.parametrize(
    ("merchant", "amount", "confirm", "changed"),
    [
        ("Third Vendor", 5000, True, True),
        ("Different Vendor", 5000, True, True),
        ("Streamly", 1200, True, True),
        ("Different Vendor", 1200, True, False),
        ("Third Vendor", 5000, False, True),
    ],
)
async def test_released_source_disappears_before_reappearing_with_new_facts(
    database, merchant, amount, confirm, changed
) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        await apply_merge_exclusion_release(
            session, "owner", await _release_command(session)
        )
        await session.commit()

    async def drain(generation: int, decision_version: int) -> None:
        async with database.session() as session:
            rows = await load_evidence(
                session, "owner", generation, decision_version=decision_version
            )
            await reconcile(
                session,
                "owner",
                generation,
                DAY,
                detect(
                    group(tuple(to_evidence(row) for row in rows), DAY),
                    DAY,
                    DetectionConfig(),
                ),
            )
            await session.commit()

    await drain(3, 2)
    async with database.session() as session:
        review = (
            await session.scalars(
                select(Stream).where(
                    Stream.owner_id == "owner", Stream.id.not_in(("left", "right"))
                )
            )
        ).one()
        review_id = review.id
        if confirm:
            await apply_decision(
                session,
                "owner",
                DecisionCommand(
                    stream_id=review.id,
                    version=review.version,
                    decision_version=2,
                    generation=3,
                    action="confirm",
                    effective_date=DAY,
                ),
            )
            await session.commit()
    decision_version = 3 if confirm else 2
    if confirm:
        await drain(3, decision_version)
    async with database.session() as session:
        for source_id in ("b-1", "b-2", "b-3"):
            old = await session.get(
                EvidenceVersion, ("owner", f"corrected-{source_id}")
            )
            assert old is not None
            old.valid_to = 4
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 4
        await session.commit()
    await drain(4, decision_version)
    async with database.session() as session:
        for source_id in ("b-1", "b-2", "b-3"):
            old = await session.get(
                EvidenceVersion, ("owner", f"corrected-{source_id}")
            )
            tx = await session.get(Transaction, f"tx-{source_id}")
            assert old is not None and tx is not None
            tx.amount_cents = amount
            session.add(
                EvidenceVersion(
                    id=f"returned-{source_id}",
                    owner_id="owner",
                    source_id=source_id,
                    valid_from=5,
                    connection_id=old.connection_id,
                    card_id=old.card_id,
                    institution_id=old.institution_id,
                    posted_date=old.posted_date,
                    amount_cents=amount,
                    currency=old.currency,
                    currency_source=old.currency_source,
                    merchant=merchant,
                    descriptor=merchant.upper(),
                    category=old.category,
                    observed_at=OBSERVED + timedelta(days=1),
                )
            )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 5
        await session.commit()
    if changed:
        with pytest.raises(Conflict, match="released source evidence changed"):
            await drain(5, decision_version)
    else:
        await drain(5, decision_version)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        review = await session.get(Stream, ("owner", review_id))
        canonical = await session.get(Stream, ("owner", "left"))
        assert state is not None and review is not None and canonical is not None
        assert state.processed_generation == (4 if changed else 5)
        assert state.decision_version == decision_version
        assert canonical.expected_cents == 1200
        if not changed:
            assert review.expected_cents == (1200 if confirm else None)


async def test_late_merge_release_failure_rolls_back_if_caller_commits(
    database,
) -> None:
    await _merged_corrected(database)
    async with database.session() as session:
        await session.execute(
            text("""CREATE TRIGGER test_reject_merge_release
                BEFORE INSERT ON si_assignments
                WHEN NEW.action = 'release' AND NEW.source_id = 'b-2'
                BEGIN SELECT RAISE(ABORT, 'late release rejection'); END""")
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(IntegrityError, match="late release rejection"):
            await apply_merge_exclusion_release(
                session, "owner", await _release_command(session)
            )
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (1, 1, 6, 9)
        state = await session.get(State, ("owner", "state"))
        left = await session.get(Stream, ("owner", "left"))
        assert state.decision_version == 1 and state.processed_generation == 2
        assert left.expected_cents == 1200


@pytest.mark.parametrize(
    ("corrected_sources", "merchant", "amount", "prior_rerun"),
    [
        (("b-1", "b-2", "b-3"), "Different Vendor", 1200, False),
        (("b-2",), "Different Vendor", 1200, False),
        (("b-2",), "Streamly", 5000, False),
        (("b-1", "b-2", "b-3"), "Different Vendor", 1200, True),
    ],
)
async def test_corrected_excluded_merge_source_stays_pending_review(
    database, corrected_sources, merchant, amount, prior_rerun
) -> None:
    await _seed(database)
    async with database.session() as session:
        await apply_decision(session, "owner", _command())
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 2, decision_version=1)
        await reconcile(
            session,
            "owner",
            2,
            DAY,
            detect(
                group(tuple(to_evidence(row) for row in rows), DAY),
                DAY,
                DetectionConfig(),
            ),
        )
        await session.commit()
    if prior_rerun:
        async with database.session() as session:
            state = await session.get(State, ("owner", "state"))
            assert state is not None
            state.generation = 3
            await session.commit()
        async with database.session() as session:
            rows = await load_evidence(session, "owner", 3, decision_version=1)
            await reconcile(
                session,
                "owner",
                3,
                DAY,
                detect(
                    group(tuple(to_evidence(row) for row in rows), DAY),
                    DAY,
                    DetectionConfig(),
                ),
            )
            await session.commit()
    generation = 4 if prior_rerun else 3
    async with database.session() as session:
        for source_id in corrected_sources:
            old = await session.get(EvidenceVersion, ("owner", f"version-{source_id}"))
            assert old is not None
            old.valid_to = generation
            cached = await session.get(Transaction, f"tx-{source_id}")
            assert cached is not None
            cached.amount_cents = amount
            cached.name = merchant
            await session.flush()
            session.add(
                EvidenceVersion(
                    id=f"corrected-{source_id}",
                    owner_id="owner",
                    source_id=source_id,
                    valid_from=generation,
                    connection_id=old.connection_id,
                    card_id=old.card_id,
                    institution_id=old.institution_id,
                    posted_date=old.posted_date,
                    amount_cents=amount,
                    currency="USD",
                    currency_source="explicit",
                    merchant=merchant,
                    descriptor=merchant.upper(),
                    category="subscription",
                    observed_at=OBSERVED + timedelta(hours=1),
                )
            )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = generation
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", generation, decision_version=1)
        predictions = detect(
            group(tuple(to_evidence(row) for row in rows), DAY), DAY, DetectionConfig()
        )
        assert set(corrected_sources) <= {
            source for prediction in predictions for source in prediction.evidence_ids
        }
        with pytest.raises(Conflict, match="excluded source.*changed"):
            await reconcile(session, "owner", generation, DAY, predictions)
        # A caught conflict must not commit a partial projection.
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        assert state is not None and survivor is not None
        assert (state.generation, state.processed_generation) == (
            generation,
            generation - 1,
        )
        assert (survivor.status, survivor.expected_cents) == ("active", 1200)
        assert await _counts(session) == (1, 1, 6, 9)


async def test_same_facts_excluded_version_remains_one_canonical_charge(
    database,
) -> None:
    await _seed(database)
    async with database.session() as session:
        await apply_decision(session, "owner", _command())
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 2, decision_version=1)
        predictions = detect(
            group(tuple(to_evidence(row) for row in rows), DAY), DAY, DetectionConfig()
        )
        await reconcile(session, "owner", 2, DAY, predictions)
        await session.commit()
    async with database.session() as session:
        old = await session.get(EvidenceVersion, ("owner", "version-b-2"))
        assert old is not None
        old.valid_to = 3
        await session.flush()
        session.add(
            EvidenceVersion(
                id="same-facts-b-2",
                owner_id="owner",
                source_id="b-2",
                valid_from=3,
                connection_id=old.connection_id,
                card_id=old.card_id,
                institution_id=old.institution_id,
                posted_date=old.posted_date,
                amount_cents=old.amount_cents,
                currency=old.currency,
                currency_source=old.currency_source,
                merchant_id=old.merchant_id,
                merchant=old.merchant,
                descriptor=old.descriptor,
                category=old.category,
                predecessor_id=old.predecessor_id,
                observed_at=OBSERVED + timedelta(hours=1),
            )
        )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 3
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=1)
        predictions = detect(
            group(tuple(to_evidence(row) for row in rows), DAY), DAY, DetectionConfig()
        )
        await reconcile(session, "owner", 3, DAY, predictions)
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        assert state is not None and survivor is not None
        assert (state.generation, state.processed_generation) == (3, 3)
        assert (survivor.status, survivor.expected_cents) == ("active", 1200)
        assert await _counts(session) == (1, 1, 6, 9)


@pytest.mark.parametrize(
    ("merchant", "needs_review"),
    [("Different Vendor", True), ("Streamly", False)],
)
async def test_removed_excluded_sources_reappearance_respects_original_facts(
    database, merchant, needs_review
) -> None:
    await _seed(database)
    async with database.session() as session:
        await apply_decision(session, "owner", _command())
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 2, decision_version=1)
        await reconcile(
            session,
            "owner",
            2,
            DAY,
            detect(
                group(tuple(to_evidence(row) for row in rows), DAY),
                DAY,
                DetectionConfig(),
            ),
        )
        await session.commit()
    async with database.session() as session:
        for source_id in ("b-1", "b-2", "b-3"):
            old = await session.get(EvidenceVersion, ("owner", f"version-{source_id}"))
            assert old is not None
            old.valid_to = 3
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 3
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 3, decision_version=1)
        await reconcile(
            session,
            "owner",
            3,
            DAY,
            detect(
                group(tuple(to_evidence(row) for row in rows), DAY),
                DAY,
                DetectionConfig(),
            ),
        )
        await session.commit()
    async with database.session() as session:
        for source_id in ("b-1", "b-2", "b-3"):
            old = await session.get(EvidenceVersion, ("owner", f"version-{source_id}"))
            assert old is not None
            session.add(
                EvidenceVersion(
                    id=f"returned-{source_id}",
                    owner_id="owner",
                    source_id=source_id,
                    valid_from=4,
                    connection_id=old.connection_id,
                    card_id=old.card_id,
                    institution_id=old.institution_id,
                    posted_date=old.posted_date,
                    amount_cents=old.amount_cents,
                    currency=old.currency,
                    currency_source=old.currency_source,
                    merchant=merchant,
                    descriptor=merchant.upper(),
                    category=old.category,
                    observed_at=OBSERVED + timedelta(hours=1),
                )
            )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 4
        await session.commit()
    async with database.session() as session:
        rows = await load_evidence(session, "owner", 4, decision_version=1)
        predictions = detect(
            group(tuple(to_evidence(row) for row in rows), DAY), DAY, DetectionConfig()
        )
        assert len(predictions) == 2
        if needs_review:
            with pytest.raises(Conflict, match="excluded source.*changed"):
                await reconcile(session, "owner", 4, DAY, predictions)
        else:
            await reconcile(session, "owner", 4, DAY, predictions)
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        assert state is not None and survivor is not None
        assert (state.generation, state.processed_generation) == (
            4,
            3 if needs_review else 4,
        )
        assert (survivor.status, survivor.expected_cents) == ("active", 1200)
        assert await _counts(session) == (1, 1, 6, 9)


async def test_canonical_charge_can_come_from_retired_stream_and_card(database) -> None:
    await _seed(database)
    async with database.session() as session:
        card = await session.get(CardAccount, "card-b")
        card.is_active = False  # Retired card history remains on an active bank.
        await session.commit()
    async with database.session() as session:
        await apply_decision(
            session, "owner", _command(canonical=("b-1", "b-2", "b-3"))
        )
        await session.commit()
    async with database.session() as session:
        choices = (
            await session.scalars(
                select(Assignment).where(Assignment.owner_id == "owner")
            )
        ).all()
        assert {row.source_id for row in choices if row.action == "exclude"} == set(
            CANONICAL
        )
        visible = await load_evidence(session, "owner", 2, decision_version=1)
        predictions = detect(
            group(tuple(to_evidence(row) for row in visible), DAY),
            DAY,
            DetectionConfig(),
        )
        await reconcile(session, "owner", 2, DAY, predictions)
        await session.commit()
    async with database.session() as session:
        left = await session.get(Stream, ("owner", "left"))
        assert (left.expected_cents, left.expected_currency) == (1200, "USD")
        assert (await session.get(Stream, ("owner", "right"))).status == "merged"


async def test_single_detector_candidate_refits_after_duplicate_exclusion(
    database,
) -> None:
    from app.subscriptions.reconcile import _combine_owner_merges

    await _seed(database)
    async with database.session() as session:
        current = await load_evidence(session, "owner", 1, decision_version=0)
        all_rows = tuple(to_evidence(row) for row in current)
        candidate = Candidate("all", all_rows, ())
        prediction = detect(
            Grouping((candidate,), (), (), (), DAY), DAY, DetectionConfig()
        )[0]
        assert set(prediction.evidence_ids) == {row.source_id for row in current}
        assert prediction.expected is None
        (combined,) = _combine_owner_merges(
            (prediction,),
            {source: "left" for source in CANONICAL},
            {"b-1", "b-2", "b-3"},
            {row.source_id: row for row in current},
            DAY,
        )
        assert set(combined.evidence_ids) == set(CANONICAL)
        assert combined.expected.currency == "USD" and combined.expected.cents == 1200


async def test_merge_rejects_oscillating_canonical_cards(database) -> None:
    await _seed(database)
    async with database.session() as session:
        with pytest.raises(Conflict, match="supported spend"):
            await apply_decision(
                session, "owner", _command(canonical=("a-1", "b-2", "a-3"))
            )
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (0, 0, 0, 6)


async def test_merge_rejects_disconnected_bank_and_unallocated_credit(database) -> None:
    await _seed(database)
    async with database.session() as session:
        bank = await session.get(BankConnection, "bank")
        bank.lifecycle_status = "removed"
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="detector tracks"):
            await apply_decision(session, "owner", _command())
        await session.commit()
    async with database.session() as session:
        bank = await session.get(BankConnection, "bank")
        bank.lifecycle_status = "active"
        session.add(
            Transaction(
                id="tx-credit",
                plaid_transaction_id="credit",
                card_account_id="card-b",
                name="Streamly credit",
                posted_date=date(2026, 3, 7),
                amount_cents=-1200,
                currency_code="USD",
                pending=False,
            )
        )
        await session.flush()
        session.add(
            Source(
                id="credit",
                owner_id="owner",
                connection_id="bank",
                card_id="card-b",
                provider_id="credit",
            )
        )
        await session.flush()
        session.add(
            EvidenceVersion(
                id="version-credit",
                owner_id="owner",
                source_id="credit",
                valid_from=1,
                connection_id="bank",
                card_id="card-b",
                institution_id="institution",
                posted_date=date(2026, 3, 7),
                amount_cents=-1200,
                currency="USD",
                currency_source="explicit",
                merchant="Streamly",
                descriptor="STREAMLY CREDIT",
                category="subscription",
                observed_at=OBSERVED,
            )
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="credit"):
            await apply_decision(session, "owner", _command())
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (0, 0, 0, 6)


@pytest.mark.parametrize(
    "overrides",
    (
        {"canonical": ("version-a-1", "a-2", "a-3")},
        {"canonical": ("a-1", "a-1")},
        {"canonical": ("a-1", "a-2")},
        {"version": 1},
        {"related_version": 1},
        {"generation": 2},
        {"decision_version": 1},
        {"related_id": "foreign"},
        {"name": "Override"},
    ),
)
async def test_merge_rejects_bad_choices_and_fences_without_partial_commit(
    database, overrides
) -> None:
    await _seed(database)
    async with database.session() as session:
        with pytest.raises((ValueError, Conflict, LookupError)):
            await apply_decision(session, "owner", _command(**overrides))
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (0, 0, 0, 6)
        state = await session.get(State, ("owner", "state"))
        assert (state.generation, state.decision_version) == (1, 0)
        assert (await session.get(Stream, ("owner", "right"))).status == "unsupported"


async def test_merge_rejects_conflicting_manual_decisions(database) -> None:
    await _seed(database)
    async with database.session() as session:
        session.add(
            Decision(
                owner_id="owner",
                stream_id="left",
                version=1,
                action="edit",
                effective_date=DAY,
                name="Owner label",
                confirmed=False,
                dismissed=False,
                cadence_confirmation_pending=False,
            )
        )
        state = await session.get(State, ("owner", "state"))
        state.decision_version = 1
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="owner decisions"):
            await apply_decision(session, "owner", _command(decision_version=1))
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (1, 0, 0, 6)


async def test_merge_records_explicit_choice_for_conflicting_owner_names(
    database,
) -> None:
    await _seed(database)
    async with database.session() as session:
        await apply_decision(
            session,
            "owner",
            DecisionCommand("left", 0, 0, 1, "edit", DAY, name="First name"),
        )
        await session.commit()
    async with database.session() as session:
        await apply_decision(
            session,
            "owner",
            DecisionCommand("right", 0, 1, 1, "edit", DAY, name="Second name"),
        )
        await session.commit()
    async with database.session() as session:
        await apply_decision(
            session,
            "owner",
            _command(
                version=1,
                related_version=1,
                decision_version=2,
                name="Unified name",
            ),
        )
        await session.commit()
    async with database.session() as session:
        row = await session.scalar(
            select(Decision)
            .where(Decision.owner_id == "owner")
            .order_by(Decision.version.desc())
            .limit(1)
        )
        assert (row.version, row.action, row.stream_id, row.name) == (
            3,
            "merge",
            "left",
            "Unified name",
        )
        assert await _counts(session) == (3, 1, 6, 9)


async def test_merge_resolution_cannot_override_raw_currency(database) -> None:
    await _seed(database)
    async with database.session() as session:
        await apply_decision(
            session,
            "owner",
            DecisionCommand("left", 0, 0, 1, "edit", DAY, expected=Money("USD", 1400)),
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="owner decisions"):
            await apply_decision(
                session, "owner", _command(decision_version=1, version=1)
            )
        with pytest.raises(Conflict, match="raw cadence or currency"):
            await apply_decision(
                session,
                "owner",
                _command(decision_version=1, version=1, expected=Money("EUR", 1400)),
            )
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (1, 0, 0, 6)


async def test_merge_rejects_conflicting_confirmation_provenance(database) -> None:
    await _seed(database)
    async with database.session() as session:
        for stream_id, version, anchor in (
            ("left", 1, date(2026, 1, 5)),
            ("right", 2, date(2026, 1, 6)),
        ):
            session.add(
                Decision(
                    owner_id="owner",
                    stream_id=stream_id,
                    version=version,
                    action="confirm",
                    effective_date=DAY,
                    confirmed=True,
                    dismissed=False,
                    cadence_confirmation_pending=False,
                    confirmed_frequency="monthly",
                    confirmed_currency="USD",
                    confirmed_anchor=anchor,
                )
            )
        state = await session.get(State, ("owner", "state"))
        state.decision_version = 2
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="owner decisions"):
            await apply_decision(session, "owner", _command(decision_version=2))
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (2, 0, 0, 6)


async def test_cached_session_cannot_merge_after_another_writer(database) -> None:
    await _seed(database)
    async with database.session() as stale:
        await stale.get(State, ("owner", "state"))
        await stale.get(Stream, ("owner", "left"))
        async with database.session() as current:
            await apply_decision(current, "owner", _command())
            await current.commit()
        with pytest.raises(Conflict, match="owner subscription version"):
            await apply_decision(stale, "owner", _command())
        await stale.commit()
    async with database.session() as session:
        assert await _counts(session) == (1, 1, 6, 9)


async def test_merge_rejects_existing_reverse_lineage(database) -> None:
    await _seed(database)
    async with database.session() as session:
        session.add(
            Decision(
                owner_id="owner",
                stream_id="right",
                version=1,
                action="merge",
                effective_date=DAY,
                confirmed=False,
                dismissed=False,
                cadence_confirmation_pending=False,
            )
        )
        await session.flush()
        session.add(
            Lineage(
                owner_id="owner", parent_id="left", child_id="right", decision_version=1
            )
        )
        state = await session.get(State, ("owner", "state"))
        state.decision_version = 1
        await session.commit()
    async with database.session() as session:
        with pytest.raises(ValueError, match="lineage cycle"):
            await apply_decision(session, "owner", _command(decision_version=1))
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (1, 1, 0, 6)


async def test_late_constraint_failure_rolls_back_entire_merge_savepoint(
    database,
) -> None:
    await _seed(database)
    async with database.session() as session:
        session.add(
            Decision(
                owner_id="owner",
                stream_id="left",
                version=1,
                action="merge",
                effective_date=DAY,
                confirmed=False,
                dismissed=False,
                cadence_confirmation_pending=False,
            )
        )
        await session.flush()
        session.add(
            Lineage(
                owner_id="owner", parent_id="right", child_id="left", decision_version=1
            )
        )
        state = await session.get(State, ("owner", "state"))
        state.decision_version = 1
        await session.commit()
    async with database.session() as session:
        with pytest.raises(IntegrityError):
            await apply_decision(session, "owner", _command(decision_version=1))
        await session.commit()
    async with database.session() as session:
        assert await _counts(session) == (1, 1, 0, 6)
        state = await session.get(State, ("owner", "state"))
        assert (state.generation, state.decision_version) == (1, 1)
