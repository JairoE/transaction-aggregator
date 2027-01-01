"""Owner-scoped decision writes over a migrated SQLite cache."""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select

from app.models import BankConnection, CardAccount, Owner, Transaction
from app.reporting.domain import Evidence, Frequency, Money
from app.subscriptions.decisions import DecisionCommand, UNSET
from app.subscriptions.detection import DetectionConfig, detect
from app.subscriptions.grouping import group
from app.subscriptions.models import (
    Decision,
    EvidenceVersion,
    Membership,
    Source,
    State,
    Stream,
)

DAY = date(2026, 3, 20)
OBSERVED = datetime(2026, 3, 20, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_external_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)


def _evidence(source: str, posted: date, currency: str = "USD") -> Evidence:
    return Evidence(
        source,
        "card-a",
        "institution",
        posted,
        1200,
        currency,
        "explicit",
        None,
        "Water Utility",
        "WATER UTILITY",
        "utilities",
        None,
        OBSERVED,
    )


def _prediction(dates: tuple[date, date, date], currency: str = "USD"):
    rows = tuple(_evidence(f"source-{i}", day, currency) for i, day in enumerate(dates))
    (prediction,) = detect(group(rows, DAY), DAY, DetectionConfig())
    assert prediction.expected == Money(currency, 1200)
    return rows, prediction


async def _seed(database, *, evidence: bool = True) -> str | None:
    rows, prediction = _prediction(
        (date(2026, 1, 5), date(2026, 2, 5), date(2026, 3, 5))
    )
    async with database.session() as session:
        for owner in ("a", "b"):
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
                    algorithm_version="2",
                    config_version="1",
                )
            )
            session.add(
                Stream(
                    owner_id=owner,
                    id="stream",
                    status="active",
                    version=0,
                    prediction_key=prediction.key if evidence else None,
                    kind=prediction.kind.value if evidence else None,
                    confidence=prediction.confidence.value if evidence else None,
                    frequency=prediction.frequency.value if evidence else None,
                    anchor=prediction.anchor if evidence else None,
                    next_date=prediction.next_date if evidence else None,
                    expected_cents=1200 if evidence else None,
                    expected_currency="USD" if evidence else None,
                )
            )
        if evidence:
            session.add(
                BankConnection(
                    id="bank-a",
                    owner_id="a",
                    bank_slug="example",
                    institution_id="institution",
                    institution_name="Example",
                    plaid_environment="sandbox",
                )
            )
            session.add(
                CardAccount(
                    id="card-a",
                    connection_id="bank-a",
                    plaid_account_id="account-a",
                    name="Example",
                )
            )
            for row in rows:
                session.add(
                    Transaction(
                        id=f"tx-{row.id}",
                        plaid_transaction_id=row.id,
                        card_account_id="card-a",
                        name="Water Utility",
                        amount_cents=1200,
                        currency_code="USD",
                        posted_date=row.posted_date,
                        pending=False,
                    )
                )
            await session.flush()
            for row in rows:
                session.add(
                    Source(
                        id=row.id,
                        owner_id="a",
                        connection_id="bank-a",
                        card_id="card-a",
                        provider_id=row.id,
                    )
                )
            await session.flush()
            for row in rows:
                session.add(
                    EvidenceVersion(
                        id=f"version-{row.id}",
                        owner_id="a",
                        source_id=row.id,
                        valid_from=1,
                        connection_id="bank-a",
                        card_id="card-a",
                        institution_id="institution",
                        posted_date=row.posted_date,
                        amount_cents=1200,
                        currency="USD",
                        currency_source="explicit",
                        merchant="Water Utility",
                        descriptor="WATER UTILITY",
                        category="utilities",
                        observed_at=OBSERVED,
                    )
                )
                session.add(
                    Membership(
                        id=f"membership-{row.id}",
                        owner_id="a",
                        stream_id="stream",
                        source_id=row.id,
                        valid_from=1,
                    )
                )
        await session.commit()
    return prediction.key if evidence else None


def _command(
    action: str,
    *,
    version: int = 0,
    decision_version: int = 0,
    generation: int = 1,
    **kwargs,
) -> DecisionCommand:
    return DecisionCommand(
        "stream", version, decision_version, generation, action, DAY, **kwargs
    )


async def _count(session, owner: str) -> int:
    return await session.scalar(
        select(func.count()).select_from(Decision).where(Decision.owner_id == owner)
    )


