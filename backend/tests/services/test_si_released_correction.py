"""Exact dirty-generation owner choices for a changed released merge duplicate."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import Transaction
from app.subscriptions.decisions import (
    DecisionCommand,
    ResolveReleasedCorrectionCommand,
)
from app.subscriptions.detection import DetectionConfig, detect
from app.subscriptions.eligibility import to_evidence
from app.subscriptions.grouping import group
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
    apply_decision,
    apply_merge_exclusion_release,
    apply_released_correction,
    reconcile,
)
from app.subscriptions.store import load_evidence
from tests.services.test_si_merge import (
    DAY,
    OBSERVED,
    _merged_corrected,
    _release_command,
)


async def _drain(database, generation: int, decision_version: int) -> None:
    async with database.session() as session:
        rows = await load_evidence(
            session, "owner", generation, decision_version=decision_version
        )
        raw = detect(
            group(tuple(to_evidence(row) for row in rows), DAY),
            DAY,
            DetectionConfig(),
        )
        await reconcile(session, "owner", generation, DAY, raw)
        await session.commit()


async def _released_review(database, *, confirmed: bool) -> str:
    await _merged_corrected(database)
    async with database.session() as session:
        await apply_merge_exclusion_release(
            session, "owner", await _release_command(session)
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
        if confirmed:
            await apply_decision(
                session,
                "owner",
                DecisionCommand(
                    stream_id=review_id,
                    version=review.version,
                    decision_version=2,
                    generation=3,
                    action="confirm",
                    effective_date=DAY,
                ),
            )
            await session.commit()
    if confirmed:
        await _drain(database, 3, 3)
    return review_id


async def _change_released(
    database,
    merchant: str,
    amount: int,
    *,
    descriptor: str | None = None,
    evidence_overrides: dict[str, object] | None = None,
    posted_shift_days: int = 0,
) -> None:
    async with database.session() as session:
        for source in ("b-1", "b-2", "b-3"):
            old = await session.get(EvidenceVersion, ("owner", f"corrected-{source}"))
            tx = await session.get(Transaction, f"tx-{source}")
            assert old is not None and tx is not None
            old.valid_to = 4
            tx.amount_cents = amount
            tx.name = merchant
            posted_date = old.posted_date + timedelta(days=posted_shift_days)
            tx.posted_date = posted_date
            if evidence_overrides:
                if "card_id" in evidence_overrides:
                    source_row = await session.get(Source, ("owner", source))
                    assert source_row is not None
                    source_row.card_id = evidence_overrides["card_id"]
                    tx.card_account_id = evidence_overrides["card_id"]
                if "currency" in evidence_overrides:
                    tx.currency_code = evidence_overrides["currency"]
            version = EvidenceVersion(
                owner_id="owner",
                id=f"again-{source}",
                source_id=source,
                valid_from=4,
                connection_id=old.connection_id,
                card_id=old.card_id,
                institution_id=old.institution_id,
                posted_date=posted_date,
                amount_cents=amount,
                currency=old.currency,
                currency_source=old.currency_source,
                merchant=merchant,
                descriptor=descriptor or merchant.upper(),
                category=old.category,
                observed_at=OBSERVED + timedelta(days=1),
            )
            for field, value in (evidence_overrides or {}).items():
                setattr(version, field, value)
            session.add(version)
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        state.generation = 4
        await session.commit()


async def _command(session, review_stream_id: str, disposition: str, **overrides):
    state = await session.get(State, ("owner", "state"))
    survivor = await session.get(Stream, ("owner", "left"))
    review = await session.get(Stream, ("owner", review_stream_id))
    assert state is not None and survivor is not None and review is not None
    fields = dict(
        generation=4,
        decision_version=state.decision_version,
        survivor_id="left",
        survivor_version=survivor.version,
        review_id=review_stream_id,
        review_version=review.version,
        evidence_version_ids=tuple(f"again-b-{month}" for month in (1, 2, 3)),
        effective_date=DAY,
        disposition=disposition,
    )
    fields.update(overrides)
    return ResolveReleasedCorrectionCommand(**fields)


@pytest.mark.asyncio
async def test_changed_released_plan_rereview_keeps_identity_without_old_money(
    database,
) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Third Vendor", 5000)
    with pytest.raises(Conflict, match="released source evidence changed"):
        await _drain(database, 4, 3)
    async with database.session() as session:
        changed = await apply_released_correction(
            session, "owner", await _command(session, review_id, "rereview")
        )
        assert [item.id for item in changed] == ["left", review_id]
        state = await session.get(State, ("owner", "state"))
        assert state is not None
        assert (state.processed_generation, state.decision_version) == (3, 4)
        latest = await session.scalar(
            select(Decision).where(Decision.owner_id == "owner", Decision.version == 4)
        )
        assert latest is not None
        assert latest.action == "edit" and latest.stream_id == review_id
        assert not latest.confirmed and latest.confirmed_anchor is None
        await session.commit()
    await _drain(database, 4, 4)
    async with database.session() as session:
        state = await session.get(State, ("owner", "state"))
        survivor = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        assert state is not None and survivor is not None and review is not None
        assert state.processed_generation == 4 and state.decision_version == 4
        assert survivor.expected_cents == 1200
        assert review.expected_cents is None and review.next_date is None
        assert review.status != "merged"
        owners = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "owner", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {row.stream_id for row in owners if row.source_id.startswith("b-")} == {
            review_id
        }
        assert all(
            row.valid_from == 4 for row in owners if row.source_id.startswith("b-")
        )
        latest = (
            await session.scalars(
                select(Assignment).where(
                    Assignment.owner_id == "owner", Assignment.decision_version == 4
                )
            )
        ).all()
        assert len(latest) == 3 and {row.action for row in latest} == {"release"}
    await _drain(database, 4, 4)
    async with database.session() as session:
        review = await session.get(Stream, ("owner", review_id))
        assert review is not None and review.expected_cents is None
        await apply_decision(
            session,
            "owner",
            DecisionCommand(
                stream_id=review_id,
                version=review.version,
                decision_version=4,
                generation=4,
                action="confirm",
                effective_date=DAY,
            ),
        )
        await session.commit()
    await _drain(database, 4, 5)
    async with database.session() as session:
        review = await session.get(Stream, ("owner", review_id))
        survivor = await session.get(Stream, ("owner", "left"))
        assert review is not None and survivor is not None
        assert review.expected_cents == 5000 and survivor.expected_cents == 1200


@pytest.mark.asyncio
async def test_restored_duplicate_can_be_explicitly_excluded_again(database) -> None:
    review_id = await _released_review(database, confirmed=True)
    await _change_released(database, "Streamly", 1200)
    with pytest.raises(Conflict, match="released source evidence changed"):
        await _drain(database, 4, 3)
    async with database.session() as session:
        await apply_released_correction(
            session, "owner", await _command(session, review_id, "keep_duplicate")
        )
        await session.commit()
    await _drain(database, 4, 4)
    async with database.session() as session:
        survivor = await session.get(Stream, ("owner", "left"))
        review = await session.get(Stream, ("owner", review_id))
        state = await session.get(State, ("owner", "state"))
        assert survivor is not None and review is not None and state is not None
        assert state.processed_generation == 4 and state.decision_version == 4
        assert survivor.expected_cents == 1200
        assert review.expected_cents is None and review.next_date is None
        latest = (
            await session.scalars(
                select(Assignment).where(
                    Assignment.owner_id == "owner", Assignment.decision_version == 4
                )
            )
        ).all()
        assert len(latest) == 3 and {row.action for row in latest} == {"exclude"}
        open_members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "owner", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {
            row.stream_id for row in open_members if row.source_id.startswith("b-")
        } == {"left"}
