"""Append owner decisions under an exact, evidence-bound stream fence.

Stream money is a resolved projection and can include a manual override. A
confirmation therefore redetects posted evidence at the committed generation
instead of treating a displayed estimate as proof of currency or phase.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BankConnection, CardAccount
from app.reporting.domain import Evidence, Frequency, Money
from app.reporting.money import is_supported_currency

from .decisions import UNSET, DecisionCommand, DecisionSettings, next_settings
from .detection import ALGORITHM_VERSION, DetectionConfig, Prediction, detect
from .grouping import group
from .models import (
    Assignment,
    CurrencyApproval,
    Decision,
    Membership,
    Source,
    State,
    Stream,
)
from .store import load_evidence


class Conflict(ValueError):
    """The caller's generation or version is no longer current."""


class NotFound(LookupError):
    """No owner-scoped state or stream exists for this command."""


@dataclass(frozen=True, slots=True)
class StreamVersion:
    id: str
    version: int
    status: str
    prediction_key: str | None
    decision_version: int


def settings_from_row(row: Decision | None, stream_id: str) -> DecisionSettings:
    """Keep historical confirmation but distrust incomplete legacy provenance."""
    if row is None:
        return DecisionSettings(stream_id)
    expected = (
        Money(row.expected_currency, row.expected_cents)
        if row.expected_currency is not None and row.expected_cents is not None
        else None
    )
    provenance = (
        row.confirmed_frequency is not None
        and is_supported_currency(row.confirmed_currency)
        and type(row.confirmed_anchor) is date
    )
    return DecisionSettings(
        stream_id=stream_id,
        version=row.version,
        effective_date=row.effective_date,
        name=row.name,
        frequency=Frequency(row.frequency) if row.frequency else None,
        expected=expected,
        confirmed=row.confirmed,
        dismissed=row.dismissed,
        canceled_on=row.canceled_on,
        cadence_confirmation_pending=row.cadence_confirmation_pending,
        confirmed_frequency=(
            Frequency(row.confirmed_frequency) if provenance else None
        ),
        confirmed_currency=row.confirmed_currency if provenance else None,
        confirmed_anchor=row.confirmed_anchor if provenance else None,
    )


async def latest_settings(
    session: AsyncSession, owner_id: str, stream_id: str
) -> DecisionSettings:
    row = await session.scalar(
        select(Decision)
        .where(Decision.owner_id == owner_id, Decision.stream_id == stream_id)
        .order_by(Decision.version.desc())
        .limit(1)
    )
    return settings_from_row(row, stream_id)


async def _locked_state(session: AsyncSession, owner_id: str) -> State:
    # Even a no-op UPDATE takes SQLite's writer lock before the read fences.
    identifier = await session.scalar(
        update(State)
        .where(State.owner_id == owner_id)
        .values(processed_generation=State.processed_generation)
        .returning(State.id)
    )
    if identifier is None:
        raise NotFound("owner subscription state unavailable")
    # A caller may keep an AsyncSession after commit (expire_on_commit=False).
    # The writer lock does not refresh an object already in its identity map.
    state = await session.get(State, (owner_id, identifier), populate_existing=True)
    assert state is not None
    return state


async def _verified_prediction(
    session: AsyncSession,
    owner_id: str,
    state: State,
    stream: Stream,
    effective_date: date,
) -> Prediction | None:
    """Prove this stream's current detector candidate from versioned sources."""
    if (
        state.processed_generation != state.generation
        or state.processed_date != effective_date
        or state.algorithm_version != ALGORITHM_VERSION
        or state.config_version != DetectionConfig().version
        or stream.prediction_key is None
    ):
        return None
    posted = await load_evidence(
        session,
        owner_id,
        state.generation,
        decision_version=state.decision_version,
    )
    evidence = tuple(
        Evidence(
            id=row.id,
            card_id=row.card_id,
            institution_id=row.institution_id,
            posted_date=row.posted_date,
            amount_cents=row.amount_cents,
            currency=row.currency,
            currency_source=row.currency_source,
            merchant_id=row.merchant_id,
            merchant=row.merchant,
            descriptor=row.descriptor,
            category=row.category,
            predecessor_id=row.predecessor_id,
            observed_at=row.observed_at,
        )
        for row in posted
    )
    predictions = detect(
        group(evidence, effective_date), effective_date, DetectionConfig()
    )
    matching = tuple(item for item in predictions if item.key == stream.prediction_key)
    if len(matching) != 1:
        return None
    candidate = matching[0]
    members = (
        await session.scalars(
            select(Membership.source_id).where(
                Membership.owner_id == owner_id,
                Membership.stream_id == stream.id,
                Membership.valid_from <= state.generation,
                or_(
                    Membership.valid_to.is_(None),
                    state.generation < Membership.valid_to,
                ),
            )
        )
    ).all()
    if len(members) != len(candidate.evidence_ids) or set(members) != set(
        candidate.evidence_ids
    ):
        return None
    return candidate