async def test_confirm_round_trip_and_stale_owner_stream_fences(database) -> None:
    from app.subscriptions.decision_store import (
        Conflict,
        apply_decision,
        latest_settings,
    )

    await _seed(database)
    async with database.session() as session:
        (result,) = await apply_decision(session, "a", _command("confirm"))
        assert (result.version, result.decision_version) == (1, 1)
        assert await _count(session, "a") == 1
        assert await _count(session, "b") == 0
        stream = await session.get(Stream, ("a", "stream"))
        assert stream.next_date is None and stream.expected_cents is None
        await session.commit()
    async with database.session() as session:
        settings = await latest_settings(session, "a", "stream")
        assert settings.confirmed
        assert settings.confirmed_frequency is Frequency.MONTHLY
        assert settings.confirmed_currency == "USD"
        assert settings.confirmed_anchor == date(2026, 1, 5)
        assert not settings.cadence_confirmation_pending
        for stale in (
            _command("confirm"),
            _command("edit", version=1, decision_version=0, name="New"),
            _command("edit", version=0, decision_version=1, name="New"),
            _command("edit", version=1, decision_version=1, generation=2),
        ):
            with pytest.raises(Conflict):
                await apply_decision(session, "a", stale)
        assert await _count(session, "a") == 1
        other = await session.get(Stream, ("b", "stream"))
        assert other.version == 0 and other.expected_cents == 1200
        assert (await session.get(State, ("b", "state"))).decision_version == 0


async def test_cached_stream_cannot_accept_stale_command_after_reconciliation(
    database,
) -> None:
    from app.subscriptions.decision_store import Conflict, apply_decision

    await _seed(database)
    async with database.session() as stale:
        cached_state = await stale.get(State, ("a", "state"))
        cached_stream = await stale.get(Stream, ("a", "stream"))
        assert cached_state.decision_version == 0
        assert cached_stream.version == 0
        await stale.commit()  # Keep ORM objects but release the SQLite read snapshot.

        async with database.session() as newer:
            stream = await newer.get(Stream, ("a", "stream"))
            stream.version = 1
            stream.expected_cents = 1500
            stream.next_date = date(2026, 4, 5)
            await newer.commit()

        with pytest.raises(Conflict, match="stream version"):
            await apply_decision(stale, "a", _command("dismiss"))
        await stale.commit()  # A rejected command must be safe even if caller commits.

    async with database.session() as session:
        stream = await session.get(Stream, ("a", "stream"))
        state = await session.get(State, ("a", "state"))
        other = await session.get(Stream, ("b", "stream"))
        assert (stream.version, stream.expected_cents, stream.next_date) == (
            1,
            1500,
            date(2026, 4, 5),
        )
        assert state.decision_version == 0 and await _count(session, "a") == 0
        assert other.version == 0 and other.expected_cents == 1200


async def test_cached_owner_state_cannot_accept_stale_decision_version(
    database,
) -> None:
    from app.subscriptions.decision_store import Conflict, apply_decision

    await _seed(database)
    async with database.session() as session:
        session.add(Stream(owner_id="a", id="other", status="unsupported"))
        await session.commit()

    async with database.session() as stale:
        cached_state = await stale.get(State, ("a", "state"))
        assert cached_state.decision_version == 0
        await stale.commit()

        async with database.session() as newer:
            await apply_decision(
                newer, "a", DecisionCommand("other", 0, 0, 1, "dismiss", DAY)
            )
            await newer.commit()

        with pytest.raises(Conflict, match="owner subscription version"):
            await apply_decision(stale, "a", _command("dismiss"))
        await stale.commit()

    async with database.session() as session:
        state = await session.get(State, ("a", "state"))
        stream = await session.get(Stream, ("a", "stream"))
        other = await session.get(Stream, ("a", "other"))
        other_owner = await session.get(State, ("b", "state"))
        assert state.decision_version == 1 and await _count(session, "a") == 1
        assert stream.version == 0 and stream.expected_cents == 1200
        assert other.version == 1
        assert other_owner.decision_version == 0


