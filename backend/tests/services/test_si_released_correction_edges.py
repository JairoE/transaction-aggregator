"""Failure boundaries for exact released-source correction choices."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.models import BankConnection, Transaction
from app.subscriptions.models import (
    Assignment,
    Decision,
    EvidenceVersion,
    Membership,
    Source,
    State,
    Stream,
)
from app.subscriptions.reconcile import (
    Conflict,
    NotFound,
    apply_merge_exclusion_release,
    apply_released_correction,
)
from tests.services.test_si_merge import (
    DAY,
    OBSERVED,
    _merged_corrected,
    _release_command,
)
from tests.services.test_si_released_correction import (
    _change_released,
    _command,
    _drain,
    _released_review,
)


async def _counts(session) -> tuple[int, int, int]:
    result = []
    for model in (Decision, Assignment, Membership):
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


@pytest.mark.asyncio
async def test_absent_then_changed_release_can_rereview_without_minting_identity(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    async with database.session() as session:
        for source in ("b-1", "b-2", "b-3"):
            old = await session.get(EvidenceVersion, ("owner", f"corrected-{source}"))
            assert old is not None
            old.valid_to = 4
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 4
        await session.commit()
    await _drain(database, 4, 3)
    async with database.session() as session:
        for source in ("b-1", "b-2", "b-3"):
            old = await session.get(EvidenceVersion, ("owner", f"corrected-{source}"))
            tx = await session.get(Transaction, f"tx-{source}")
            assert old is not None and tx is not None
            tx.amount_cents = 5000
            tx.name = "Third Vendor"
            session.add(
                EvidenceVersion(
                    owner_id="owner",
                    id=f"returned-{source}",
                    source_id=source,
                    valid_from=5,
                    connection_id=old.connection_id,
                    card_id=old.card_id,
                    institution_id=old.institution_id,
                    posted_date=old.posted_date,
                    amount_cents=5000,
                    currency=old.currency,
                    currency_source=old.currency_source,
                    merchant="Third Vendor",
                    descriptor="THIRD VENDOR",
                    category=old.category,
                    observed_at=OBSERVED + timedelta(days=1),
                )
            )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 5
        await session.commit()
    with pytest.raises(Conflict, match="released source evidence changed"):
        await _drain(database, 5, 3)
    async with database.session() as session:
        command = await _command(
            session,
            review_id,
            "rereview",
            generation=5,
            evidence_version_ids=tuple(f"returned-b-{month}" for month in (1, 2, 3)),
        )
        await apply_released_correction(session, "owner", command)
        await session.commit()
    await _drain(database, 5, 4)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        review = await session.get(Stream, ("owner", review_id))
        survivor = await session.get(Stream, ("owner", "left"))
        assert state is not None and review is not None and survivor is not None
        assert state.processed_generation == 5
        assert review.expected_cents is None and survivor.expected_cents == 1200
        assigned = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "owner", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {
            row.stream_id for row in assigned if row.source_id.startswith("b-")
        } == {review_id}


@pytest.mark.parametrize(
    "override",
    [
        {"generation": 3},
        {"decision_version": 2},
        {"survivor_version": 0},
        {"review_version": 0},
        {"survivor_id": "foreign"},
        {"review_id": "foreign"},
        {"evidence_version_ids": ("corrected-b-1", "again-b-2", "again-b-3")},
        {"evidence_version_ids": ("again-b-1",)},
    ],
)
@pytest.mark.asyncio
async def test_released_correction_rejects_stale_foreign_and_partial_versions(
    database, override
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Third Vendor", 5000)
    async with database.session() as session:
        command = await _command(session, review_id, "rereview", **override)
        with pytest.raises((Conflict, NotFound, ValueError)):
            await apply_released_correction(session, "owner", command)
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        assert (state.processed_generation, state.decision_version) == (3, 3)
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Decision)
                .where(Decision.owner_id == "owner")
            )
        ) == 3


@pytest.mark.asyncio
async def test_released_correction_rejects_wrong_disposition_or_repeat(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Third Vendor", 5000)
    async with database.session() as session:
        with pytest.raises(Conflict):
            await apply_released_correction(
                session, "owner", await _command(session, review_id, "keep_duplicate")
            )
        await session.commit()
    async with database.session() as session:
        await apply_released_correction(
            session, "owner", await _command(session, review_id, "rereview")
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict):
            await apply_released_correction(
                session, "owner", await _command(session, review_id, "rereview")
            )
        await session.commit()


@pytest.mark.parametrize(
    ("merchant", "amount"),
    [("Third Vendor", 1200), ("Different Vendor", 5000)],
)
@pytest.mark.asyncio
async def test_merchant_only_or_amount_only_correction_needs_new_review(
    database, merchant, amount
) -> None:
    review_id = await _released_review(database, confirmed=False)
    await _change_released(database, merchant, amount)
    with pytest.raises(Conflict, match="released source evidence changed"):
        await _drain(database, 4, 2)
    async with database.session() as session:
        await apply_released_correction(
            session, "owner", await _command(session, review_id, "rereview")
        )
        await session.commit()
    await _drain(database, 4, 3)
    async with database.session() as session:
        review = await session.get(Stream, ("owner", review_id))
        assert review is not None
        assert review.expected_cents is None and review.next_date is None


@pytest.mark.asyncio
async def test_released_correction_rejects_disconnected_bank_without_writes(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Third Vendor", 5000)
    async with database.session() as session:
        bank = await session.get(BankConnection, "bank")
        assert bank is not None
        bank.lifecycle_status = "removed"
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict):
            await apply_released_correction(
                session, "owner", await _command(session, review_id, "rereview")
            )
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        assert state is not None and state.decision_version == 3


@pytest.mark.asyncio
async def test_released_correction_rejects_simultaneous_canonical_change(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Third Vendor", 5000)
    async with database.session() as session:
        old = await session.get(EvidenceVersion, ("owner", "version-a-1"))
        tx = await session.get(Transaction, "tx-a-1")
        assert old is not None and tx is not None
        old.valid_to = 4
        tx.name = "Another Vendor"
        session.add(
            EvidenceVersion(
                owner_id="owner",
                id="changed-a-1",
                source_id="a-1",
                valid_from=4,
                connection_id=old.connection_id,
                card_id=old.card_id,
                institution_id=old.institution_id,
                posted_date=old.posted_date,
                amount_cents=old.amount_cents,
                currency=old.currency,
                currency_source=old.currency_source,
                merchant="Another Vendor",
                descriptor="ANOTHER VENDOR",
                category=old.category,
                observed_at=OBSERVED + timedelta(days=1),
            )
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(Conflict, match="canonical evidence changed"):
            await apply_released_correction(
                session, "owner", await _command(session, review_id, "rereview")
            )
        await session.commit()


@pytest.mark.asyncio
async def test_released_correction_reset_cannot_drain_before_effective_date(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Third Vendor", 5000)
    async with database.session() as session:
        await apply_released_correction(
            session,
            "owner",
            await _command(
                session, review_id, "rereview", effective_date=DAY + timedelta(days=1)
            ),
        )
        await session.commit()
    with pytest.raises(Conflict, match="date is not yet effective"):
        await _drain(database, 4, 4)


@pytest.mark.asyncio
async def test_renewed_duplicate_can_later_be_rereviewed_as_distinct_plan(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Streamly", 1200)
    async with database.session() as session:
        await apply_released_correction(
            session, "owner", await _command(session, review_id, "keep_duplicate")
        )
        await session.commit()
    await _drain(database, 4, 4)
    async with database.session() as session:
        for source in ("b-1", "b-2", "b-3"):
            old = await session.get(EvidenceVersion, ("owner", f"again-{source}"))
            tx = await session.get(Transaction, f"tx-{source}")
            assert old is not None and tx is not None
            old.valid_to = 5
            tx.amount_cents = 5000
            tx.name = "Third Vendor"
            session.add(
                EvidenceVersion(
                    owner_id="owner",
                    id=f"later-{source}",
                    source_id=source,
                    valid_from=5,
                    connection_id=old.connection_id,
                    card_id=old.card_id,
                    institution_id=old.institution_id,
                    posted_date=old.posted_date,
                    amount_cents=5000,
                    currency=old.currency,
                    currency_source=old.currency_source,
                    merchant="Third Vendor",
                    descriptor="THIRD VENDOR",
                    category=old.category,
                    observed_at=OBSERVED + timedelta(days=2),
                )
            )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 5
        await session.commit()
    with pytest.raises(Conflict, match="excluded source evidence changed"):
        await _drain(database, 5, 4)
    async with database.session() as session:
        await apply_released_correction(
            session,
            "owner",
            await _command(
                session,
                review_id,
                "rereview",
                generation=5,
                evidence_version_ids=tuple(f"later-b-{month}" for month in (1, 2, 3)),
            ),
        )
        await session.commit()
    await _drain(database, 5, 5)
    async with database.session() as session:
        review = await session.get(Stream, ("owner", review_id))
        survivor = await session.get(Stream, ("owner", "left"))
        assert review is not None and survivor is not None
        assert review.expected_cents is None and survivor.expected_cents == 1200


@pytest.mark.asyncio
async def test_singleton_release_can_restore_duplicate_among_excluded_siblings(
    database,
) -> None:
    await _merged_corrected(database, corrected_sources=("b-2",))
    async with database.session() as session:
        await apply_merge_exclusion_release(
            session, "owner", await _release_command(session, ("b-2",))
        )
        await session.commit()
    await _drain(database, 3, 2)
    async with database.session() as session:
        review = (
            await session.scalars(
                select(Stream).where(
                    Stream.owner_id == "owner", Stream.id.not_in(("left", "right"))
                )
            )
        ).one()
        review_id = review.id
        old = await session.get(EvidenceVersion, ("owner", "corrected-b-2"))
        tx = await session.get(Transaction, "tx-b-2")
        assert old is not None and tx is not None
        old.valid_to = 4
        tx.name = "Streamly"
        session.add(
            EvidenceVersion(
                owner_id="owner",
                id="again-b-2",
                source_id="b-2",
                valid_from=4,
                connection_id=old.connection_id,
                card_id=old.card_id,
                institution_id=old.institution_id,
                posted_date=old.posted_date,
                amount_cents=1200,
                currency=old.currency,
                currency_source=old.currency_source,
                merchant="Streamly",
                descriptor="STREAMLY",
                category=old.category,
                observed_at=OBSERVED + timedelta(days=1),
            )
        )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 4
        await session.commit()
    with pytest.raises(Conflict, match="released source evidence changed"):
        await _drain(database, 4, 2)
    async with database.session() as session:
        await apply_released_correction(
            session,
            "owner",
            await _command(
                session,
                review_id,
                "keep_duplicate",
                evidence_version_ids=("again-b-2",),
            ),
        )
        await session.commit()
    await _drain(database, 4, 3)
    async with database.session() as session:
        survivor = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        assert survivor is not None and review is not None
        assert survivor.expected_cents == 1200 and review.expected_cents is None


@pytest.mark.parametrize(
    ("descriptor", "evidence_overrides"),
    [
        ("STREAMLY PREMIUM", None),
        (None, {"category": "entertainment"}),
    ],
)
@pytest.mark.asyncio
async def test_restored_duplicate_metadata_correction_has_exact_owner_recovery(
    database, descriptor, evidence_overrides
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(
        database,
        "Streamly",
        1200,
        descriptor=descriptor,
        evidence_overrides=evidence_overrides,
    )
    with pytest.raises(Conflict, match="released source evidence changed"):
        await _drain(database, 4, 3)
    async with database.session() as session:
        original_ids = set(
            (
                await session.scalars(
                    select(Stream.id).where(Stream.owner_id == "owner")
                )
            ).all()
        )
        await apply_released_correction(
            session, "owner", await _command(session, review_id, "keep_duplicate")
        )
        await session.commit()
    await _drain(database, 4, 4)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        assert state is not None and survivor is not None and review is not None
        assert (state.processed_generation, state.decision_version) == (4, 4)
        assert survivor.expected_cents == 1200
        assert review.expected_cents is None and review.next_date is None
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "owner", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {row.source_id for row in members if row.stream_id == "left"} == {
            "a-1",
            "a-2",
            "a-3",
            "b-1",
            "b-2",
            "b-3",
        }
        assert not any(row.stream_id == review_id for row in members)
        assert (
            set(
                (
                    await session.scalars(
                        select(Stream.id).where(Stream.owner_id == "owner")
                    )
                ).all()
            )
            == original_ids
        )
        choices = (
            await session.scalars(
                select(Assignment).where(
                    Assignment.owner_id == "owner", Assignment.decision_version == 4
                )
            )
        ).all()
        assert len(choices) == 3 and {row.action for row in choices} == {"exclude"}
        counts = await _counts(session)
    await _drain(database, 4, 4)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        assert state is not None and survivor is not None and review is not None
        assert (state.processed_generation, state.decision_version) == (4, 4)
        assert survivor.expected_cents == 1200 and review.expected_cents is None
        assert await _counts(session) == counts


@pytest.mark.asyncio
async def test_restored_duplicate_nonspend_category_cannot_be_excluded_again(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(
        database, "Streamly", 1200, evidence_overrides={"category": "transfer"}
    )
    async with database.session() as session:
        before = await _counts(session)
        with pytest.raises(Conflict, match="requires supported posted spend"):
            await apply_released_correction(
                session, "owner", await _command(session, review_id, "keep_duplicate")
            )
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        assert (state.processed_generation, state.decision_version) == (3, 3)
        assert await _counts(session) == before


@pytest.mark.parametrize(
    ("merchant", "amount", "overrides", "posted_shift_days"),
    [
        ("Third Vendor", 1200, {}, 0),
        ("Streamly", 1300, {}, 0),
        ("Streamly", 1200, {"currency": "EUR"}, 0),
        ("Streamly", 1200, {}, 7),
    ],
)
@pytest.mark.asyncio
async def test_descriptor_change_does_not_excuse_distinct_duplicate_facts(
    database, merchant, amount, overrides, posted_shift_days
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(
        database,
        merchant,
        amount,
        descriptor="STREAMLY PREMIUM",
        evidence_overrides=overrides,
        posted_shift_days=posted_shift_days,
    )
    async with database.session() as session:
        before = await _counts(session)
        with pytest.raises(Conflict):
            await apply_released_correction(
                session, "owner", await _command(session, review_id, "keep_duplicate")
            )
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        assert state is not None and state.decision_version == 3
        assert await _counts(session) == before


@pytest.mark.asyncio
async def test_descriptor_change_cannot_change_source_card(database) -> None:
    await _released_review(database, confirmed=True)
    with pytest.raises(IntegrityError, match="si_evidence_source"):
        await _change_released(
            database,
            "Streamly",
            1200,
            descriptor="STREAMLY PREMIUM",
            evidence_overrides={"card_id": "card-a"},
        )


@pytest.mark.asyncio
async def test_descriptor_choice_rejects_new_source_in_raw_duplicate_group(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Streamly", 1200, descriptor="STREAMLY PREMIUM")
    async with database.session() as session:
        original = await session.get(EvidenceVersion, ("owner", "again-b-1"))
        assert original is not None
        posted_date = DAY - timedelta(days=105)
        session.add(
            Transaction(
                id="tx-b-4",
                plaid_transaction_id="b-4",
                card_account_id=original.card_id,
                name="Streamly",
                posted_date=posted_date,
                amount_cents=1200,
                currency_code="USD",
                pending=False,
            )
        )
        await session.flush()
        session.add(
            Source(
                owner_id="owner",
                id="b-4",
                connection_id=original.connection_id,
                card_id=original.card_id,
                provider_id="b-4",
            )
        )
        await session.flush()
        session.add(
            EvidenceVersion(
                owner_id="owner",
                id="new-b-4",
                source_id="b-4",
                valid_from=4,
                connection_id=original.connection_id,
                card_id=original.card_id,
                institution_id=original.institution_id,
                posted_date=posted_date,
                amount_cents=1200,
                currency="USD",
                currency_source="explicit",
                merchant="Streamly",
                descriptor="STREAMLY PREMIUM",
                category=original.category,
                observed_at=OBSERVED + timedelta(days=1),
            )
        )
        await session.commit()
    async with database.session() as session:
        before = await _counts(session)
        with pytest.raises(Conflict, match="raw group has unrelated sources"):
            await apply_released_correction(
                session, "owner", await _command(session, review_id, "keep_duplicate")
            )
        await session.commit()
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        assert state is not None and state.decision_version == 3
        assert await _counts(session) == before


@pytest.mark.parametrize(
    ("changed", "selected", "recover"),
    [
        (("b-1",), ("b-1",), True),
        (("b-1", "b-2", "b-3"), ("b-1", "b-2", "b-3"), True),
        (("b-1", "b-2"), ("b-1",), False),
    ],
)
@pytest.mark.parametrize(
    ("later_descriptor", "later_category"),
    [("STREAMLY PLUS", None), (None, "entertainment")],
)
@pytest.mark.asyncio
async def test_renewed_duplicate_rejects_later_unreviewed_metadata_change(
    database, changed, selected, recover, later_descriptor, later_category
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Streamly", 1200, descriptor="STREAMLY PREMIUM")
    async with database.session() as session:
        await apply_released_correction(
            session, "owner", await _command(session, review_id, "keep_duplicate")
        )
        await session.commit()
    await _drain(database, 4, 4)
    async with database.session() as session:
        for source in changed:
            old = await session.get(EvidenceVersion, ("owner", f"again-{source}"))
            assert old is not None
            old.valid_to = 5
            session.add(
                EvidenceVersion(
                    owner_id="owner",
                    id=f"later-{source}",
                    source_id=source,
                    valid_from=5,
                    connection_id=old.connection_id,
                    card_id=old.card_id,
                    institution_id=old.institution_id,
                    posted_date=old.posted_date,
                    amount_cents=old.amount_cents,
                    currency=old.currency,
                    currency_source=old.currency_source,
                    merchant=old.merchant,
                    descriptor=later_descriptor or old.descriptor,
                    category=later_category or old.category,
                    observed_at=OBSERVED + timedelta(days=2),
                )
            )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 5
        await session.commit()
    with pytest.raises(Conflict, match="excluded source evidence changed"):
        await _drain(database, 5, 4)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        assert state is not None and survivor is not None and review is not None
        assert (state.processed_generation, state.decision_version) == (4, 4)
        assert survivor.expected_cents == 1200 and review.expected_cents is None
        before = await _counts(session)
        command = await _command(
            session,
            review_id,
            "keep_duplicate",
            generation=5,
            evidence_version_ids=tuple(f"later-{source}" for source in selected),
        )
        if recover:
            await apply_released_correction(session, "owner", command)
        else:
            with pytest.raises(Conflict, match="not the original duplicate"):
                await apply_released_correction(session, "owner", command)
        await session.commit()
    if not recover:
        async with database.session() as session:
            state = await session.get(State, ("owner", "state"))
            assert state is not None
            assert (state.processed_generation, state.decision_version) == (4, 4)
            assert await _counts(session) == before
        return
    await _drain(database, 5, 5)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        assert state is not None and survivor is not None and review is not None
        assert (state.processed_generation, state.decision_version) == (5, 5)
        assert survivor.expected_cents == 1200 and review.expected_cents is None
        assert await _counts(session) == (
            before[0] + 1,
            before[1] + len(selected),
            before[2] + len(selected),
        )


@pytest.mark.asyncio
async def test_late_released_correction_failure_rolls_back_after_caught_error(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Third Vendor", 5000)
    async with database.session() as session:
        before = await _counts(session)
        old_review = await session.get(Stream, ("owner", review_id))
        old_survivor = await session.get(Stream, ("owner", "left"))
        assert old_review is not None and old_survivor is not None
        old_versions = (old_review.version, old_survivor.version)
        await session.execute(
            text("""CREATE TRIGGER test_reject_released_correction
                BEFORE INSERT ON si_memberships
                WHEN NEW.valid_from = 4 AND NEW.source_id = 'b-2'
                BEGIN SELECT RAISE(ABORT, 'late correction rejection'); END""")
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(IntegrityError, match="late correction rejection"):
            await apply_released_correction(
                session, "owner", await _command(session, review_id, "rereview")
            )
        await session.commit()
    async with database.session() as session:
        after = await _counts(session)
        state = await session.get(State, ("owner", "state"))
        review = await session.get(Stream, ("owner", review_id))
        survivor = await session.get(Stream, ("owner", "left"))
        assert state is not None and review is not None and survivor is not None
        assert after == before
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (
            4,
            3,
            3,
        )
        assert (review.version, survivor.version) == old_versions
        assert review.expected_cents == 1200


async def _renewed_duplicate_return_after_absence(
    database, absent_generations: int, changed: str | None
) -> tuple[str, int, tuple[int, int, int]]:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(
        database, "Streamly", 1200, evidence_overrides={"category": "entertainment"}
    )
    async with database.session() as session:
        await apply_released_correction(
            session, "owner", await _command(session, review_id, "keep_duplicate")
        )
        await session.commit()
    await _drain(database, 4, 4)
    async with database.session() as session:
        for source in ("b-1", "b-2", "b-3"):
            approved = await session.get(EvidenceVersion, ("owner", f"again-{source}"))
            assert approved is not None
            approved.valid_to = 5
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 5
        await session.commit()
    await _drain(database, 5, 4)
    for generation in range(6, 5 + absent_generations):
        async with database.session() as session:
            state = await session.get(State, ("owner", "state"))
            assert state is not None
            state.generation = generation
            await session.commit()
        await _drain(database, generation, 4)
    return_generation = 5 + absent_generations
    async with database.session() as session:
        before = await _counts(session)
        if changed == "amount":
            cached = await session.get(Transaction, "tx-b-1")
            assert cached is not None
            cached.amount_cents = 1300
            await session.flush()
        for source in ("b-1", "b-2", "b-3"):
            approved = await session.get(EvidenceVersion, ("owner", f"again-{source}"))
            assert approved is not None
            session.add(
                EvidenceVersion(
                    owner_id="owner",
                    id=f"returned-{source}",
                    source_id=source,
                    valid_from=return_generation,
                    connection_id=approved.connection_id,
                    card_id=approved.card_id,
                    institution_id=approved.institution_id,
                    posted_date=approved.posted_date,
                    amount_cents=(
                        1300
                        if changed == "amount" and source == "b-1"
                        else approved.amount_cents
                    ),
                    currency=approved.currency,
                    currency_source=approved.currency_source,
                    merchant_id=approved.merchant_id,
                    merchant=approved.merchant,
                    descriptor=approved.descriptor,
                    category=(
                        "shopping"
                        if changed == "category" and source == "b-1"
                        else approved.category
                    ),
                    predecessor_id=approved.predecessor_id,
                    observed_at=OBSERVED + timedelta(days=return_generation),
                )
            )
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = return_generation
        await session.commit()
    return review_id, return_generation, before


@pytest.mark.parametrize("absent_generations", [1, 2])
@pytest.mark.asyncio
async def test_renewed_duplicate_same_facts_return_after_processed_absence(
    database, absent_generations
) -> None:
    review_id, generation, before = await _renewed_duplicate_return_after_absence(
        database, absent_generations, None
    )
    await _drain(database, generation, 4)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        assert state is not None and survivor is not None and review is not None
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (generation, generation, 4)
        assert survivor.expected_cents == 1200
        assert review.expected_cents is None and review.next_date is None
        assert await _counts(session) == before
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "owner",
                    Membership.source_id.in_(("b-1", "b-2", "b-3")),
                    Membership.valid_to.is_(None),
                )
            )
        ).all()
        assert members == []
    await _drain(database, generation, 4)
    async with database.session() as session:
        assert await _counts(session) == before


@pytest.mark.parametrize("changed", ["category", "amount"])
@pytest.mark.asyncio
async def test_renewed_duplicate_changed_return_after_processed_absence_stays_dirty(
    database, changed
) -> None:
    review_id, generation, before = await _renewed_duplicate_return_after_absence(
        database, 1, changed
    )
    with pytest.raises(Conflict, match="excluded source evidence changed"):
        await _drain(database, generation, 4)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        assert state is not None and survivor is not None and review is not None
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (generation, generation - 1, 4)
        assert survivor.expected_cents == 1200 and review.expected_cents is None
        assert await _counts(session) == before
