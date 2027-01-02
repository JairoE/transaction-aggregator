"""Released corrections stay drainable without reviving withdrawn consent."""

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models import BankConnection, Transaction
from app.subscriptions.decisions import (
    DecisionCommand,
    ResolveMergeExclusionCommand,
)
from app.subscriptions.detection import DetectionConfig, detect
from app.subscriptions.eligibility import to_evidence
from app.subscriptions.grouping import group
from app.subscriptions.models import (
    EvidenceVersion,
    Membership,
    Source,
    State,
    Stream,
)
from app.subscriptions.reconcile import (
    Conflict,
    apply_decision,
    apply_merge_exclusion_release,
    apply_released_correction,
    reconcile,
)
from app.subscriptions.store import load_evidence
from tests.services.test_si_merge import DAY, OBSERVED
from tests.services.test_si_released_correction import (
    _change_released,
    _command,
    _released_review,
)

B_SOURCES = ("b-1", "b-2", "b-3")
_FACTS = (
    "connection_id",
    "card_id",
    "institution_id",
    "posted_date",
    "amount_cents",
    "currency",
    "currency_source",
    "merchant",
    "descriptor",
    "category",
)


async def _drain(database, as_of: date = DAY) -> None:
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        rows = await load_evidence(
            session,
            "owner",
            state.generation,
            decision_version=state.decision_version,
        )
        raw = detect(
            group(tuple(to_evidence(row) for row in rows), as_of),
            as_of,
            DetectionConfig(),
        )
        await reconcile(session, "owner", state.generation, as_of, raw)
        await session.commit()


async def _sync(database, *, corrected=(), removed=(), added=(), **facts) -> int:
    """Commit one bank generation, as a sync would, without draining it."""
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        state.generation += 1
        generation = state.generation
        for source in (*corrected, *removed):
            old = await session.scalar(
                select(EvidenceVersion).where(
                    EvidenceVersion.source_id == source,
                    EvidenceVersion.valid_to.is_(None),
                )
            )
            old.valid_to = generation
            if source in removed:
                continue
            values = {field: getattr(old, field) for field in _FACTS} | facts
            tx = await session.get(Transaction, f"tx-{source}")
            tx.name, tx.amount_cents = values["merchant"], values["amount_cents"]
            await session.flush()
            session.add(
                EvidenceVersion(
                    owner_id="owner",
                    id=f"g{generation}-{source}",
                    source_id=source,
                    valid_from=generation,
                    observed_at=OBSERVED + timedelta(days=1),
                    **values,
                )
            )
        for source, card, posted, merchant, amount in added:
            session.add(
                Transaction(
                    id=f"tx-{source}",
                    plaid_transaction_id=source,
                    card_account_id=card,
                    name=merchant,
                    posted_date=posted,
                    amount_cents=amount,
                    currency_code="USD",
                    pending=False,
                )
            )
            await session.flush()
            session.add(
                Source(
                    id=source,
                    owner_id="owner",
                    connection_id="bank",
                    card_id=card,
                    provider_id=source,
                )
            )
            await session.flush()
            session.add(
                EvidenceVersion(
                    owner_id="owner",
                    id=f"g{generation}-{source}",
                    source_id=source,
                    valid_from=generation,
                    connection_id="bank",
                    card_id=card,
                    institution_id="institution",
                    posted_date=posted,
                    amount_cents=amount,
                    currency="USD",
                    currency_source="explicit",
                    merchant=merchant,
                    descriptor=merchant.upper(),
                    category="subscription",
                    observed_at=OBSERVED + timedelta(days=1),
                )
            )
        await session.commit()
        return generation


async def _correct(database, review_id, disposition, generation, **overrides) -> None:
    async with database.session() as session:
        fields = {
            "generation": generation,
            "evidence_version_ids": tuple(f"g{generation}-{s}" for s in B_SOURCES),
        } | overrides
        await apply_released_correction(
            session,
            "owner",
            await _command(session, review_id, disposition, **fields),
        )
        await session.commit()


async def _streams(database) -> dict[str, tuple]:
    async with database.session() as session:
        return {
            row.id: (row.version, row.expected_cents, row.next_date, row.reasons)
            for row in (await session.scalars(select(Stream))).all()
        }


@pytest.mark.asyncio
async def test_price_conflict_on_confirmed_release_survives_reruns(database) -> None:
    review_id = await _released_review(database, confirmed=True)
    assert (await _streams(database))[review_id][1] == 1200
    as_of = date(2026, 4, 20)
    await _sync(
        database,
        added=(("b-4", "card-b", date(2026, 4, 5), "Different Vendor", 1800),),
    )
    async with database.session() as session:
        bank = await session.get(BankConnection, "bank")
        bank.last_successful_sync_at = OBSERVED + timedelta(days=31)
        await session.commit()
    await _drain(database, as_of)
    first = await _streams(database)
    assert first[review_id][1:3] == (None, None)
    await _drain(database, as_of)
    assert await _streams(database) == first
    await _sync(database)
    await _drain(database, as_of)
    assert (await _streams(database))[review_id][1:3] == (None, None)


