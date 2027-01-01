"""A guarded owner split survives a real grouped detector rerun."""

from dataclasses import replace
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.models import BankConnection, CardAccount, Transaction
from app.reporting.domain import Frequency, Money
from app.subscriptions.decisions import (
    DecisionCommand,
    SplitPart,
    SplitSourceResolutionCommand,
)
from app.subscriptions.models import (
    Assignment,
    Decision,
    EvidenceVersion,
    Lineage,
    Membership,
    State,
    Stream,
)
from app.subscriptions.reconcile import (
    Conflict,
    apply_decision,
    apply_split_source_resolution,
    reconcile,
)
from tests.services.test_si_reconcile import (
    add_charge,
    clear_external_database_url as clear_external_database_url,
    detected,
    sample as sample,
)

AS_OF = date(2026, 2, 10)
EVEN = ("version-weekly-0", "version-weekly-2", "version-weekly-4")
ODD = ("version-weekly-1", "version-weekly-3", "version-weekly-5")


async def _seed_weekly(sample):
    for index in range(6):
        await add_charge(
            sample,
            f"weekly-{index}",
            date(2026, 1, 5) + timedelta(days=7 * index),
        )
    (weekly,) = await detected(sample, 1, AS_OF)
    assert weekly.frequency is Frequency.WEEKLY
    assert len(weekly.evidence_ids) == 6
    (created,) = await reconcile(sample, "a", 1, AS_OF, (weekly,))
    await sample.commit()
    return created


def _command(created, *, parts=None, **overrides):
    fields = {
        "stream_id": created.id,
        "version": created.version,
        "decision_version": 0,
        "generation": 1,
        "action": "split",
        "effective_date": AS_OF,
        "parts": parts
        if parts is not None
        else (
            SplitPart(EVEN, retain_id=True, confirmed=True, dismissed=False),
            SplitPart(ODD, confirmed=True, dismissed=False),
        ),
    }
    fields.update(overrides)
    return DecisionCommand(**fields)


async def _count(session, model):
    return int(
        await session.scalar(
            select(func.count()).select_from(model).where(model.owner_id == "a")
        )
    )


@pytest.mark.asyncio
async def test_split_real_group_into_two_biweekly_plans(sample, database):
    created = await _seed_weekly(sample)
    command = _command(created)
    async with database.session() as session:
        result = await apply_decision(session, "a", command)
        assert len(result) == 2
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (
            2,
            1,
            2,
        )
        await session.commit()

    async with database.session() as session:
        predictions = await detected(session, 2, AS_OF)
        assert len(predictions) == 1 and predictions[0].frequency is Frequency.WEEKLY
        await reconcile(session, "a", 2, AS_OF, predictions)
        await session.commit()

    async with database.session() as session:
        streams = (
            await session.scalars(select(Stream).where(Stream.owner_id == "a"))
        ).all()
        assert len(streams) == 2
        assert {stream.frequency for stream in streams} == {"biweekly"}
        assert {stream.expected_cents for stream in streams} == {1200}
        assert all(stream.next_date is not None for stream in streams)
        memberships = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert len(memberships) == 6
        assert len({row.source_id for row in memberships}) == 6
        assert {row.stream_id for row in memberships} == {
            stream.id for stream in streams
        }
        assert (
            len(
                (
                    await session.scalars(
                        select(Decision).where(Decision.owner_id == "a")
                    )
                ).all()
            )
            == 2
        )
        assert (
            len(
                (
                    await session.scalars(
                        select(Assignment).where(Assignment.owner_id == "a")
                    )
                ).all()
            )
            == 6
        )
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()


@pytest.mark.asyncio
async def test_split_retained_part_may_be_last_and_lineage_uses_parent_decision(
    sample, database
):
    created = await _seed_weekly(sample)
    parts = (
        SplitPart(ODD, confirmed=False, dismissed=True),
        SplitPart(EVEN, retain_id=True, confirmed=True, dismissed=False),
    )
    async with database.session() as session:
        children = await apply_decision(session, "a", _command(created, parts=parts))
        assert children[1].id == created.id
        await session.commit()
    async with database.session() as session:
        lineage = (
            await session.scalars(select(Lineage).where(Lineage.owner_id == "a"))
        ).one()
        parent_decision = await session.scalar(
            select(Decision).where(
                Decision.owner_id == "a", Decision.stream_id == created.id
            )
        )
        assert lineage.decision_version == parent_decision.version == 2
        assert await _count(session, Decision) == 2
        assert await _count(session, Assignment) == 6


@pytest.mark.asyncio
async def test_single_purchase_child_stays_money_null_until_supported(sample, database):
    created = await _seed_weekly(sample)
    parts = (
        SplitPart((EVEN[0],), retain_id=True, confirmed=False, dismissed=False),
        SplitPart(
            (ODD[0], EVEN[1], ODD[1], EVEN[2], ODD[2]),
            confirmed=True,
            dismissed=False,
        ),
    )
    async with database.session() as session:
        with pytest.raises(Conflict, match="supported recurrence"):
            await apply_decision(
                session,
                "a",
                _command(
                    created,
                    parts=(
                        SplitPart(
                            (EVEN[0],),
                            retain_id=True,
                            confirmed=True,
                            dismissed=False,
                        ),
                        parts[1],
                    ),
                ),
            )
        children = await apply_decision(session, "a", _command(created, parts=parts))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        one = await session.get(Stream, ("a", created.id))
        recurring = await session.get(Stream, ("a", children[1].id))
        assert one.expected_cents is None and one.next_date is None
        assert recurring.expected_cents == 1200 and recurring.next_date is not None


