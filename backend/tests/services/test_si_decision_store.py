"""Owner-scoped decision writes over a migrated SQLite cache."""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from app.models import BankConnection, CardAccount, Owner, Transaction
from app.reporting.domain import Evidence, Frequency, Money
from app.subscriptions.decisions import DecisionCommand, UNSET
from app.subscriptions.detection import ALGORITHM_VERSION, DetectionConfig, detect
from app.subscriptions.grouping import group
from app.subscriptions.models import (
    Assignment,
    CurrencyApproval,
    Decision,
    EvidenceVersion,
    Membership,
    Source,
    State,
    Stream,
)
from app.subscriptions.store import load_evidence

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
                    algorithm_version=ALGORITHM_VERSION,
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


async def _seed_legacy(database) -> tuple[str, ...]:
    """An active bank's retired card with unknown current USD provenance."""
    await _seed(database, evidence=False)
    dates = (date(2026, 1, 5), date(2026, 2, 5), date(2026, 3, 5))
    async with database.session() as session:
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
                name="Retired card",
                is_active=False,
            )
        )
        await session.flush()
        for i, day in enumerate(dates):
            session.add(
                Transaction(
                    id=f"tx-legacy-{i}",
                    plaid_transaction_id=f"legacy-{i}",
                    card_account_id="card-a",
                    name="Water Utility",
                    amount_cents=1200,
                    currency_code="USD",
                    posted_date=day,
                    pending=False,
                )
            )
        await session.flush()
        for i in range(3):
            session.add(
                Source(
                    id=f"legacy-{i}",
                    owner_id="a",
                    connection_id="bank-a",
                    card_id="card-a",
                    provider_id=f"legacy-{i}",
                )
            )
        await session.flush()
        for i, day in enumerate(dates):
            session.add(
                EvidenceVersion(
                    id=f"version-legacy-{i}",
                    owner_id="a",
                    source_id=f"legacy-{i}",
                    valid_from=1,
                    connection_id="bank-a",
                    card_id="card-a",
                    institution_id="institution",
                    posted_date=day,
                    amount_cents=1200,
                    currency=None if i == 0 else "USD",
                    currency_source="legacy_unknown",
                    merchant="Water Utility",
                    descriptor="WATER UTILITY",
                    category="utilities",
                    observed_at=OBSERVED,
                )
            )
            session.add(
                Membership(
                    id=f"membership-legacy-{i}",
                    owner_id="a",
                    stream_id="stream",
                    source_id=f"legacy-{i}",
                    valid_from=1,
                )
            )
        stream = await session.get(Stream, ("a", "stream"))
        stream.status = "unsupported"
        await session.commit()
    return tuple(f"version-legacy-{i}" for i in range(3))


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


async def test_legacy_currency_review_binds_exact_versions_and_rebuilds_after_reload(
    database,
) -> None:
    from app.subscriptions.reconcile import apply_decision

    versions = await _seed_legacy(database)
    async with database.session() as session:
        before = await load_evidence(session, "a", 1, decision_version=0)
        assert [row.currency for row in before] == [None, "USD", "USD"]
        assert {row.currency_source for row in before} == {"legacy_unknown"}
        (result,) = await apply_decision(
            session,
            "a",
            _command("confirm_currency", evidence_version_ids=versions, currency="USD"),
        )
        assert (result.version, result.decision_version) == (1, 1)
        stream = await session.get(Stream, ("a", "stream"))
        assert stream.next_date is None and stream.expected_cents is None
        await session.commit()
    async with database.session() as session:
        historic = await load_evidence(session, "a", 1, decision_version=0)
        current = await load_evidence(session, "a", 1, decision_version=1)
        assert [row.currency for row in historic] == [None, "USD", "USD"]
        assert {row.currency_source for row in historic} == {"legacy_unknown"}
        assert [row.currency for row in current] == ["USD", "USD", "USD"]
        assert {row.currency_source for row in current} == {"owner_confirmed"}
        assert (
            await session.scalar(select(func.count()).select_from(CurrencyApproval))
            == 3
        )
        assert (await session.get(State, ("a", "state"))).decision_version == 1
        assert (await session.get(State, ("b", "state"))).decision_version == 0
        decision = await session.scalar(
            select(Decision).where(Decision.owner_id == "a")
        )
        assert decision.action == "confirm_currency" and decision.version == 1
        assert decision.confirmed_frequency is None
        from app.subscriptions.eligibility import to_evidence
        from app.subscriptions.reconcile import reconcile

        predictions = detect(
            group(tuple(to_evidence(row) for row in current), DAY),
            DAY,
            DetectionConfig(),
        )
        assert len(predictions) == 1
        assert predictions[0].expected == Money("USD", 1200)
        await reconcile(session, "a", 1, DAY, predictions)
        await session.commit()
    async with database.session() as session:
        streams = (
            await session.scalars(select(Stream).where(Stream.owner_id == "a"))
        ).all()
        assert len(streams) == 1
        assert streams[0].expected_currency == "USD"