@pytest.mark.asyncio
async def test_unrelated_choice_cannot_hide_future_dated_reset(database) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _sync(
        database,
        added=tuple(
            (f"{name}-{month}", card, date(2026, month, 12), "Musicbox", 900)
            for name, card in (("x", "card-a"), ("y", "card-b"))
            for month in (1, 2, 3)
        ),
    )
    await _drain(database)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        owners = {
            row.source_id: row.stream_id
            for row in await session.scalars(
                select(Membership).where(Membership.valid_to.is_(None))
            )
        }
        kept = await session.get(Stream, ("owner", owners["x-1"]))
        retired = await session.get(Stream, ("owner", owners["y-1"]))
        kept_id, retired_id = kept.id, retired.id
        await apply_decision(
            session,
            "owner",
            DecisionCommand(
                stream_id=kept_id,
                version=kept.version,
                decision_version=state.decision_version,
                generation=state.generation,
                action="merge",
                effective_date=DAY,
                related_id=retired_id,
                related_version=retired.version,
                canonical_ids=("x-1", "x-2", "x-3"),
            ),
        )
        await session.commit()
    await _drain(database)
    await _sync(database, corrected=B_SOURCES, amount_cents=1250)
    generation = await _sync(
        database,
        corrected=("y-1", "y-2", "y-3"),
        merchant="Podworld",
        descriptor="PODWORLD",
    )
    await _correct(
        database,
        review_id,
        "rereview",
        generation,
        evidence_version_ids=tuple(f"g{generation - 1}-{s}" for s in B_SOURCES),
        effective_date=DAY + timedelta(days=1),
    )
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        kept = await session.get(Stream, ("owner", kept_id))
        retired = await session.get(Stream, ("owner", retired_id))
        await apply_merge_exclusion_release(
            session,
            "owner",
            ResolveMergeExclusionCommand(
                generation=generation,
                decision_version=state.decision_version,
                survivor_id=kept_id,
                survivor_version=kept.version,
                retired_id=retired_id,
                retired_version=retired.version,
                evidence_version_ids=tuple(
                    f"g{generation}-y-{month}" for month in (1, 2, 3)
                ),
                effective_date=DAY,
            ),
        )
        await session.commit()
    with pytest.raises(Conflict, match="date is not yet effective"):
        await _drain(database)
    await _drain(database, DAY + timedelta(days=1))
    assert (await _streams(database))[review_id][1:3] == (None, None)


@pytest.mark.parametrize("disposition", ["keep_duplicate", "rereview"])
@pytest.mark.asyncio
async def test_sync_between_choice_and_drain_keeps_the_choice(
    database, disposition
) -> None:
    review_id = await _released_review(database, confirmed=True)
    merchant = "Streamly" if disposition == "keep_duplicate" else "Third Vendor"
    await _change_released(database, merchant, 1200)
    await _correct(
        database,
        review_id,
        disposition,
        4,
        evidence_version_ids=tuple(f"again-{s}" for s in B_SOURCES),
    )
    await _sync(database)
    await _drain(database)
    streams = await _streams(database)
    assert streams["left"][1] == 1200
    assert streams[review_id][1:3] == (None, None)


@pytest.mark.asyncio
async def test_sync_changing_an_undrained_duplicate_can_be_chosen_again(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Streamly", 1200)
    await _correct(
        database,
        review_id,
        "keep_duplicate",
        4,
        evidence_version_ids=tuple(f"again-{s}" for s in B_SOURCES),
    )
    generation = await _sync(
        database,
        corrected=B_SOURCES,
        merchant="Third Vendor",
        descriptor="THIRD VENDOR",
        amount_cents=5000,
    )
    with pytest.raises(Conflict, match="owner review required"):
        await _drain(database)
    await _correct(database, review_id, "rereview", generation)
    await _drain(database)
    streams = await _streams(database)
    assert streams["left"][1] == 1200
    assert streams[review_id][1:3] == (None, None)


@pytest.mark.parametrize("removed", [("a-1", "a-2"), ("a-1", "a-2", "a-3")])
@pytest.mark.asyncio
async def test_losing_kept_charges_does_not_block_a_released_plan(
    database, removed
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _sync(database, removed=removed)
    await _drain(database)
    streams = await _streams(database)
    assert streams[review_id][1] == 1200
    # A null date marks the survivor as having no usable forecast.
    assert streams["left"][2] is None


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.asyncio
async def test_rereview_rerun_changes_nothing_and_can_be_confirmed(
    database, confirmed
) -> None:
    review_id = await _released_review(database, confirmed=confirmed)
    await _change_released(database, "Third Vendor", 5000)
    await _correct(
        database,
        review_id,
        "rereview",
        4,
        evidence_version_ids=tuple(f"again-{s}" for s in B_SOURCES),
    )
    await _drain(database)
    first = await _streams(database)
    await _drain(database)
    assert await _streams(database) == first
    assert first[review_id][1:3] == (None, None)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        await apply_decision(
            session,
            "owner",
            DecisionCommand(
                stream_id=review_id,
                version=first[review_id][0],
                decision_version=state.decision_version,
                generation=4,
                action="confirm",
                effective_date=DAY,
            ),
        )
        await session.commit()
    await _drain(database)
    confirmed_streams = await _streams(database)
    assert confirmed_streams[review_id][1] == 5000
    assert confirmed_streams["left"][1] == 1200