@pytest.mark.asyncio
async def test_split_replaces_parent_confirmation_with_explicit_child_choices(
    sample, database
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        (confirmed,) = await apply_decision(
            session,
            "a",
            DecisionCommand(created.id, created.version, 0, 1, "confirm", AS_OF),
        )
        await session.commit()
    parts = (
        SplitPart(
            EVEN,
            retain_id=True,
            confirmed=True,
            dismissed=False,
            name="First plan",
            frequency=Frequency.BIWEEKLY,
            expected=Money("USD", 1300),
        ),
        SplitPart(ODD, confirmed=False, dismissed=True),
    )
    async with database.session() as session:
        children = await apply_decision(
            session, "a", _command(confirmed, decision_version=1, parts=parts)
        )
        await session.commit()
    async with database.session() as session:
        prior, retained, dismissed = (
            await session.scalars(
                select(Decision)
                .where(Decision.owner_id == "a")
                .order_by(Decision.version)
            )
        ).all()
        assert (prior.version, prior.confirmed_frequency) == (1, "weekly")
        assert retained.stream_id == created.id
        assert (
            retained.confirmed_frequency,
            retained.confirmed_currency,
            retained.name,
            retained.expected_cents,
        ) == ("biweekly", "USD", "First plan", 1300)
        assert dismissed.stream_id == children[1].id
        assert dismissed.dismissed and not dismissed.confirmed
        assert dismissed.name is None and dismissed.expected_cents is None


@pytest.mark.asyncio
async def test_split_rejects_partial_stale_foreign_and_unowned_partitions(
    sample, database
):
    created = await _seed_weekly(sample)
    cases = (
        _command(
            created,
            parts=(
                SplitPart(EVEN[:2], retain_id=True, confirmed=True, dismissed=False),
                SplitPart(ODD, confirmed=True, dismissed=False),
            ),
        ),
        _command(
            created,
            parts=(
                SplitPart(EVEN, retain_id=True, confirmed=True, dismissed=False),
                SplitPart(ODD[:-1] + (EVEN[0],), confirmed=True, dismissed=False),
            ),
        ),
        _command(
            created,
            parts=(
                SplitPart(EVEN, retain_id=True, confirmed=True, dismissed=False),
                SplitPart(
                    ODD[:-1] + ("version-foreign",), confirmed=True, dismissed=False
                ),
            ),
        ),
        _command(created, version=created.version + 1),
        _command(created, generation=2),
        _command(
            created,
            parts=(
                SplitPart(EVEN, confirmed=True, dismissed=False),
                SplitPart(ODD, confirmed=True, dismissed=False),
            ),
        ),
        _command(
            created,
            parts=(
                SplitPart(EVEN, retain_id=True, confirmed=None, dismissed=False),
                SplitPart(ODD, confirmed=True, dismissed=False),
            ),
        ),
    )
    async with database.session() as session:
        for command in cases:
            with pytest.raises((ValueError, Conflict)):
                await apply_decision(session, "a", command)
        with pytest.raises(Conflict):
            await apply_decision(session, "b", _command(created))
        await session.commit()
    async with database.session() as session:
        assert await _count(session, Decision) == 0
        assert await _count(session, Lineage) == 0
        assert await _count(session, Assignment) == 0
        assert await _count(session, Membership) == 6


@pytest.mark.asyncio
async def test_retired_card_history_remains_split_eligible_but_disconnected_bank_does_not(
    sample, database
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        card = await session.get(CardAccount, "card-a")
        card.is_active = False
        await session.commit()
    async with database.session() as session:
        assert len(await apply_decision(session, "a", _command(created))) == 2
        await session.rollback()
    async with database.session() as session:
        bank = await session.get(BankConnection, "bank-a")
        bank.lifecycle_status = "disconnected"
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="current undisputed detector track"):
            await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        assert await _count(session, Decision) == 0
        assert await _count(session, Stream) == 1


@pytest.mark.asyncio
async def test_cached_owner_state_cannot_split_after_another_writer(sample, database):
    created = await _seed_weekly(sample)
    async with database.session() as stale:
        await stale.scalar(select(State).where(State.owner_id == "a"))
        await stale.get(Stream, ("a", created.id))
        async with database.session() as current:
            await apply_decision(current, "a", _command(created))
            await current.commit()
        with pytest.raises(Conflict, match="owner subscription version"):
            await apply_decision(stale, "a", _command(created))
        await stale.commit()
    async with database.session() as session:
        assert await _count(session, Decision) == 2
        assert await _count(session, Lineage) == 1


@pytest.mark.asyncio
async def test_corrected_source_keeps_its_child_and_loses_unsafe_money(
    sample, database
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        children = await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        prior = await session.get(EvidenceVersion, ("a", EVEN[0]))
        prior.valid_to = 3
        session.add(
            EvidenceVersion(
                owner_id="a",
                id="corrected-weekly-0",
                source_id="weekly-0",
                valid_from=3,
                connection_id=prior.connection_id,
                card_id=prior.card_id,
                institution_id=prior.institution_id,
                posted_date=prior.posted_date,
                amount_cents=prior.amount_cents,
                currency=prior.currency,
                currency_source=prior.currency_source,
                merchant_id="entity-other",
                merchant="Other",
                descriptor="Other",
                category=prior.category,
                observed_at=prior.observed_at,
            )
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    async with database.session() as session:
        predictions = await detected(session, 3, AS_OF)
        await reconcile(session, "a", 3, AS_OF, predictions)
        await session.commit()
    async with database.session() as session:
        retained = await session.get(Stream, ("a", created.id))
        other = await session.get(Stream, ("a", children[1].id))
        assert retained.expected_cents is None and retained.next_date is None
        assert other.expected_cents == 1200
        membership = await session.scalar(
            select(Membership).where(
                Membership.owner_id == "a",
                Membership.source_id == "weekly-0",
                Membership.valid_to.is_(None),
            )
        )
        assert membership.stream_id == created.id


@pytest.mark.parametrize(
    ("merchant", "amount", "absences", "blocked"),
    (
        ("Other Vendor", 5000, 1, True),
        ("Other Vendor", 1200, 1, True),
        ("Studio", 5000, 2, True),
        ("Studio", 1200, 1, False),
    ),
)
@pytest.mark.asyncio
async def test_split_child_return_after_absence_requires_original_bank_facts(
    sample, database, merchant, amount, absences, blocked
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        children = await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()

    cutoff = date(2026, 2, 17)
    for absent_generation in range(3, 3 + absences):
        async with database.session() as session:
            if absent_generation == 3:
                for version_id in EVEN:
                    prior = await session.get(EvidenceVersion, ("a", version_id))
                    prior.valid_to = 3
            state = await session.scalar(select(State).where(State.owner_id == "a"))
            state.generation = absent_generation
            await session.commit()
        async with database.session() as session:
            await reconcile(
                session,
                "a",
                absent_generation,
                cutoff,
                await detected(session, absent_generation, cutoff),
            )
            await session.commit()

    return_generation = 3 + absences
    async with database.session() as session:
        retained_before = await session.get(Stream, ("a", created.id))
        retained_snapshot = (
            retained_before.status,
            retained_before.expected_cents,
            retained_before.next_date,
            retained_before.version,
        )
        before = tuple(
            [
                await _count(session, model)
                for model in (Stream, Membership, Decision, Assignment, Lineage)
            ]
        )
        for version_id in EVEN:
            old = await session.get(EvidenceVersion, ("a", version_id))
            source_id = old.source_id
            tx = await session.get(Transaction, "tx-" + source_id)
            tx.amount_cents = amount
            tx.name = merchant
            session.add(
                EvidenceVersion(
                    owner_id="a",
                    id="returned-" + source_id,
                    source_id=source_id,
                    valid_from=return_generation,
                    connection_id=old.connection_id,
                    card_id=old.card_id,
                    institution_id=old.institution_id,
                    posted_date=old.posted_date,
                    amount_cents=amount,
                    currency=old.currency,
                    currency_source=old.currency_source,
                    merchant_id=f"entity-{merchant.lower().replace(' ', '-')}",
                    merchant=merchant,
                    descriptor=merchant,
                    category=old.category,
                    observed_at=old.observed_at,
                )
            )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = return_generation
        await session.commit()

    async with database.session() as session:
        raw = await detected(session, return_generation, cutoff)
        if merchant == "Other Vendor" and amount == 5000:
            assert any(p.expected == Money("USD", 5000) for p in raw)
        if blocked:
            with pytest.raises(Conflict, match="split source evidence changed"):
                await reconcile(session, "a", return_generation, cutoff, raw)
            await session.rollback()
        else:
            await reconcile(session, "a", return_generation, cutoff, raw)
            await session.commit()

    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        retained = await session.get(Stream, ("a", created.id))
        sibling = await session.get(Stream, ("a", children[1].id))
        assert (state.generation, state.decision_version) == (return_generation, 2)
        assert state.processed_generation == (
            return_generation - 1 if blocked else return_generation
        )
        assert retained.id != sibling.id
        assert sibling.expected_cents == 1200
        if blocked:
            assert (
                retained.status,
                retained.expected_cents,
                retained.next_date,
                retained.version,
            ) == retained_snapshot
            assert retained.status == "unsupported" and retained.next_date is None
        else:
            assert retained.expected_cents == 1200 and retained.status == "active"
        counts = tuple(
            [
                await _count(session, model)
                for model in (Stream, Membership, Decision, Assignment, Lineage)
            ]
        )
        if blocked:
            assert counts == before
        else:
            assert counts == (2, before[1] + 3, 2, 6, 1)
            versions = (retained.version, sibling.version)
            await reconcile(
                session,
                "a",
                return_generation,
                cutoff,
                await detected(session, return_generation, cutoff),
            )
            await session.commit()
            assert (retained.version, sibling.version) == versions
            assert counts == tuple(
                [
                    await _count(session, model)
                    for model in (Stream, Membership, Decision, Assignment, Lineage)
                ]
            )


@pytest.mark.asyncio
async def test_exact_excludes_recover_changed_split_return_after_absence(
    sample, database
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        children = await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()

    cutoff = date(2026, 2, 17)
    async with database.session() as session:
        for version_id in EVEN:
            old = await session.get(EvidenceVersion, ("a", version_id))
            old.valid_to = 3
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        await session.commit()

    async with database.session() as session:
        for version_id in EVEN:
            old = await session.get(EvidenceVersion, ("a", version_id))
            source_id = old.source_id
            tx = await session.get(Transaction, "tx-" + source_id)
            tx.name = "Other Vendor"
            tx.amount_cents = 5000
            session.add(
                EvidenceVersion(
                    owner_id="a",
                    id="review-" + source_id,
                    source_id=source_id,
                    valid_from=4,
                    connection_id=old.connection_id,
                    card_id=old.card_id,
                    institution_id=old.institution_id,
                    posted_date=old.posted_date,
                    amount_cents=5000,
                    currency=old.currency,
                    currency_source=old.currency_source,
                    merchant_id="entity-other-vendor",
                    merchant="Other Vendor",
                    descriptor="Other Vendor",
                    category=old.category,
                    observed_at=old.observed_at,
                )
            )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 4
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="split source evidence changed"):
            await reconcile(session, "a", 4, cutoff, await detected(session, 4, cutoff))
        await session.rollback()

    for source_id in ("weekly-0", "weekly-2", "weekly-4"):
        async with database.session() as session:
            state = await session.scalar(select(State).where(State.owner_id == "a"))
            parent = await session.get(Stream, ("a", created.id))
            command = SplitSourceResolutionCommand(
                generation=4,
                decision_version=state.decision_version,
                split_parent_id=created.id,
                split_parent_version=parent.version,
                evidence_version_id="review-" + source_id,
                effective_date=cutoff,
                disposition="exclude",
            )
            await apply_split_source_resolution(session, "a", command)
            await session.commit()

    async with database.session() as session:
        await reconcile(session, "a", 4, cutoff, await detected(session, 4, cutoff))
        await session.commit()
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        retained = await session.get(Stream, ("a", created.id))
        sibling = await session.get(Stream, ("a", children[1].id))
        assert (state.generation, state.processed_generation) == (4, 4)
        assert state.decision_version == 5
        assert retained.expected_cents is None
        assert sibling.expected_cents == 1200
        assert await _count(session, Stream) == 2
        assert await _count(session, Lineage) == 1
        for source_id in ("weekly-0", "weekly-2", "weekly-4"):
            latest = await session.scalar(
                select(Assignment)
                .where(Assignment.owner_id == "a", Assignment.source_id == source_id)
                .order_by(Assignment.decision_version.desc())
            )
            assert latest.action == "exclude"
        await reconcile(session, "a", 4, cutoff, await detected(session, 4, cutoff))
        assert state.decision_version == 5


@pytest.mark.asyncio
async def test_direct_complete_split_child_correction_keeps_identity_without_money(
    sample, database
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        children = await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        for version_id in EVEN:
            old = await session.get(EvidenceVersion, ("a", version_id))
            old.valid_to = 3
            source_id = old.source_id
            tx = await session.get(Transaction, "tx-" + source_id)
            tx.name = "Other Vendor"
            tx.amount_cents = 5000
            session.add(
                EvidenceVersion(
                    owner_id="a",
                    id="direct-" + source_id,
                    source_id=source_id,
                    valid_from=3,
                    connection_id=old.connection_id,
                    card_id=old.card_id,
                    institution_id=old.institution_id,
                    posted_date=old.posted_date,
                    amount_cents=5000,
                    currency=old.currency,
                    currency_source=old.currency_source,
                    merchant_id="entity-other-vendor",
                    merchant="Other Vendor",
                    descriptor="Other Vendor",
                    category=old.category,
                    observed_at=old.observed_at,
                )
            )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    async with database.session() as session:
        raw = await detected(session, 3, date(2026, 2, 17))
        assert any(p.expected == Money("USD", 5000) for p in raw)
        await reconcile(session, "a", 3, date(2026, 2, 17), raw)
        await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        retained = await session.get(Stream, ("a", created.id))
        sibling = await session.get(Stream, ("a", children[1].id))
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (
            3,
            3,
            2,
        )
        assert retained.expected_cents is None and retained.next_date is None
        assert sibling.expected_cents == 1200
        assert (await _count(session, Decision), await _count(session, Assignment)) == (
            2,
            6,
        )
        assert await _count(session, Lineage) == 1
        for source_id in ("weekly-0", "weekly-2", "weekly-4"):
            membership = await session.scalar(
                select(Membership).where(
                    Membership.owner_id == "a",
                    Membership.source_id == source_id,
                    Membership.valid_to.is_(None),
                )
            )
            assert membership.stream_id == created.id


@pytest.mark.asyncio
async def test_unique_future_source_joins_only_its_split_child(sample, database):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        await add_charge(session, "weekly-new", date(2026, 2, 16), start=3)
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    async with database.session() as session:
        predictions = await detected(session, 3, date(2026, 2, 17))
        assert len(predictions) == 1
        await reconcile(session, "a", 3, date(2026, 2, 17), predictions)
        await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert (state.generation, state.processed_generation) == (3, 3)
        assert await _count(session, Stream) == 2
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert len(members) == 7
        assert len({row.source_id for row in members}) == 7
        assert {row.source_id: row.stream_id for row in members}[
            "weekly-new"
        ] == created.id
        retained = await session.get(Stream, ("a", created.id))
        assert retained.expected_cents == 1200
        assert retained.next_date == date(2026, 3, 2)
        assert await _count(session, Assignment) == 6
        assert await _count(session, Decision) == 2
        await reconcile(
            session,
            "a",
            3,
            date(2026, 2, 17),
            await detected(session, 3, date(2026, 2, 17)),
        )
        await session.commit()
    async with database.session() as session:
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert len(members) == 7
        assert {row.source_id: row.stream_id for row in members}[
            "weekly-new"
        ] == created.id


@pytest.mark.asyncio
async def test_same_price_new_card_keeps_unique_split_continuation(sample, database):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        session.add(
            CardAccount(
                id="card-b",
                connection_id="bank-a",
                plaid_account_id="account-b",
                name="Another card",
            )
        )
        await session.flush()
        await add_charge(
            session, "card-new", date(2026, 2, 16), card_id="card-b", start=3
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    cutoff = date(2026, 2, 17)
    async with database.session() as session:
        await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        await session.commit()
    async with database.session() as session:
        membership = await session.scalar(
            select(Membership).where(
                Membership.owner_id == "a",
                Membership.source_id == "card-new",
                Membership.valid_to.is_(None),
            )
        )
        retained = await session.get(Stream, ("a", created.id))
        assert membership is not None and membership.stream_id == created.id
        assert retained.status == "active" and retained.expected_cents == 1200
        assert await _count(session, Assignment) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("amount", "accepted"),
    ((1260, True), (1261, False), (12000, False)),
)
async def test_future_split_price_requires_stable_raw_amount(
    sample, database, amount, accepted
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        children = await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        await add_charge(
            session, "price-new", date(2026, 2, 16), amount=amount, start=3
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    cutoff = date(2026, 2, 17)
    async with database.session() as session:
        predictions = await detected(session, 3, cutoff)
        assert len(predictions) == 1
        if accepted:
            await reconcile(session, "a", 3, cutoff, predictions)
        else:
            with pytest.raises(Conflict, match="uncertain future source"):
                await reconcile(session, "a", 3, cutoff, predictions)
        await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        retained = await session.get(Stream, ("a", created.id))
        other = await session.get(Stream, ("a", children[1].id))
        membership = await session.scalar(
            select(Membership).where(
                Membership.owner_id == "a",
                Membership.source_id == "price-new",
                Membership.valid_to.is_(None),
            )
        )
        assert (state.generation, state.processed_generation) == (
            3,
            3 if accepted else 2,
        )
        assert retained.expected_cents == (amount if accepted else 1200)
        assert retained.status == "active" and other.expected_cents == 1200
        assert (membership.stream_id if membership else None) == (
            created.id if accepted else None
        )
        assert await _count(session, Assignment) == 6
        assert await _count(session, Decision) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("posted", "accepted"),
    ((date(2026, 2, 2), True), (date(2026, 1, 19), False)),
)
async def test_exact_vacant_interior_split_slot_backfills_one_child(
    sample, database, posted, accepted
):
    cutoff = date(2026, 2, 20)
    dates = (
        date(2026, 1, 5),
        date(2026, 1, 12),
        date(2026, 1, 19),
        date(2026, 1, 26),
        date(2026, 2, 9),
        date(2026, 2, 16),
    )
    for index, day in enumerate(dates):
        await add_charge(sample, f"gap-{index}", day)
    (weekly,) = await detected(sample, 1, cutoff)
    (created,) = await reconcile(sample, "a", 1, cutoff, (weekly,))
    await sample.commit()
    parts = (
        SplitPart(
            ("version-gap-0", "version-gap-2", "version-gap-5"),
            retain_id=True,
            confirmed=True,
            dismissed=False,
        ),
        SplitPart(
            ("version-gap-1", "version-gap-3", "version-gap-4"),
            confirmed=True,
            dismissed=False,
        ),
    )
    async with database.session() as session:
        children = await apply_decision(
            session, "a", _command(created, effective_date=cutoff, parts=parts)
        )
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, cutoff, await detected(session, 2, cutoff))
        await session.commit()
    async with database.session() as session:
        await add_charge(session, "gap-backfill", posted, start=3)
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    async with database.session() as session:
        predictions = await detected(session, 3, cutoff)
        if accepted:
            await reconcile(session, "a", 3, cutoff, predictions)
        else:
            with pytest.raises(Conflict, match="uncertain future source"):
                await reconcile(session, "a", 3, cutoff, predictions)
        await session.commit()
    async with database.session() as session:
        membership = await session.scalar(
            select(Membership).where(
                Membership.owner_id == "a",
                Membership.source_id == "gap-backfill",
                Membership.valid_to.is_(None),
            )
        )
        assert (membership.stream_id if membership else None) == (
            created.id if accepted else None
        )
        open_members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert len(open_members) == (7 if accepted else 6)
        assert len({row.source_id for row in open_members}) == len(open_members)
        retained = await session.get(Stream, ("a", created.id))
        other = await session.get(Stream, ("a", children[1].id))
        assert retained.expected_cents == other.expected_cents == 1200
        assert await _count(session, Assignment) == 6
        assert await _count(session, Decision) == 2
        if accepted:
            await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_pin", [False, True])
async def test_corrected_auto_routed_source_stays_with_money_null_child(
    sample, database, explicit_pin
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        children = await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        await add_charge(session, "weekly-new", date(2026, 2, 16), start=3)
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    cutoff = date(2026, 2, 17)
    async with database.session() as session:
        await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        await session.commit()
    async with database.session() as session:
        prior = await session.get(EvidenceVersion, ("a", "version-weekly-new"))
        prior.valid_to = 4
        session.add(
            EvidenceVersion(
                owner_id="a",
                id="corrected-weekly-new",
                source_id="weekly-new",
                valid_from=4,
                connection_id=prior.connection_id,
                card_id=prior.card_id,
                institution_id=prior.institution_id,
                posted_date=prior.posted_date,
                amount_cents=prior.amount_cents,
                currency=prior.currency,
                currency_source=prior.currency_source,
                merchant_id="entity-other",
                merchant="Other",
                descriptor="Other",
                category=prior.category,
                observed_at=prior.observed_at,
            )
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 4
        await session.commit()
    if explicit_pin:
        async with database.session() as session:
            state = await session.scalar(select(State).where(State.owner_id == "a"))
            parent = await session.get(Stream, ("a", created.id))
            await apply_split_source_resolution(
                session,
                "a",
                SplitSourceResolutionCommand(
                    generation=4,
                    decision_version=state.decision_version,
                    split_parent_id=created.id,
                    split_parent_version=parent.version,
                    evidence_version_id="corrected-weekly-new",
                    effective_date=cutoff,
                    disposition="pin",
                    target_stream_id=created.id,
                    target_version=parent.version,
                ),
            )
            await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 4, cutoff, await detected(session, 4, cutoff))
        await session.commit()
    async with database.session() as session:
        source = await session.scalar(
            select(Membership).where(
                Membership.owner_id == "a",
                Membership.source_id == "weekly-new",
                Membership.valid_to.is_(None),
            )
        )
        assert source.stream_id == created.id
        retained = await session.get(Stream, ("a", created.id))
        other = await session.get(Stream, ("a", children[1].id))
        assert retained.expected_cents is None and retained.next_date is None
        assert other.expected_cents == 1200
        assert await _count(session, Assignment) == (7 if explicit_pin else 6)


@pytest.mark.asyncio
async def test_auto_routed_split_source_cannot_return_changed_after_absence(
    sample, database
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        children = await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    cutoff = date(2026, 2, 17)
    async with database.session() as session:
        await add_charge(session, "weekly-new", date(2026, 2, 16), start=3)
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        membership = await session.scalar(
            select(Membership).where(
                Membership.owner_id == "a",
                Membership.source_id == "weekly-new",
                Membership.valid_to.is_(None),
            )
        )
        assert membership.stream_id == created.id
        await session.commit()
    async with database.session() as session:
        prior = await session.get(EvidenceVersion, ("a", "version-weekly-new"))
        prior.valid_to = 4
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 4
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 4, cutoff, await detected(session, 4, cutoff))
        await session.commit()
    async with database.session() as session:
        prior = await session.get(EvidenceVersion, ("a", "version-weekly-new"))
        tx = await session.get(Transaction, "tx-weekly-new")
        tx.name = "Other Vendor"
        tx.amount_cents = 5000
        session.add(
            EvidenceVersion(
                owner_id="a",
                id="returned-weekly-new",
                source_id="weekly-new",
                valid_from=5,
                connection_id=prior.connection_id,
                card_id=prior.card_id,
                institution_id=prior.institution_id,
                posted_date=prior.posted_date,
                amount_cents=5000,
                currency=prior.currency,
                currency_source=prior.currency_source,
                merchant_id="entity-other-vendor",
                merchant="Other Vendor",
                descriptor="Other Vendor",
                category=prior.category,
                observed_at=prior.observed_at,
            )
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 5
        await session.commit()
    async with database.session() as session:
        raw = await detected(session, 5, cutoff)
        assert any("weekly-new" in prediction.evidence_ids for prediction in raw)
        with pytest.raises(Conflict, match="split source evidence changed"):
            await reconcile(session, "a", 5, cutoff, raw)
        await session.rollback()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        retained = await session.get(Stream, ("a", created.id))
        sibling = await session.get(Stream, ("a", children[1].id))
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (
            5,
            4,
            2,
        )
        assert retained.expected_cents == sibling.expected_cents == 1200
        assert await _count(session, Assignment) == 6


@pytest.mark.asyncio
async def test_future_source_outside_both_split_phases_stays_unassigned(
    sample, database
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        await add_charge(session, "ambiguous-new", date(2026, 2, 19), start=3)
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    async with database.session() as session:
        predictions = await detected(session, 3, date(2026, 2, 20))
        assert len(predictions) == 1
        with pytest.raises(Conflict, match="uncertain future source"):
            await reconcile(session, "a", 3, date(2026, 2, 20), predictions)
        await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert (state.generation, state.processed_generation) == (3, 2)
        assert (
            await session.scalar(
                select(Membership).where(
                    Membership.owner_id == "a",
                    Membership.source_id == "ambiguous-new",
                    Membership.valid_to.is_(None),
                )
            )
            is None
        )


async def _dirty_split_with_new_source(
    sample,
    database,
    *,
    source="ambiguous-new",
    day=date(2026, 2, 19),
    amount=1200,
    **charge_fields,
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        await add_charge(session, source, day, amount=amount, start=3, **charge_fields)
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    return created.id


async def _resolution_command(
    session, parent_id, source_id, disposition, *, target_id=None, **overrides
):
    state = await session.scalar(select(State).where(State.owner_id == "a"))
    parent = await session.get(Stream, ("a", parent_id))
    target = await session.get(Stream, ("a", target_id)) if target_id else None
    fields = dict(
        generation=state.generation,
        decision_version=state.decision_version,
        split_parent_id=parent_id,
        split_parent_version=parent.version,
        evidence_version_id="version-" + source_id,
        effective_date=date(2026, 2, 20),
        disposition=disposition,
        target_stream_id=target_id,
        target_version=target.version if target else None,
    )
    fields.update(overrides)
    return SplitSourceResolutionCommand(**fields)


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition", ["pin", "exclude"])
async def test_explicit_split_source_resolution_drains_dirty_generation(
    sample, database, disposition
):
    parent_id = await _dirty_split_with_new_source(sample, database)
    cutoff = date(2026, 2, 20)
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        parent = await session.get(Stream, ("a", parent_id))
        child_id = await session.scalar(
            select(Lineage.child_id).where(
                Lineage.owner_id == "a", Lineage.parent_id == parent_id
            )
        )
        child = await session.get(Stream, ("a", child_id))
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (3, 2, 2)
        with pytest.raises(Conflict):
            await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        command = SplitSourceResolutionCommand(
            generation=3,
            decision_version=2,
            split_parent_id=parent_id,
            split_parent_version=parent.version,
            evidence_version_id="version-ambiguous-new",
            effective_date=cutoff,
            disposition=disposition,
            target_stream_id=child_id if disposition == "pin" else None,
            target_version=child.version if disposition == "pin" else None,
        )
        result = await apply_split_source_resolution(session, "a", command)
        assert result.decision_version == 3
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (3, 2, 3)
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        member = await session.scalar(
            select(Membership).where(
                Membership.owner_id == "a",
                Membership.source_id == "ambiguous-new",
                Membership.valid_to.is_(None),
            )
        )
        parent = await session.get(Stream, ("a", parent_id))
        child = await session.get(Stream, ("a", child_id))
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (3, 3, 3)
        assert (member.stream_id if member else None) == (
            child_id if disposition == "pin" else None
        )
        assert parent.expected_cents == 1200
        assert (
            child.expected_cents is None
            if disposition == "pin"
            else child.expected_cents == 1200
        )
        assert await _count(session, Decision) == 3
        assert await _count(session, Assignment) == 7
        await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        assert await _count(session, Decision) == 3
        assert await _count(session, Assignment) == 7


@pytest.mark.asyncio
async def test_explicit_split_pin_out_of_band_price_cannot_set_forward_money(
    sample, database
):
    parent_id = await _dirty_split_with_new_source(
        sample, database, source="price-new", day=date(2026, 2, 16), amount=12000
    )
    async with database.session() as session:
        child_id = await session.scalar(
            select(Lineage.child_id).where(
                Lineage.owner_id == "a", Lineage.parent_id == parent_id
            )
        )
        command = await _resolution_command(
            session, parent_id, "price-new", "pin", target_id=child_id
        )
        with pytest.raises(Conflict):
            await reconcile(
                session,
                "a",
                3,
                date(2026, 2, 20),
                await detected(session, 3, date(2026, 2, 20)),
            )
        await apply_split_source_resolution(session, "a", command)
        await session.commit()
    async with database.session() as session:
        await reconcile(
            session,
            "a",
            3,
            date(2026, 2, 20),
            await detected(session, 3, date(2026, 2, 20)),
        )
        await session.commit()
    async with database.session() as session:
        child = await session.get(Stream, ("a", child_id))
        parent = await session.get(Stream, ("a", parent_id))
        assert child.expected_cents is None and child.next_date is None
        assert parent.expected_cents == 1200
        member = await session.scalar(
            select(Membership).where(
                Membership.owner_id == "a",
                Membership.source_id == "price-new",
                Membership.valid_to.is_(None),
            )
        )
        assert member.stream_id == child_id


@pytest.mark.asyncio
async def test_split_resolution_exclusion_selects_one_duplicate_charge(
    sample, database
):
    parent_id = await _dirty_split_with_new_source(
        sample, database, source="duplicate-new-a", day=date(2026, 2, 16)
    )
    async with database.session() as session:
        await add_charge(session, "duplicate-new-b", date(2026, 2, 16), start=3)
        await session.commit()
    async with database.session() as session:
        await apply_split_source_resolution(
            session,
            "a",
            await _resolution_command(session, parent_id, "duplicate-new-a", "exclude"),
        )
        await session.commit()
    async with database.session() as session:
        await apply_split_source_resolution(
            session,
            "a",
            await _resolution_command(
                session, parent_id, "duplicate-new-b", "pin", target_id=parent_id
            ),
        )
        await session.commit()
    async with database.session() as session:
        await reconcile(
            session,
            "a",
            3,
            date(2026, 2, 20),
            await detected(session, 3, date(2026, 2, 20)),
        )
        await session.commit()
    async with database.session() as session:
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert len(members) == 7
        assert {row.source_id for row in members if row.stream_id == parent_id} == {
            "weekly-0",
            "weekly-2",
            "weekly-4",
            "duplicate-new-b",
        }
        assert "duplicate-new-a" not in {row.source_id for row in members}
        retained = await session.get(Stream, ("a", parent_id))
        assert retained.expected_cents == 1200, retained.reasons
        assert await _count(session, Assignment) == 8


@pytest.mark.asyncio
async def test_split_resolution_can_replace_one_existing_pinned_slot(sample, database):
    parent_id = await _dirty_split_with_new_source(
        sample, database, source="canonical-replacement", day=date(2026, 1, 19)
    )
    async with database.session() as session:
        await apply_split_source_resolution(
            session,
            "a",
            await _resolution_command(session, parent_id, "weekly-2", "exclude"),
        )
        await session.commit()
    async with database.session() as session:
        await apply_split_source_resolution(
            session,
            "a",
            await _resolution_command(
                session, parent_id, "canonical-replacement", "pin", target_id=parent_id
            ),
        )
        await session.commit()
    async with database.session() as session:
        await reconcile(
            session,
            "a",
            3,
            date(2026, 2, 20),
            await detected(session, 3, date(2026, 2, 20)),
        )
        await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        parent = await session.get(Stream, ("a", parent_id))
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (3, 3, 4)
        assert parent.expected_cents == 1200 and not parent.duplicate_keys
        current = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {row.source_id for row in current if row.stream_id == parent_id} == {
            "weekly-0",
            "weekly-2",
            "weekly-4",
            "canonical-replacement",
        }
        assert await _count(session, Assignment) == 8


@pytest.mark.asyncio
async def test_split_resolution_stale_repeated_foreign_and_shape_fences(
    sample, database
):
    parent_id = await _dirty_split_with_new_source(sample, database)
    async with database.session() as session:
        child_id = await session.scalar(
            select(Lineage.child_id).where(
                Lineage.owner_id == "a", Lineage.parent_id == parent_id
            )
        )
        command = await _resolution_command(
            session, parent_id, "ambiguous-new", "pin", target_id=child_id
        )
        with pytest.raises(Conflict):
            await apply_decision(
                session,
                "a",
                DecisionCommand(
                    parent_id, command.split_parent_version, 2, 3, "dismiss", AS_OF
                ),
            )
        for modified in (
            replace(command, generation=2),
            replace(command, decision_version=1),
            replace(command, split_parent_version=command.split_parent_version + 1),
            replace(command, target_version=command.target_version + 1),
            replace(command, target_stream_id="foreign"),
            replace(command, evidence_version_id="version-weekly-0-closed"),
            replace(command, effective_date=AS_OF),
        ):
            with pytest.raises((Conflict, ValueError)):
                await apply_split_source_resolution(session, "a", modified)
        with pytest.raises(Conflict):
            await apply_split_source_resolution(session, "b", command)
        assert await _count(session, Decision) == 2
        assert await _count(session, Assignment) == 6
        await apply_split_source_resolution(session, "a", command)
        await session.commit()
    async with database.session() as session:
        repeated = await _resolution_command(
            session, parent_id, "ambiguous-new", "pin", target_id=child_id
        )
        with pytest.raises(Conflict, match="already recorded"):
            await apply_split_source_resolution(session, "a", repeated)
        with pytest.raises(Conflict):
            await apply_split_source_resolution(session, "a", command)
        assert await _count(session, Decision) == 3
        assert await _count(session, Assignment) == 7
    with pytest.raises(ValueError):
        SplitSourceResolutionCommand(
            3, 2, parent_id, 1, "version-ambiguous-new", AS_OF, "exclude", child_id, 1
        )
    with pytest.raises(ValueError):
        SplitSourceResolutionCommand(
            3, 2, parent_id, 1, "version-ambiguous-new", AS_OF, "pin"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "corrected",
        "disconnected",
        "future",
        "credit",
        "unrelated",
        "unreviewed_currency",
    ],
)
async def test_split_resolution_rejects_unavailable_or_unsafe_source(
    sample, database, change
):
    parent_id = await _dirty_split_with_new_source(
        sample,
        database,
        day=date(2026, 3, 1) if change == "future" else date(2026, 2, 19),
        amount=-500 if change == "credit" else 1200,
        **(
            {"merchant": "Other", "merchant_id": "entity-other"}
            if change == "unrelated"
            else {"currency_source": "legacy_unknown"}
            if change == "unreviewed_currency"
            else {}
        ),
    )
    async with database.session() as session:
        child_id = await session.scalar(
            select(Lineage.child_id).where(
                Lineage.owner_id == "a", Lineage.parent_id == parent_id
            )
        )
        if change == "corrected":
            old = await session.get(EvidenceVersion, ("a", "version-ambiguous-new"))
            old.valid_to = 4
            session.add(
                EvidenceVersion(
                    owner_id="a",
                    id="corrected-ambiguous-new",
                    source_id=old.source_id,
                    valid_from=4,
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
                    observed_at=old.observed_at,
                )
            )
            state = await session.scalar(select(State).where(State.owner_id == "a"))
            state.generation = 4
        elif change == "disconnected":
            bank = await session.get(BankConnection, "bank-a")
            bank.lifecycle_status = "disconnected"
        await session.commit()
    async with database.session() as session:
        command = await _resolution_command(
            session, parent_id, "ambiguous-new", "pin", target_id=child_id
        )
        with pytest.raises(Conflict):
            await apply_split_source_resolution(session, "a", command)
        assert await _count(session, Decision) == 2
        assert await _count(session, Assignment) == 6


@pytest.mark.asyncio
async def test_retired_card_with_active_bank_can_resolve_split_source(sample, database):
    parent_id = await _dirty_split_with_new_source(sample, database)
    async with database.session() as session:
        card = await session.get(CardAccount, "card-a")
        card.is_active = False
        await session.commit()
    async with database.session() as session:
        result = await apply_split_source_resolution(
            session,
            "a",
            await _resolution_command(session, parent_id, "ambiguous-new", "exclude"),
        )
        assert result.decision_version == 3
        await session.commit()


@pytest.mark.asyncio
async def test_cached_split_resolution_writer_rechecks_owner_state(sample, database):
    parent_id = await _dirty_split_with_new_source(sample, database)
    async with database.session() as stale:
        command = await _resolution_command(
            stale, parent_id, "ambiguous-new", "exclude"
        )
        async with database.session() as current:
            await apply_split_source_resolution(current, "a", command)
            await current.commit()
        with pytest.raises(Conflict, match="owner split resolution version"):
            await apply_split_source_resolution(stale, "a", command)
        await stale.commit()
    async with database.session() as session:
        assert await _count(session, Decision) == 3
        assert await _count(session, Assignment) == 7


@pytest.mark.asyncio
async def test_corrected_explicit_pin_cannot_carry_forecast_to_new_merchant(
    sample, database
):
    parent_id = await _dirty_split_with_new_source(sample, database)
    async with database.session() as session:
        child_id = await session.scalar(
            select(Lineage.child_id).where(
                Lineage.owner_id == "a", Lineage.parent_id == parent_id
            )
        )
        await apply_split_source_resolution(
            session,
            "a",
            await _resolution_command(
                session, parent_id, "ambiguous-new", "pin", target_id=child_id
            ),
        )
        await session.commit()
    cutoff = date(2026, 2, 20)
    async with database.session() as session:
        await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        await session.commit()
    async with database.session() as session:
        old = await session.get(EvidenceVersion, ("a", "version-ambiguous-new"))
        old.valid_to = 4
        session.add(
            EvidenceVersion(
                owner_id="a",
                id="corrected-ambiguous-new",
                source_id=old.source_id,
                valid_from=4,
                connection_id=old.connection_id,
                card_id=old.card_id,
                institution_id=old.institution_id,
                posted_date=old.posted_date,
                amount_cents=old.amount_cents,
                currency=old.currency,
                currency_source=old.currency_source,
                merchant_id="entity-other",
                merchant="Other",
                descriptor="Other",
                category=old.category,
                observed_at=old.observed_at,
            )
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 4
        await session.commit()
    async with database.session() as session:
        try:
            await reconcile(session, "a", 4, cutoff, await detected(session, 4, cutoff))
        except Conflict:
            await session.rollback()
        else:
            await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        child = await session.get(Stream, ("a", child_id))
        if state.processed_generation == 4:
            assert child.expected_cents is None and child.next_date is None
            membership = await session.scalar(
                select(Membership).where(
                    Membership.owner_id == "a",
                    Membership.source_id == "ambiguous-new",
                    Membership.valid_to.is_(None),
                )
            )
            assert membership is None or membership.stream_id == child_id
            assert any(
                reason["code"] == "identity_conflict" for reason in child.reasons
            )
        else:
            assert state.processed_generation == 3


@pytest.mark.asyncio
async def test_split_source_choice_does_not_assign_ambiguous_nearby_credit(
    sample, database
):
    parent_id = await _dirty_split_with_new_source(sample, database)
    async with database.session() as session:
        await add_charge(
            session, "nearby-credit", date(2026, 2, 20), amount=-500, start=3
        )
        await session.commit()
    async with database.session() as session:
        child_id = await session.scalar(
            select(Lineage.child_id).where(
                Lineage.owner_id == "a", Lineage.parent_id == parent_id
            )
        )
        await apply_split_source_resolution(
            session,
            "a",
            await _resolution_command(
                session, parent_id, "ambiguous-new", "pin", target_id=child_id
            ),
        )
        await session.commit()
    cutoff = date(2026, 2, 21)
    async with database.session() as session:
        await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        await session.commit()
    async with database.session() as session:
        credit_member = await session.scalar(
            select(Membership).where(
                Membership.owner_id == "a",
                Membership.source_id == "nearby-credit",
                Membership.valid_to.is_(None),
            )
        )
        parent = await session.get(Stream, ("a", parent_id))
        child = await session.get(Stream, ("a", child_id))
        assert credit_member is None
        assert parent.expected_cents == 1200
        assert child.expected_cents is None


@pytest.mark.asyncio
async def test_split_resolution_late_assignment_failure_rolls_back_all_writes(
    sample, database
):
    parent_id = await _dirty_split_with_new_source(sample, database)
    async with database.session() as session:
        command = await _resolution_command(
            session, parent_id, "ambiguous-new", "exclude"
        )
        parent = await session.get(Stream, ("a", parent_id))
        previous = (parent.version, parent.expected_cents, parent.next_date)
        await session.execute(
            text(
                "CREATE TRIGGER fail_si_source_resolution BEFORE INSERT ON si_assignments "
                "WHEN NEW.decision_version = 3 BEGIN SELECT RAISE(ABORT, 'synthetic'); END"
            )
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(IntegrityError):
            await apply_split_source_resolution(session, "a", command)
        await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        parent = await session.get(Stream, ("a", parent_id))
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (3, 2, 2)
        assert (parent.version, parent.expected_cents, parent.next_date) == previous
        assert await _count(session, Decision) == 2
        assert await _count(session, Assignment) == 6
        assert await _count(session, Membership) == 9
        assert await _count(session, Lineage) == 1


@pytest.mark.asyncio
async def test_two_new_same_slot_charges_cannot_auto_join_split_child(sample, database):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        await add_charge(session, "duplicate-new-a", date(2026, 2, 16), start=3)
        await add_charge(session, "duplicate-new-b", date(2026, 2, 16), start=3)
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 3
        await session.commit()
    cutoff = date(2026, 2, 17)
    async with database.session() as session:
        with pytest.raises(Conflict, match="uncertain future source"):
            await reconcile(session, "a", 3, cutoff, await detected(session, 3, cutoff))
        await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert (state.generation, state.processed_generation) == (3, 2)
        assert await _count(session, Assignment) == 6


@pytest.mark.asyncio
async def test_ambiguous_credit_across_children_rejects_split(sample, database):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        await add_charge(session, "credit", date(2026, 2, 8), amount=-500)
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="credit allocation"):
            await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        assert await _count(session, Decision) == 0
        assert await _count(session, Membership) == 6


@pytest.mark.asyncio
async def test_credit_before_later_child_stays_unambiguous_without_duplicate_purchase(
    sample, database
):
    created = await _seed_weekly(sample)
    parts = (
        SplitPart(
            ("version-weekly-0", "version-weekly-1", "version-weekly-2"),
            retain_id=True,
            confirmed=True,
            dismissed=False,
        ),
        SplitPart(
            ("version-weekly-3", "version-weekly-4", "version-weekly-5"),
            confirmed=True,
            dismissed=False,
        ),
    )
    async with database.session() as session:
        await add_charge(session, "early-credit", date(2026, 1, 20), amount=-500)
        await session.commit()
    async with database.session() as session:
        await apply_decision(session, "a", _command(created, parts=parts))
        await session.commit()
    async with database.session() as session:
        assert await _count(session, Assignment) == 6
        assert await _count(session, Membership) == 9
        await reconcile(session, "a", 2, AS_OF, await detected(session, 2, AS_OF))
        await session.commit()
    async with database.session() as session:
        assert await _count(session, Stream) == 2
        assert await _count(session, Assignment) == 6
        assert await _count(session, Membership) == 9


@pytest.mark.asyncio
async def test_late_assignment_failure_rolls_back_whole_split_savepoint(
    sample, database
):
    created = await _seed_weekly(sample)
    async with database.session() as session:
        await session.execute(
            text(
                "CREATE TRIGGER fail_si_split_assignment BEFORE INSERT ON si_assignments "
                "WHEN NEW.action = 'pin' BEGIN SELECT RAISE(ABORT, 'synthetic'); END"
            )
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(IntegrityError):
            await apply_decision(session, "a", _command(created))
        await session.commit()
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        stream = await session.get(Stream, ("a", created.id))
        assert (state.generation, state.decision_version) == (1, 0)
        assert stream.version == created.version and stream.expected_cents == 1200
        assert await _count(session, Decision) == 0
        assert await _count(session, Lineage) == 0
        assert await _count(session, Assignment) == 0
        assert await _count(session, Membership) == 6
        assert await _count(session, Stream) == 1