async def test_edit_pending_reconfirm_and_safe_null_clears(database) -> None:
    from app.subscriptions.decision_store import apply_decision, latest_settings

    await _seed(database)
    async with database.session() as session:
        await apply_decision(session, "a", _command("confirm"))
        await apply_decision(
            session,
            "a",
            _command("edit", version=1, decision_version=1, frequency=Frequency.WEEKLY),
        )
        await session.commit()
    async with database.session() as session:
        pending = await latest_settings(session, "a", "stream")
        assert pending.confirmed and pending.cadence_confirmation_pending
        assert pending.confirmed_frequency is Frequency.MONTHLY
        await apply_decision(
            session, "a", _command("confirm", version=2, decision_version=2)
        )
        refreshed = await latest_settings(session, "a", "stream")
        assert refreshed.confirmed_frequency is Frequency.WEEKLY
        assert not refreshed.cadence_confirmation_pending
        await apply_decision(
            session,
            "a",
            _command(
                "edit",
                version=3,
                decision_version=3,
                name=None,
                frequency=None,
                expected=None,
            ),
        )
        cleared = await latest_settings(session, "a", "stream")
        assert (cleared.name, cleared.frequency, cleared.expected) == (
            None,
            None,
            None,
        )
        assert cleared.confirmed_frequency is Frequency.WEEKLY
        assert await _count(session, "a") == 4


async def test_no_detector_proof_rejects_confirm_without_any_write(database) -> None:
    from app.subscriptions.decision_store import NotFound, apply_decision

    await _seed(database, evidence=False)
    async with database.session() as session:
        for owner, command, error in (
            ("missing", _command("confirm"), NotFound),
            ("a", _command("confirm"), ValueError),
            ("a", _command("merge"), ValueError),
            ("a", _command("confirm_currency"), ValueError),
        ):
            with pytest.raises(error):
                await apply_decision(session, owner, command)
        assert await _count(session, "a") == 0
        assert (await session.get(State, ("a", "state"))).decision_version == 0


async def test_override_currency_and_membership_proof_are_checked(database) -> None:
    from app.subscriptions.decision_store import apply_decision

    await _seed(database)
    async with database.session() as session:
        with pytest.raises(ValueError, match="currency"):
            await apply_decision(
                session, "a", _command("edit", expected=Money("EUR", 1200))
            )
        membership = await session.get(Membership, ("a", "membership-source-2"))
        await session.delete(membership)
        await session.flush()
        with pytest.raises(ValueError, match="verified"):
            await apply_decision(session, "a", _command("confirm"))
        assert await _count(session, "a") == 0


async def test_legacy_confirmed_row_keeps_history_without_forward_provenance(
    database,
) -> None:
    from app.subscriptions.decision_store import latest_settings
    from app.subscriptions.reconcile import Link, resolve

    await _seed(database)
    async with database.session() as session:
        session.add(
            Decision(
                id="legacy",
                owner_id="a",
                stream_id="stream",
                version=1,
                action="confirm",
                effective_date=DAY,
                confirmed=True,
                dismissed=False,
            )
        )
        await session.commit()
    async with database.session() as session:
        setting = await latest_settings(session, "a", "stream")
        assert setting.confirmed
        assert setting.confirmed_frequency is None
        assert setting.confirmed_currency is None
        assert setting.confirmed_anchor is None
        assert setting.name is None and setting.expected is None
        _, prediction = _prediction(
            (date(2026, 1, 5), date(2026, 2, 5), date(2026, 3, 5))
        )
        (resolved,) = resolve(
            (prediction,),
            (setting,),
            (
                Link(
                    "stream",
                    prediction.key,
                    prediction.evidence_ids,
                    last_posted=date(2026, 3, 5),
                    covered_through=DAY,
                ),
            ),
            DAY,
        )
        assert resolved.historically_recognized
        assert not resolved.included
        assert resolved.expected is None and resolved.next_date is None


async def test_unset_marker_does_not_clear_existing_override(database) -> None:
    from app.subscriptions.decision_store import apply_decision, latest_settings

    await _seed(database, evidence=False)
    async with database.session() as session:
        await apply_decision(session, "a", _command("edit", name="Utility"))
        await apply_decision(
            session, "a", _command("edit", version=1, decision_version=1, name=UNSET)
        )
        assert (await latest_settings(session, "a", "stream")).name == "Utility"