async def test_legacy_currency_review_rejects_invalid_batch_even_if_caller_commits(
    database,
) -> None:
    from app.subscriptions.reconcile import apply_decision

    versions = await _seed_legacy(database)
    attempts = (
        ("a", (*versions, "missing-version")),
        ("a", (versions[0], versions[0])),
        ("b", versions),
    )
    for owner, identifiers in attempts:
        async with database.session() as session:
            with pytest.raises(ValueError):
                await apply_decision(
                    session,
                    owner,
                    _command(
                        "confirm_currency",
                        evidence_version_ids=identifiers,
                        currency="USD",
                    ),
                )
            await session.commit()
    async with database.session() as session:
        assert await _count(session, "a") == 0
        assert await _count(session, "b") == 0
        assert (
            await session.scalar(select(func.count()).select_from(CurrencyApproval))
            == 0
        )
        assert await session.scalar(select(func.count()).select_from(Assignment)) == 0
        state = await session.get(State, ("a", "state"))
        assert state is not None
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (
            1,
            1,
            0,
        )
        assert (await session.get(Stream, ("a", "stream"))).version == 0
        assert await session.scalar(select(func.count()).select_from(Membership)) == 3


async def test_legacy_currency_review_requires_current_owner_and_stream_fences(
    database,
) -> None:
    from app.subscriptions.reconcile import Conflict, apply_decision

    versions = await _seed_legacy(database)
    for command in (
        _command(
            "confirm_currency",
            version=1,
            evidence_version_ids=versions,
            currency="USD",
        ),
        _command(
            "confirm_currency",
            decision_version=1,
            evidence_version_ids=versions,
            currency="USD",
        ),
        _command(
            "confirm_currency",
            generation=2,
            evidence_version_ids=versions,
            currency="USD",
        ),
    ):
        async with database.session() as session:
            with pytest.raises(Conflict):
                await apply_decision(session, "a", command)
            await session.commit()
    async with database.session() as session:
        assert await _count(session, "a") == 0
        assert (
            await session.scalar(select(func.count()).select_from(CurrencyApproval))
            == 0
        )
        assert (await session.get(State, ("a", "state"))).decision_version == 0
        assert (await session.get(Stream, ("a", "stream"))).version == 0


async def test_legacy_review_corrected_version_loses_old_approval(database) -> None:
    from app.subscriptions.reconcile import apply_decision

    versions = await _seed_legacy(database)
    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            _command("confirm_currency", evidence_version_ids=versions, currency="USD"),
        )
        await session.commit()
    async with database.session() as session:
        old = await session.get(EvidenceVersion, ("a", versions[0]))
        old.valid_to = 2
        await session.flush()
        session.add(
            EvidenceVersion(
                id="corrected-legacy-0",
                owner_id="a",
                source_id="legacy-0",
                valid_from=2,
                connection_id="bank-a",
                card_id="card-a",
                institution_id="institution",
                posted_date=date(2026, 1, 5),
                amount_cents=1200,
                currency=None,
                currency_source="legacy_unknown",
                merchant="Water Utility",
                descriptor="WATER UTILITY",
                category="utilities",
                observed_at=OBSERVED,
            )
        )
        state = await session.get(State, ("a", "state"))
        state.generation = state.processed_generation = 2
        await session.commit()
    async with database.session() as session:
        current = await load_evidence(session, "a", 2, decision_version=1)
        assert current[0].version_id == "corrected-legacy-0"
        assert current[0].currency is None
        assert current[0].currency_source == "legacy_unknown"
        assert {row.currency_source for row in current[1:]} == {"owner_confirmed"}
        with pytest.raises(ValueError):
            await apply_decision(
                session,
                "a",
                _command(
                    "confirm_currency",
                    version=1,
                    decision_version=1,
                    generation=2,
                    evidence_version_ids=(versions[0],),
                    currency="USD",
                ),
            )
        await session.commit()
    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            _command(
                "confirm_currency",
                version=1,
                decision_version=1,
                generation=2,
                evidence_version_ids=("corrected-legacy-0",),
                currency="USD",
            ),
        )
        await session.commit()
    async with database.session() as session:
        current = await load_evidence(session, "a", 2, decision_version=2)
        assert current[0].currency == "USD"
        assert current[0].currency_source == "owner_confirmed"
        assert (
            await session.scalar(select(func.count()).select_from(CurrencyApproval))
            == 4
        )


