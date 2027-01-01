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

from app.reporting.domain import Evidence, Frequency, Money
from app.reporting.money import is_supported_currency

from .decisions import DecisionCommand, DecisionSettings, next_settings
from .detection import ALGORITHM_VERSION, DetectionConfig, Prediction, detect
from .grouping import group
from .models import Decision, Membership, State, Stream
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


async def apply_decision(
    session: AsyncSession, owner_id: str, command: DecisionCommand
) -> tuple[StreamVersion, ...]:
    """Append one full setting and invalidate its forward projection; caller commits."""
    if command.action not in {"confirm", "dismiss", "restore", "cancel", "edit"}:
        raise ValueError("decision action requires its own guarded writer")
    if (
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
