"""Guarded owner merge over current migrated subscription evidence."""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models import BankConnection, CardAccount, Owner, Transaction
from app.reporting.domain import Evidence, Frequency, Money
from app.subscriptions.decisions import DecisionCommand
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
from app.subscriptions.reconcile import Conflict, apply_decision, reconcile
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