def _record(owner_id: str, action: str, settings: DecisionSettings) -> Decision:
    return Decision(
        owner_id=owner_id,
        stream_id=settings.stream_id,
        version=settings.version,
        action=action,
        effective_date=settings.effective_date,
        name=settings.name,
        frequency=settings.frequency.value if settings.frequency else None,
        expected_cents=settings.expected.cents if settings.expected else None,
        expected_currency=settings.expected.currency if settings.expected else None,
        confirmed=settings.confirmed,
        dismissed=settings.dismissed,
        canceled_on=settings.canceled_on,
        cadence_confirmation_pending=settings.cadence_confirmation_pending,
        confirmed_frequency=(
            settings.confirmed_frequency.value if settings.confirmed_frequency else None
        ),
        confirmed_currency=settings.confirmed_currency,
        confirmed_anchor=settings.confirmed_anchor,
    )


def _currency_review_ids(command: DecisionCommand) -> tuple[str, ...]:
    """Validate the review shape before taking the owner writer lock."""
    identifiers = command.evidence_version_ids
    if (
        command.currency != "USD"
        or type(identifiers) is not tuple
        or not identifiers
        or len(identifiers) > 256
        or any(
            type(identifier) is not str or not identifier for identifier in identifiers
        )
        or len(set(identifiers)) != len(identifiers)
        or command.name is not UNSET
        or command.frequency is not UNSET
        or command.expected is not UNSET
        or command.related_id is not None
        or command.related_version is not None
        or command.canonical_ids
        or command.parts
    ):
        raise ValueError("invalid legacy currency review")
    return identifiers