async def test_legacy_review_rejects_disconnected_and_explicit_evidence(
    database,
) -> None:
    from app.subscriptions.reconcile import apply_decision

    versions = await _seed_legacy(database)
    async with database.session() as session:
        await session.execute(
            update(BankConnection)
            .where(BankConnection.id == "bank-a")
            .values(lifecycle_status="disconnected")
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(ValueError):
            await apply_decision(
                session,
                "a",
                _command(
                    "confirm_currency",
                    evidence_version_ids=(versions[0],),
                    currency="USD",
                ),
            )
        await session.commit()
    async with database.session() as session:
        assert await _count(session, "a") == 0
        assert (
            await session.scalar(select(func.count()).select_from(CurrencyApproval))
            == 0
        )


async def test_legacy_review_rejects_explicit_currency_and_wrong_shape(
    database,
) -> None:
    from app.subscriptions.reconcile import apply_decision

    await _seed(database)
    for command in (
        _command(
            "confirm_currency",
            evidence_version_ids=("version-source-0",),
            currency="USD",
        ),
        _command(
            "confirm_currency",
            evidence_version_ids=("version-source-0",),
            currency="EUR",
        ),
        _command(
            "confirm_currency",
            evidence_version_ids=("version-source-0",),
            currency="USD",
            name="Unsafe combined edit",
        ),
    ):
        async with database.session() as session:
            with pytest.raises(ValueError):
                await apply_decision(session, "a", command)
            await session.commit()
    async with database.session() as session:
        assert await _count(session, "a") == 0
        assert (
            await session.scalar(select(func.count()).select_from(CurrencyApproval))
            == 0
        )


async def test_legacy_review_rejects_mixed_current_stream_currency(database) -> None:
    from app.subscriptions.reconcile import apply_decision

    versions = await _seed_legacy(database)
    async with database.session() as session:
        session.add(
            Transaction(
                id="tx-cad",
                plaid_transaction_id="cad",
                card_account_id="card-a",
                name="Water Utility",
                amount_cents=1200,
                currency_code="CAD",
                posted_date=date(2026, 3, 6),
                pending=False,
            )
        )
        await session.flush()
        session.add(
            Source(
                id="cad",
                owner_id="a",
                connection_id="bank-a",
                card_id="card-a",
                provider_id="cad",
            )
        )
        await session.flush()
        session.add(
            EvidenceVersion(
                id="version-cad",
                owner_id="a",
                source_id="cad",
                valid_from=1,
                connection_id="bank-a",
                card_id="card-a",
                institution_id="institution",
                posted_date=date(2026, 3, 6),
                amount_cents=1200,
                currency="CAD",
                currency_source="explicit",
                merchant="Water Utility",
                descriptor="WATER UTILITY",
                category="utilities",
                observed_at=OBSERVED,
            )
        )
        session.add(
            Membership(owner_id="a", stream_id="stream", source_id="cad", valid_from=1)
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(ValueError, match="conflicting"):
            await apply_decision(
                session,
                "a",
                _command(
                    "confirm_currency",
                    evidence_version_ids=(versions[0],),
                    currency="USD",
                ),
            )
        await session.commit()
    async with database.session() as session:
        assert await _count(session, "a") == 0
        assert (
            await session.scalar(select(func.count()).select_from(CurrencyApproval))
            == 0
        )


async def test_late_currency_approval_failure_rolls_back_if_caller_commits(
    database,
) -> None:
    from app.subscriptions.reconcile import apply_decision

    versions = await _seed_legacy(database)
    async with database.session() as session:
        await session.execute(
            text("""CREATE TRIGGER test_reject_second_currency_approval
                BEFORE INSERT ON si_currency_approvals
                WHEN NEW.evidence_id = 'version-legacy-1'
                BEGIN SELECT RAISE(ABORT, 'late approval rejection'); END""")
        )
        await session.commit()
    async with database.session() as session:
        with pytest.raises(IntegrityError, match="late approval rejection"):
            await apply_decision(
                session,
                "a",
                _command(
                    "confirm_currency",
                    evidence_version_ids=versions[:2],
                    currency="USD",
                ),
            )
        await session.commit()
    async with database.session() as session:
        assert await _count(session, "a") == 0
        assert (
            await session.scalar(select(func.count()).select_from(CurrencyApproval))
            == 0
        )
        assert await session.scalar(select(func.count()).select_from(Assignment)) == 0
        state = await session.get(State, ("a", "state"))
        assert state is not None
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (
            1,
            1,
            0,
        )
        assert (await session.get(Stream, ("a", "stream"))).version == 0
        assert await session.scalar(select(func.count()).select_from(Membership)) == 3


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