async def test_corrected_same_sources_rebind_currency_and_anchor_only_on_confirm(
    database,
) -> None:
    from app.subscriptions.decision_store import apply_decision, latest_settings

    await _seed(database)
    async with database.session() as session:
        await apply_decision(session, "a", _command("confirm"))
        await session.commit()
    dates = (date(2026, 1, 16), date(2026, 2, 16), date(2026, 3, 16))
    _, corrected = _prediction(dates, "CAD")
    async with database.session() as session:
        for i, day in enumerate(dates):
            source = f"source-{i}"
            old = await session.get(EvidenceVersion, ("a", f"version-{source}"))
            old.valid_to = 2
            tx = await session.get(Transaction, f"tx-{source}")
            tx.posted_date = day
            tx.currency_code = "CAD"
        await session.flush()
        for i, day in enumerate(dates):
            source = f"source-{i}"
            session.add(
                EvidenceVersion(
                    id=f"corrected-{source}",
                    owner_id="a",
                    source_id=source,
                    valid_from=2,
                    connection_id="bank-a",
                    card_id="card-a",
                    institution_id="institution",
                    posted_date=day,
                    amount_cents=1200,
                    currency="CAD",
                    currency_source="explicit",
                    merchant="Water Utility",
                    descriptor="WATER UTILITY",
                    category="utilities",
                    observed_at=OBSERVED,
                )
            )
        state = await session.get(State, ("a", "state"))
        state.generation = state.processed_generation = 2
        stream = await session.get(Stream, ("a", "stream"))
        stream.prediction_key = corrected.key
        await session.commit()
    async with database.session() as session:
        old_choice = await latest_settings(session, "a", "stream")
        assert old_choice.confirmed_currency == "USD"
        assert old_choice.confirmed_anchor == date(2026, 1, 5)
        with pytest.raises(ValueError, match="currency"):
            await apply_decision(
                session,
                "a",
                _command(
                    "edit",
                    version=1,
                    decision_version=1,
                    generation=2,
                    expected=Money("USD", 1300),
                ),
            )
        assert await _count(session, "a") == 1
        await apply_decision(
            session,
            "a",
            _command("confirm", version=1, decision_version=1, generation=2),
        )
        rebound = await latest_settings(session, "a", "stream")
        assert rebound.confirmed_currency == "CAD"
        assert rebound.confirmed_anchor == date(2026, 1, 16)
        assert rebound.confirmed_frequency is Frequency.MONTHLY
        assert await _count(session, "a") == 2


async def test_missing_merged_and_nondefault_config_fail_closed(database) -> None:
    from app.subscriptions.decision_store import Conflict, NotFound, apply_decision

    await _seed(database)
    async with database.session() as session:
        with pytest.raises(NotFound):
            await apply_decision(
                session,
                "a",
                DecisionCommand("absent", 0, 0, 1, "dismiss", DAY),
            )
        state = await session.get(State, ("a", "state"))
        state.config_version = "nondefault"
        await session.flush()
        with pytest.raises(ValueError, match="verified"):
            await apply_decision(session, "a", _command("confirm"))
        state.config_version = "1"
        stream = await session.get(Stream, ("a", "stream"))
        session.add(Stream(id="survivor", owner_id="a", status="unsupported"))
        await session.flush()
        stream.status = "merged"
        stream.survivor_id = "survivor"
        await session.flush()
        with pytest.raises(Conflict):
            await apply_decision(session, "a", _command("dismiss"))
        assert await _count(session, "a") == 0


async def test_dispositions_append_and_dirty_generation_rejects_edit(database) -> None:
    from app.subscriptions.decision_store import (
        Conflict,
        apply_decision,
        latest_settings,
    )

    await _seed(database)
    async with database.session() as session:
        await apply_decision(session, "a", _command("dismiss"))
        await apply_decision(
            session, "a", _command("cancel", version=1, decision_version=1)
        )
        canceled = await session.get(Stream, ("a", "stream"))
        assert canceled.status == "canceled" and canceled.next_date is None
        await apply_decision(
            session, "a", _command("restore", version=2, decision_version=2)
        )
        restored = await session.get(Stream, ("a", "stream"))
        assert restored.status == "unsupported"
        settings = await latest_settings(session, "a", "stream")
        assert not settings.dismissed and settings.canceled_on is None
        assert await _count(session, "a") == 3
        state = await session.get(State, ("a", "state"))
        state.generation = 2
        await session.flush()
        with pytest.raises(Conflict):
            await apply_decision(
                session,
                "a",
                _command(
                    "edit", version=3, decision_version=3, generation=2, name="New"
                ),
            )
        assert await _count(session, "a") == 3
        state.generation = 1
        await session.flush()
        with pytest.raises(Conflict):
            await apply_decision(
                session,
                "a",
                DecisionCommand("stream", 3, 3, 1, "cancel", date(2026, 3, 21)),
            )
        assert await _count(session, "a") == 3