async def _review_currency(
    session: AsyncSession,
    owner_id: str,
    command: DecisionCommand,
    state: State,
    stream: Stream,
    identifiers: tuple[str, ...],
) -> tuple[StreamVersion, ...]:
    """Approve only current legacy versions already owned by this stream."""
    current = await latest_settings(session, owner_id, stream.id)
    if (current.expected is not None and current.expected.currency != "USD") or (
        current.confirmed_currency is not None and current.confirmed_currency != "USD"
    ):
        raise ValueError("legacy currency review conflicts with owner choice")
    visible = await load_evidence(
        session,
        owner_id,
        state.generation,
        decision_version=state.decision_version,
    )
    by_version = {row.version_id: row for row in visible}
    if len(by_version) != len(visible) or any(
        identifier not in by_version for identifier in identifiers
    ):
        raise ValueError("legacy evidence version unavailable")
    selected = tuple(by_version[identifier] for identifier in identifiers)
    if any(
        row.currency_source != "legacy_unknown"
        or row.currency not in (None, "USD")
        or row.posted_date > command.effective_date
        or row.valid_to is not None
        for row in selected
    ):
        raise ValueError("legacy evidence version is not reviewable")
    selected_sources = {row.source_id for row in selected}
    if len(selected_sources) != len(selected):
        raise ValueError("one source has multiple selected versions")
    members = (
        await session.scalars(
            select(Membership)
            .where(
                Membership.owner_id == owner_id,
                Membership.source_id.in_(selected_sources),
                Membership.valid_from <= state.generation,
                or_(
                    Membership.valid_to.is_(None),
                    state.generation < Membership.valid_to,
                ),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if (
        len(members) != len(selected_sources)
        or {member.source_id for member in members} != selected_sources
        or any(
            member.stream_id != stream.id or member.valid_to is not None
            for member in members
        )
    ):
        raise ValueError("legacy evidence is not a current stream member")
    stream_members = (
        await session.scalars(
            select(Membership)
            .where(
                Membership.owner_id == owner_id,
                Membership.stream_id == stream.id,
                Membership.valid_from <= state.generation,
                Membership.valid_to.is_(None),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    visible_by_source = {row.source_id: row for row in visible}
    if any(
        member.source_id not in visible_by_source
        or (
            visible_by_source[member.source_id].currency_source
            in {"explicit", "owner_confirmed"}
            and visible_by_source[member.source_id].currency != "USD"
        )
        or (
            visible_by_source[member.source_id].currency_source == "legacy_unknown"
            and visible_by_source[member.source_id].currency not in (None, "USD")
        )
        for member in stream_members
    ):
        raise ValueError("legacy stream has unavailable or conflicting evidence")
    sources = (
        await session.scalars(
            select(Source)
            .where(Source.owner_id == owner_id, Source.id.in_(selected_sources))
            .execution_options(populate_existing=True)
        )
    ).all()
    by_source = {source.id: source for source in sources}
    if len(by_source) != len(selected_sources) or any(
        by_source[row.source_id].connection_id != row.connection_id
        or by_source[row.source_id].card_id != row.card_id
        for row in selected
    ):
        raise ValueError("legacy source provenance changed")
    # load_evidence already enforces active bank and matching card, but read
    # the current bank facts after the lock to reject cached/disconnected rows.
    connection_ids = {row.connection_id for row in selected}
    banks = (
        await session.scalars(
            select(BankConnection)
            .where(
                BankConnection.owner_id == owner_id,
                BankConnection.id.in_(connection_ids),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    cards = (
        await session.scalars(
            select(CardAccount)
            .where(CardAccount.id.in_({row.card_id for row in selected}))
            .execution_options(populate_existing=True)
        )
    ).all()
    bank_by_id = {bank.id: bank for bank in banks}
    card_by_id = {card.id: card for card in cards}
    if any(
        row.connection_id not in bank_by_id
        or bank_by_id[row.connection_id].lifecycle_status != "active"
        or row.card_id not in card_by_id
        or card_by_id[row.card_id].connection_id != row.connection_id
        for row in selected
    ):
        raise ValueError("legacy bank provenance unavailable")
    assignments = (
        await session.scalars(
            select(Assignment)
            .where(
                Assignment.owner_id == owner_id,
                Assignment.source_id.in_(selected_sources),
                Assignment.decision_version <= state.decision_version,
            )
            .order_by(Assignment.decision_version, Assignment.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    latest = {assignment.source_id: assignment for assignment in assignments}
    if any(
        source_id in latest
        and (
            latest[source_id].action == "exclude"
            or (
                latest[source_id].action == "pin"
                and latest[source_id].stream_id != stream.id
            )
        )
        for source_id in selected_sources
    ):
        raise ValueError("legacy evidence assignment conflicts with review")
    settings = next_settings(current, command, None)
    async with session.begin_nested():
        session.add(_record(owner_id, command.action, settings))
        await session.flush()
        session.add_all(
            CurrencyApproval(
                owner_id=owner_id,
                evidence_id=identifier,
                decision_version=settings.version,
                currency="USD",
            )
            for identifier in identifiers
        )
        state.decision_version = settings.version
        stream.version += 1
        stream.next_date = None
        stream.expected_cents = None
        stream.expected_currency = None
        await session.flush()
    return (
        StreamVersion(
            stream.id,
            stream.version,
            stream.status,
            stream.prediction_key,
            state.decision_version,
        ),
    )


async def apply_decision(
    session: AsyncSession, owner_id: str, command: DecisionCommand
) -> tuple[StreamVersion, ...]:
    """Append one full setting and invalidate its forward projection; caller commits."""
    if command.action not in {
        "confirm",
        "dismiss",
        "restore",
        "cancel",
        "edit",
        "confirm_currency",
    }:
        raise ValueError("decision action requires its own guarded writer")
    review_ids = (
        _currency_review_ids(command) if command.action == "confirm_currency" else None
    )
    if review_ids is None and (
        command.related_id is not None
        or command.related_version is not None
        or command.canonical_ids
        or command.parts
        or command.evidence_version_ids
        or command.currency is not None
    ):
        raise ValueError("unexpected decision fields")
    state = await _locked_state(session, owner_id)
    if (
        state.generation != command.generation
        or state.decision_version != command.decision_version
        or state.processed_generation != state.generation
    ):
        raise Conflict("owner subscription version changed")
    if state.processed_date is None or command.effective_date > state.processed_date:
        raise Conflict("owner subscription view is not current for decision date")
    # Read the committed row after the owner lock, even if this session cached
    # an older Stream before a worker reconciled it.
    stream = await session.get(
        Stream, (owner_id, command.stream_id), populate_existing=True
    )
    if stream is None:
        raise NotFound("stream unavailable")
    if stream.version != command.version or stream.status == "merged":
        raise Conflict("stream version changed")
    if review_ids is not None:
        return await _review_currency(
            session, owner_id, command, state, stream, review_ids
        )
    current = await latest_settings(session, owner_id, stream.id)
    prediction = await _verified_prediction(
        session, owner_id, state, stream, command.effective_date
    )
    if command.action == "confirm" and prediction is None:
        raise ValueError("confirmation needs verified current posted evidence")
    settings = next_settings(current, command, prediction)
    session.add(_record(owner_id, command.action, settings))
    state.decision_version = settings.version
    stream.version += 1
    # These are resolved values, possibly from the previous owner choice.
    # Reconciliation must rebuild them before any forward consumer may use them.
    stream.next_date = None
    stream.expected_cents = None
    stream.expected_currency = None
    if command.action == "cancel":
        stream.status = "canceled"
    elif command.action == "restore" and stream.status == "canceled":
        stream.status = "unsupported"
    await session.flush()
    return (
        StreamVersion(
            stream.id,
            stream.version,
            stream.status,
            stream.prediction_key,
            state.decision_version,
        ),
    )
