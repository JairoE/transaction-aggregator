"""Append owner decisions under an exact, evidence-bound stream fence.

Stream money is a resolved projection and can include a manual override. A
confirmation therefore redetects posted evidence at the committed generation
instead of treating a displayed estimate as proof of currency or phase.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BankConnection, CardAccount, new_id
from app.reporting.domain import Confidence, Evidence, Frequency, Money, StreamKind
from app.reporting.money import is_supported_currency

from .cadence import best_fit, slot_at
from .confidence import assess
from .decisions import (
    UNSET,
    DecisionCommand,
    DecisionSettings,
    ResolveMergeExclusionCommand,
    ResolveReleasedCorrectionCommand,
    SplitPart,
    SplitSourceResolutionCommand,
    next_settings,
)
from .detection import ALGORITHM_VERSION, DetectionConfig, Prediction, detect
from .eligibility import eligible, to_evidence
from .grouping import Candidate, compatible_price, group
from .lineage import validate_lineage
from .merchant import identify
from .models import (
    Assignment,
    CurrencyApproval,
    Decision,
    EvidenceVersion,
    Lineage,
    Membership,
    Source,
    State,
    Stream,
)
from .store import EvidenceRow, load_evidence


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


_MERGE_UNRESOLVED = (
    "confirmed",
    "dismissed",
    "canceled_on",
    "cadence_confirmation_pending",
    "confirmed_frequency",
    "confirmed_currency",
    "confirmed_anchor",
)
_MERGE_RELEASE_AMBIGUOUS = frozenset(
    {
        "ambiguous_merchant",
        "ambiguous_card_change",
        "concurrent_phases",
        "concurrent_amounts",
        "disputed_evidence",
        "possible_duplicate",
        "uncertain_currency",
    }
)
_MERGE_DRIFT = {
    Frequency.WEEKLY: 2,
    Frequency.BIWEEKLY: 2,
    Frequency.MONTHLY: 4,
    Frequency.QUARTERLY: 4,
    Frequency.SEMIANNUAL: 4,
    Frequency.ANNUAL: 7,
}
_MERGE_MONTHS = {
    Frequency.MONTHLY: 1,
    Frequency.QUARTERLY: 3,
    Frequency.SEMIANNUAL: 6,
    Frequency.ANNUAL: 12,
}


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


def _merge_shape(command: DecisionCommand) -> set[str]:
    """Only source IDs selecting duplicate charges may accompany a merge."""
    ids = command.canonical_ids
    if (
        type(command.related_id) is not str
        or not command.related_id
        or command.related_id == command.stream_id
        or type(command.related_version) is not int
        or command.related_version < 0
        or type(ids) is not tuple
        or len(ids) > 256
        or any(type(identifier) is not str or not identifier for identifier in ids)
        or len(set(ids)) != len(ids)
        or command.parts
        or command.evidence_version_ids
        or command.currency is not None
    ):
        raise ValueError("invalid stream merge")
    return set(ids)


def _split_shape(command: DecisionCommand) -> tuple[SplitPart, ...]:
    """Require a bounded, explicit partition of current evidence versions."""
    parts = command.parts
    if (
        type(parts) is not tuple
        or not 2 <= len(parts) <= 16
        or sum(type(part) is SplitPart and part.retain_id is True for part in parts)
        != 1
        or command.related_id is not None
        or command.related_version is not None
        or command.canonical_ids
        or command.evidence_version_ids
        or command.currency is not None
        or command.name is not UNSET
        or command.frequency is not UNSET
        or command.expected is not UNSET
    ):
        raise ValueError("invalid stream split")
    identifiers: list[str] = []
    for part in parts:
        if (
            type(part) is not SplitPart
            or type(part.retain_id) is not bool
            or type(part.evidence_ids) is not tuple
            or not 1 <= len(part.evidence_ids) <= 256
            or any(
                type(identifier) is not str or not identifier
                for identifier in part.evidence_ids
            )
            or type(part.confirmed) is not bool
            or type(part.dismissed) is not bool
            or (part.confirmed and part.dismissed)
            or (
                part.name is not UNSET
                and part.name is not None
                and type(part.name) is not str
            )
            or (
                part.frequency is not UNSET
                and part.frequency is not None
                and type(part.frequency) is not Frequency
            )
            or (
                part.expected is not UNSET
                and part.expected is not None
                and not isinstance(part.expected, Money)
            )
        ):
            raise ValueError("invalid split part")
        identifiers.extend(part.evidence_ids)
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("split evidence version repeated")
    return parts


def _split_prediction(
    key: str,
    rows: tuple[EvidenceRow, ...],
    effective_date: date,
    algorithm_version: str,
    config_version: str,
    *,
    require_supported: bool = False,
) -> Prediction:
    """Fit one child from current posted facts, never the stream projection."""
    evidence = tuple(
        sorted(
            (to_evidence(row) for row in rows),
            key=lambda row: (row.posted_date, row.id),
        )
    )
    candidate = Candidate(key, evidence, ())
    fit = best_fit(evidence, effective_date)
    judgment = assess(candidate, fit, (), effective_date)
    supported = bool(
        fit is not None
        and not fit.unmatched
        and len(fit.matched) == len(evidence)
        and fit.longest_gap <= 1
        and judgment.kind
        in (StreamKind.SUBSCRIPTION, StreamKind.BILL, StreamKind.INSTALLMENT)
        and judgment.expected is not None
        and judgment.next_date is not None
        and is_supported_currency(judgment.expected.currency)
    )
    if require_supported and not supported:
        raise Conflict("split child lacks supported recurrence")
    return Prediction(
        key,
        tuple(row.id for row in evidence),
        judgment.kind,
        fit.frequency if fit else None,
        fit.anchor if fit else None,
        judgment.confidence if supported else Confidence.POSSIBLE,
        judgment.expected if supported else None,
        judgment.next_date if supported else None,
        judgment.reasons,
        (),
        algorithm_version,
        config_version,
    )


def _split_settings(
    part: SplitPart,
    prediction: Prediction,
    stream_id: str,
    version: int,
    effective_date: date,
) -> DecisionSettings:
    if part.confirmed and (
        prediction.frequency is None
        or prediction.anchor is None
        or prediction.expected is None
        or prediction.next_date is None
    ):
        raise Conflict("split child cannot confirm unsupported recurrence")
    name = None if part.name is UNSET else part.name
    if name is not None:
        name = name.strip()
        if not name or len(name) > 120:
            raise ValueError("invalid split display name")
    frequency = None if part.frequency is UNSET else part.frequency
    if frequency is not None and frequency != prediction.frequency:
        raise Conflict("split frequency differs from posted recurrence")
    expected = None if part.expected is UNSET else part.expected
    if expected is not None and (
        expected.cents <= 0
        or prediction.expected is None
        or expected.currency != prediction.expected.currency
    ):
        raise Conflict("split amount conflicts with posted currency")
    return DecisionSettings(
        stream_id,
        version=version,
        effective_date=effective_date,
        name=name,
        frequency=frequency,
        expected=expected,
        confirmed=part.confirmed,
        dismissed=part.dismissed,
        confirmed_frequency=prediction.frequency if part.confirmed else None,
        confirmed_currency=prediction.expected.currency if part.confirmed else None,
        confirmed_anchor=prediction.anchor if part.confirmed else None,
    )


def _merge_choices(
    command: DecisionCommand,
    survivor: DecisionSettings,
    retired: DecisionSettings,
) -> DecisionSettings:
    """Take explicit safe choices only for fields the command can express."""
    if (
        any(
            getattr(survivor, field) != getattr(retired, field)
            for field in _MERGE_UNRESOLVED
        )
        or survivor.dismissed
        or survivor.canceled_on is not None
    ):
        raise Conflict("conflicting owner decisions need an explicit choice")
    chosen = {}
    for field in ("name", "frequency", "expected"):
        supplied = getattr(command, field)
        first, second = getattr(survivor, field), getattr(retired, field)
        if first == second:
            if supplied is not UNSET:
                raise ValueError("merge choice requires an actual owner conflict")
            chosen[field] = first
        elif supplied is UNSET:
            raise Conflict("conflicting owner decisions need an explicit choice")
        else:
            chosen[field] = supplied
    name = chosen["name"]
    if name is not None:
        name = name.strip()
        if not name or len(name) > 120:
            raise ValueError("invalid merged display name")
    frequency = Frequency(chosen["frequency"]) if chosen["frequency"] else None
    expected = chosen["expected"]
    if expected is not None and (
        expected.cents <= 0 or not is_supported_currency(expected.currency)
    ):
        raise ValueError("invalid merged expected amount")
    return replace(survivor, name=name, frequency=frequency, expected=expected)


def _slot_index(anchor: date, frequency: Frequency, posted: date) -> int | None:
    """Map a purchase to one exact cadence slot, never a broad date window."""
    if frequency in _MERGE_MONTHS:
        elapsed = (posted.year - anchor.year) * 12 + posted.month - anchor.month
        approximate = elapsed // _MERGE_MONTHS[frequency]
    else:
        period = 7 if frequency is Frequency.WEEKLY else 14
        approximate = (posted - anchor).days // period
    indices = []
    for index in range(max(0, approximate - 2), max(0, approximate) + 3):
        try:
            slot = slot_at(anchor, frequency, index)
        except (OverflowError, ValueError):
            continue
        if abs((posted - slot).days) <= _MERGE_DRIFT[frequency]:
            indices.append(index)
    return indices[0] if len(indices) == 1 else None


def _canonical_merge_rows(
    rows: tuple[EvidenceRow, ...],
    prediction: Prediction,
    canonical_ids: set[str],
    effective_date: date,
) -> tuple[tuple[Evidence, ...], set[str]]:
    """Require one explicit canonical source in each overlapping slot."""
    assert prediction.anchor is not None and prediction.frequency is not None
    sources = {row.source_id for row in rows}
    if len(sources) != len(rows) or not canonical_ids <= sources:
        raise ValueError("canonical IDs must be current source IDs")
    by_slot: dict[int, set[str]] = {}
    for row in rows:
        index = _slot_index(prediction.anchor, prediction.frequency, row.posted_date)
        if index is None:
            raise Conflict("merge would combine incompatible cadence slots")
        by_slot.setdefault(index, set()).add(row.source_id)
    suppressed = set()
    for members in by_slot.values():
        chosen = members & canonical_ids
        if len(members) == 1:
            if chosen:
                raise ValueError("canonical choice is not a duplicate")
        elif len(chosen) != 1:
            raise Conflict("choose exactly one canonical charge per duplicate slot")
        else:
            suppressed.update(members - chosen)
    if canonical_ids != {
        next(iter(members & canonical_ids))
        for members in by_slot.values()
        if len(members) > 1
    }:
        raise ValueError("canonical choices do not match duplicate slots")
    evidence = tuple(
        sorted(
            (to_evidence(row) for row in rows if row.source_id not in suppressed),
            key=lambda row: (row.posted_date, row.id),
        )
    )
    if len(evidence) < 2:
        raise Conflict("merge needs recurring canonical purchases")
    fit = best_fit(evidence, effective_date)
    if (
        fit is None
        or fit.frequency is not prediction.frequency
        or fit.unmatched
        or len(fit.matched) != len(evidence)
        or fit.longest_gap > 1
    ):
        raise Conflict("canonical purchases do not prove one recurrence")
    judgment = assess(Candidate(prediction.key, evidence, ()), fit, (), effective_date)
    if (
        judgment.kind is not prediction.kind
        or judgment.expected is None
        or judgment.next_date is None
        or not is_supported_currency(judgment.expected.currency)
    ):
        raise Conflict("canonical purchases do not prove supported spend")
    return evidence, suppressed


async def _merge(
    session: AsyncSession,
    owner_id: str,
    command: DecisionCommand,
    state: State,
    survivor: Stream,
    canonical_ids: set[str],
) -> tuple[StreamVersion, ...]:
    """Merge only two current raw detector tracks under one owner savepoint."""
    if state.processed_date != command.effective_date:
        raise Conflict("merge needs the current processed date")
    retired = await session.get(
        Stream, (owner_id, command.related_id), populate_existing=True
    )
    if retired is None:
        raise NotFound("related stream unavailable")
    if retired.status == "merged" or retired.version != command.related_version:
        raise Conflict("related stream version changed")
    first = await _verified_prediction(
        session, owner_id, state, survivor, command.effective_date
    )
    second = await _verified_prediction(
        session, owner_id, state, retired, command.effective_date
    )
    if first is None or second is None or first.key == second.key:
        raise Conflict("merge needs two current detector tracks")
    if (
        first.kind != second.kind
        or first.kind
        not in (StreamKind.SUBSCRIPTION, StreamKind.BILL, StreamKind.INSTALLMENT)
        or first.frequency is None
        or first.frequency != second.frequency
        or first.anchor is None
        or second.anchor is None
        or (set(first.duplicate_keys) - {second.key})
        or (set(second.duplicate_keys) - {first.key})
    ):
        raise Conflict("merge detector tracks are incompatible")
    survivor_choice = await latest_settings(session, owner_id, survivor.id)
    retired_choice = await latest_settings(session, owner_id, retired.id)
    chosen = _merge_choices(command, survivor_choice, retired_choice)
    members = (
        await session.scalars(
            select(Membership)
            .where(
                Membership.owner_id == owner_id,
                Membership.stream_id.in_((survivor.id, retired.id)),
                Membership.valid_to.is_(None),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    expected = {
        survivor.id: set(first.evidence_ids),
        retired.id: set(second.evidence_ids),
    }
    if (
        not all(expected.values())
        or expected[survivor.id] & expected[retired.id]
        or len(members) != sum(map(len, expected.values()))
        or any(
            row.valid_from > state.generation
            or row.source_id not in expected[row.stream_id]
            for row in members
        )
        or {row.source_id for row in members} != set.union(*expected.values())
    ):
        raise Conflict("current stream memberships changed")
    source_ids = {row.source_id for row in members}
    visible = await load_evidence(
        session, owner_id, state.generation, decision_version=state.decision_version
    )
    selected = tuple(row for row in visible if row.source_id in source_ids)
    if len(selected) != len(source_ids) or any(
        row.valid_to is not None
        or row.posted_date > command.effective_date
        or row.amount_cents <= 0
        or not is_supported_currency(row.currency)
        or row.currency_source not in ("explicit", "owner_confirmed")
        for row in selected
    ):
        raise Conflict("current posted currency evidence changed")
    currency = {row.currency for row in selected}
    merchants = {
        merchant.key
        for row in selected
        if (merchant := identify(to_evidence(row))) is not None
    }
    if (
        len(currency) != 1
        or len(merchants) != 1
        or any(identify(to_evidence(row)) is None for row in selected)
        or not all(
            compatible_price(selected[0].amount_cents, row.amount_cents)
            for row in selected
        )
    ):
        raise Conflict("raw merchant, currency or price differs")
    sources = (
        await session.scalars(
            select(Source)
            .where(Source.owner_id == owner_id, Source.id.in_(source_ids))
            .execution_options(populate_existing=True)
        )
    ).all()
    provenance = {row.id: row for row in sources}
    if len(provenance) != len(source_ids) or any(
        provenance[row.source_id].connection_id != row.connection_id
        or provenance[row.source_id].card_id != row.card_id
        for row in selected
    ):
        raise Conflict("source card or bank identity changed")
    assignments = (
        await session.scalars(
            select(Assignment)
            .where(
                Assignment.owner_id == owner_id, Assignment.source_id.in_(source_ids)
            )
            .order_by(Assignment.decision_version, Assignment.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    latest = {row.source_id: row for row in assignments}
    if any(
        source_id in latest
        and (
            latest[source_id].action == "exclude"
            or (
                latest[source_id].action == "pin"
                and latest[source_id].stream_id not in (survivor.id, retired.id)
            )
        )
        for source_id in source_ids
    ):
        raise Conflict("current source assignment conflicts with merge")
    if any(
        credit.amount_cents < 0
        and credit.currency in currency
        and (
            credit.predecessor_id in source_ids
            or any(
                credit.card_id == purchase.card_id
                and 0 <= (credit.posted_date - purchase.posted_date).days <= 120
                for purchase in selected
            )
        )
        for credit in visible
    ):
        raise Conflict("credit near merged purchases needs separate review")
    canonical, suppressed = _canonical_merge_rows(
        selected, first, canonical_ids, command.effective_date
    )
    if (
        (chosen.frequency is not None and chosen.frequency is not first.frequency)
        or (
            chosen.expected is not None
            and chosen.expected.currency != next(iter(currency))
        )
        or (
            chosen.confirmed
            and (
                chosen.confirmed_frequency is not first.frequency
                or chosen.confirmed_currency != next(iter(currency))
                or chosen.confirmed_anchor is None
                or any(
                    _slot_index(
                        chosen.confirmed_anchor,
                        first.frequency,
                        row.posted_date,
                    )
                    is None
                    for row in canonical
                )
            )
        )
    ):
        raise Conflict("owner forecast choice conflicts with raw cadence or currency")
    edges = (
        await session.execute(
            select(Lineage.parent_id, Lineage.child_id).where(
                Lineage.owner_id == owner_id
            )
        )
    ).all()
    validate_lineage(edges, (retired.id, survivor.id))
    settings = next_settings(chosen, command, None)
    new_generation = state.generation + 1
    async with session.begin_nested():
        session.add(_record(owner_id, "merge", settings))
        await session.flush()
        session.add(
            Lineage(
                owner_id=owner_id,
                parent_id=retired.id,
                child_id=survivor.id,
                decision_version=settings.version,
            )
        )
        await session.flush()
        for row in members:
            if row.stream_id == retired.id:
                row.valid_to = new_generation
        await session.flush()
        for row in members:
            if row.stream_id == retired.id:
                session.add(
                    Membership(
                        owner_id=owner_id,
                        stream_id=survivor.id,
                        source_id=row.source_id,
                        valid_from=new_generation,
                    )
                )
            session.add(
                Assignment(
                    owner_id=owner_id,
                    source_id=row.source_id,
                    stream_id=survivor.id,
                    decision_version=settings.version,
                    action="exclude" if row.source_id in suppressed else "pin",
                )
            )
        state.generation = new_generation
        state.decision_version = settings.version
        survivor.version += 1
        survivor.status = "unsupported"
        survivor.next_date = None
        survivor.expected_cents = None
        survivor.expected_currency = None
        retired.version += 1
        retired.status = "merged"
        retired.survivor_id = survivor.id
        for field in (
            "prediction_key",
            "kind",
            "confidence",
            "frequency",
            "anchor",
            "next_date",
            "expected_cents",
            "expected_currency",
            "reasons",
            "duplicate_keys",
        ):
            setattr(retired, field, None)
        await session.flush()
    return (
        StreamVersion(
            survivor.id,
            survivor.version,
            survivor.status,
            survivor.prediction_key,
            state.decision_version,
        ),
        StreamVersion(
            retired.id,
            retired.version,
            retired.status,
            retired.prediction_key,
            state.decision_version,
        ),
    )


async def _split(
    session: AsyncSession,
    owner_id: str,
    command: DecisionCommand,
    state: State,
    original: Stream,
    parts: tuple[SplitPart, ...],
) -> tuple[StreamVersion, ...]:
    """Partition one current raw track and bind each child to exact versions."""
    if state.processed_date != command.effective_date:
        raise Conflict("split needs the current processed date")
    detected = await _verified_prediction(
        session, owner_id, state, original, command.effective_date
    )
    if detected is None or detected.duplicate_keys:
        raise Conflict("split needs one current undisputed detector track")
    members = (
        await session.scalars(
            select(Membership)
            .where(
                Membership.owner_id == owner_id,
                Membership.stream_id == original.id,
                Membership.valid_to.is_(None),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    source_ids = set(detected.evidence_ids)
    if (
        len(members) != len(source_ids)
        or {row.source_id for row in members} != source_ids
        or any(row.valid_from > state.generation for row in members)
    ):
        raise Conflict("split memberships changed")
    visible = await load_evidence(
        session, owner_id, state.generation, decision_version=state.decision_version
    )
    by_version = {row.version_id: row for row in visible}
    selected_ids = {identifier for part in parts for identifier in part.evidence_ids}
    selected = tuple(
        by_version[identifier]
        for identifier in selected_ids
        if identifier in by_version
    )
    if (
        len(selected) != len(source_ids)
        or len(selected_ids) != len(source_ids)
        or {row.source_id for row in selected} != source_ids
        or any(
            row.valid_to is not None
            or row.posted_date > command.effective_date
            or row.amount_cents <= 0
            or row.currency_source not in ("explicit", "owner_confirmed")
            or not is_supported_currency(row.currency)
            for row in selected
        )
    ):
        raise Conflict("split requires every current supported purchase version")
    sources = (
        await session.scalars(
            select(Source)
            .where(Source.owner_id == owner_id, Source.id.in_(source_ids))
            .execution_options(populate_existing=True)
        )
    ).all()
    source_by_id = {row.id: row for row in sources}
    if len(source_by_id) != len(source_ids) or any(
        source_by_id[row.source_id].connection_id != row.connection_id
        or source_by_id[row.source_id].card_id != row.card_id
        for row in selected
    ):
        raise Conflict("split source provenance changed")
    banks = (
        await session.scalars(
            select(BankConnection)
            .where(
                BankConnection.owner_id == owner_id,
                BankConnection.id.in_({row.connection_id for row in selected}),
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
    bank_by_id = {row.id: row for row in banks}
    card_by_id = {row.id: row for row in cards}
    if any(
        row.connection_id not in bank_by_id
        or bank_by_id[row.connection_id].lifecycle_status != "active"
        or row.card_id not in card_by_id
        or card_by_id[row.card_id].connection_id != row.connection_id
        for row in selected
    ):
        raise Conflict("split bank provenance unavailable")
    assignments = (
        await session.scalars(
            select(Assignment)
            .where(
                Assignment.owner_id == owner_id,
                Assignment.source_id.in_(source_ids),
            )
            .order_by(Assignment.decision_version, Assignment.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    latest = {row.source_id: row for row in assignments}
    if any(
        source_id in latest
        and (
            latest[source_id].action == "exclude"
            or (
                latest[source_id].action == "pin"
                and latest[source_id].stream_id != original.id
            )
        )
        for source_id in source_ids
    ):
        raise Conflict("split source assignment changed")
    # A nearby credit without a direct predecessor must not be attributed to
    # one of two new plans by coincidence. The report allocator still owns
    # the exact purchase/credit match within a single child.
    part_for_source = {
        by_version[identifier].source_id: index
        for index, part in enumerate(parts)
        for identifier in part.evidence_ids
    }
    for credit in visible:
        if credit.amount_cents >= 0 or credit.posted_date > command.effective_date:
            continue
        if credit.predecessor_id in part_for_source:
            continue
        credit_merchant = identify(to_evidence(credit))
        if credit_merchant is None:
            continue
        candidates = {
            part_for_source[purchase.source_id]
            for purchase in selected
            if credit.card_id == purchase.card_id
            and credit.currency == purchase.currency
            and identify(to_evidence(purchase)) == credit_merchant
            and 0 <= (credit.posted_date - purchase.posted_date).days <= 120
        }
        if len(candidates) > 1:
            raise Conflict("credit allocation crosses split children")
    predictions = []
    for index, part in enumerate(parts):
        rows = tuple(by_version[identifier] for identifier in part.evidence_ids)
        key = f"{detected.key}:split:{index}"
        prediction = _split_prediction(
            key,
            rows,
            command.effective_date,
            detected.algorithm_version,
            detected.config_version,
            require_supported=part.confirmed,
        )
        if len({identify(to_evidence(row)) for row in rows}) != 1:
            raise Conflict("split child merchant identity differs")
        predictions.append(prediction)
    edges = (
        await session.execute(
            select(Lineage.parent_id, Lineage.child_id).where(
                Lineage.owner_id == owner_id
            )
        )
    ).all()
    new_ids = [original.id if part.retain_id else new_id() for part in parts]
    for target_id in new_ids:
        if target_id != original.id:
            validate_lineage(edges, (original.id, target_id))
    settings = tuple(
        _split_settings(
            part,
            prediction,
            new_ids[index],
            state.decision_version + index + 1,
            command.effective_date,
        )
        for index, (part, prediction) in enumerate(zip(parts, predictions, strict=True))
    )
    retained_version = next(
        settings[index].version for index, part in enumerate(parts) if part.retain_id
    )
    new_generation = state.generation + 1
    async with session.begin_nested():
        targets = []
        for index, target_id in enumerate(new_ids):
            if target_id == original.id:
                target = original
                target.version += 1
            else:
                target = Stream(owner_id=owner_id, id=target_id, version=1)
                session.add(target)
            target.status = "unsupported"
            target.prediction_key = None
            target.kind = None
            target.confidence = None
            target.frequency = None
            target.anchor = None
            target.next_date = None
            target.expected_cents = None
            target.expected_currency = None
            target.reasons = None
            target.duplicate_keys = None
            targets.append(target)
        await session.flush()
        for index, target in enumerate(targets):
            session.add(_record(owner_id, "split", settings[index]))
            await session.flush()
            if target is not original:
                session.add(
                    Lineage(
                        owner_id=owner_id,
                        parent_id=original.id,
                        child_id=target.id,
                        decision_version=retained_version,
                    )
                )
        await session.flush()
        for membership in members:
            if new_ids[part_for_source[membership.source_id]] != original.id:
                membership.valid_to = new_generation
        await session.flush()
        for membership in members:
            target_id = new_ids[part_for_source[membership.source_id]]
            if target_id != original.id:
                session.add(
                    Membership(
                        owner_id=owner_id,
                        stream_id=target_id,
                        source_id=membership.source_id,
                        valid_from=new_generation,
                    )
                )
            session.add(
                Assignment(
                    owner_id=owner_id,
                    source_id=membership.source_id,
                    stream_id=target_id,
                    decision_version=settings[
                        part_for_source[membership.source_id]
                    ].version,
                    action="pin",
                )
            )
        state.generation = new_generation
        state.decision_version = settings[-1].version
        await session.flush()
    return tuple(
        StreamVersion(
            target.id,
            target.version,
            target.status,
            target.prediction_key,
            state.decision_version,
        )
        for target in targets
    )


async def apply_split_source_resolution(
    session: AsyncSession,
    owner_id: str,
    command: SplitSourceResolutionCommand,
) -> StreamVersion:
    """Append one exact-version pin or exclusion while a split owner is dirty.

    This is the sole decision writer allowed before reconciliation completes.
    The caller commits the choice and runs the ordinary detector drain later.
    """
    if type(command) is not SplitSourceResolutionCommand:
        raise TypeError("split source resolution command required")
    state = await _locked_state(session, owner_id)
    if (
        state.generation != command.generation
        or state.decision_version != command.decision_version
        or state.processed_generation >= state.generation
        or state.processed_date is None
        or command.effective_date < state.processed_date
        or state.algorithm_version != ALGORITHM_VERSION
    ):
        raise Conflict("owner split resolution version changed")
    parent = await session.get(
        Stream, (owner_id, command.split_parent_id), populate_existing=True
    )
    if parent is None:
        raise NotFound("split parent unavailable")
    if parent.version != command.split_parent_version or parent.status in (
        "merged",
        "canceled",
    ):
        raise Conflict("split parent version changed")
    # A structural split has Lineage rows linked to its retained parent
    # Decision. A source resolution has one Assignment and no new Lineage.
    edges = (
        await session.execute(
            select(Lineage.parent_id, Lineage.child_id, Lineage.decision_version)
            .join(
                Decision,
                and_(
                    Decision.owner_id == Lineage.owner_id,
                    Decision.version == Lineage.decision_version,
                    Decision.stream_id == Lineage.parent_id,
                    Decision.action == "split",
                ),
            )
            .where(Lineage.owner_id == owner_id)
        )
    ).all()
    families: dict[tuple[str, int], set[str]] = {}
    for root_id, child_id, version in edges:
        families.setdefault((root_id, version), {root_id}).add(child_id)
    matching = [
        members for (root_id, _), members in families.items() if root_id == parent.id
    ]
    if len(matching) != 1:
        raise Conflict("split family is unavailable or ambiguous")
    family = matching[0]
    if any(
        (root_id in family or child_id in family)
        and (root_id != parent.id or child_id not in family)
        for root_id, child_id, _ in edges
    ):
        raise Conflict("split family has intersecting lineage")
    if command.disposition == "pin":
        if command.target_stream_id not in family:
            raise Conflict("target is outside split family")
        target = await session.get(
            Stream, (owner_id, command.target_stream_id), populate_existing=True
        )
        if target is None:
            raise NotFound("split child unavailable")
        if target.version != command.target_version or target.status in (
            "merged",
            "canceled",
        ):
            raise Conflict("split child version changed")
    else:
        target = parent
    family_streams = (
        await session.scalars(
            select(Stream)
            .where(Stream.owner_id == owner_id, Stream.id.in_(family))
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(family_streams) != len(family) or any(
        row.status in ("merged", "canceled") for row in family_streams
    ):
        raise Conflict("split family has retired child")
    visible = await load_evidence(
        session, owner_id, state.generation, decision_version=state.decision_version
    )
    selected = next(
        (row for row in visible if row.version_id == command.evidence_version_id),
        None,
    )
    if (
        selected is None
        or selected.valid_to is not None
        or selected.posted_date > command.effective_date
        or selected.amount_cents <= 0
        or selected.currency_source not in ("explicit", "owner_confirmed")
        or not is_supported_currency(selected.currency)
        or len(eligible((to_evidence(selected),), command.effective_date).purchases)
        != 1
    ):
        raise Conflict("current posted spend version unavailable")
    source = await session.get(
        Source, (owner_id, selected.source_id), populate_existing=True
    )
    bank = await session.scalar(
        select(BankConnection)
        .where(
            BankConnection.owner_id == owner_id,
            BankConnection.id == selected.connection_id,
        )
        .execution_options(populate_existing=True)
    )
    card = await session.get(CardAccount, selected.card_id, populate_existing=True)
    if (
        source is None
        or source.connection_id != selected.connection_id
        or source.card_id != selected.card_id
        or bank is None
        or bank.lifecycle_status != "active"
        or card is None
        or card.connection_id != selected.connection_id
    ):
        raise Conflict("split source provenance changed")
    posted = tuple(
        to_evidence(row) for row in visible if row.posted_date <= command.effective_date
    )
    predictions = detect(
        group(posted, command.effective_date),
        command.effective_date,
        DetectionConfig(version=state.config_version or DetectionConfig().version),
    )
    candidate = [row for row in predictions if selected.source_id in row.evidence_ids]
    assignments = (
        await session.scalars(
            select(Assignment)
            .where(Assignment.owner_id == owner_id)
            .order_by(Assignment.decision_version, Assignment.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    latest = {row.source_id: row for row in assignments}
    memberships = (
        await session.scalars(
            select(Membership)
            .where(
                Membership.owner_id == owner_id,
                Membership.valid_from <= state.processed_generation,
                or_(
                    Membership.valid_to.is_(None),
                    state.processed_generation < Membership.valid_to,
                ),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    prior_family_sources = {
        row.source_id for row in memberships if row.stream_id in family
    }
    last_selected_membership = await session.scalar(
        select(Membership)
        .where(
            Membership.owner_id == owner_id,
            Membership.source_id == selected.source_id,
            Membership.valid_from <= state.processed_generation,
        )
        .order_by(Membership.valid_from.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    returning_family_source = (
        last_selected_membership is not None
        and last_selected_membership.stream_id in family
        and last_selected_membership.valid_to is not None
        and last_selected_membership.valid_to <= state.processed_generation
    )
    if (
        last_selected_membership is not None
        and last_selected_membership.stream_id not in family
    ):
        raise Conflict("source is outside the current split family")
    if len(candidate) != 1 or not (
        set(candidate[0].evidence_ids) & prior_family_sources or returning_family_source
    ):
        raise Conflict("source is outside the current split candidate")
    previous = latest.get(selected.source_id)
    if previous is not None:
        if previous.action == command.disposition and previous.stream_id == target.id:
            raise Conflict("split source choice already recorded")
        if command.disposition == "pin" or previous.stream_id not in family:
            raise Conflict("split source has another owner choice")
    settings = await latest_settings(session, owner_id, target.id)
    updated = replace(
        settings,
        version=state.decision_version + 1,
        effective_date=command.effective_date,
    )
    async with session.begin_nested():
        session.add(_record(owner_id, "split", updated))
        await session.flush()
        session.add(
            Assignment(
                owner_id=owner_id,
                source_id=selected.source_id,
                stream_id=target.id,
                decision_version=updated.version,
                action=command.disposition,
            )
        )
        target.version += 1
        target.next_date = None
        target.expected_cents = None
        target.expected_currency = None
        state.decision_version = updated.version
        await session.flush()
    return StreamVersion(
        target.id,
        target.version,
        target.status,
        target.prediction_key,
        state.decision_version,
    )


async def apply_merge_exclusion_release(
    session: AsyncSession, owner_id: str, command: ResolveMergeExclusionCommand
) -> StreamVersion:
    """Append an exact-version release for one corrected former duplicate track.

    The caller commits this choice, then runs the ordinary detector and
    reconciler in a separate session. No money is established by this writer.
    """
    state = await _locked_state(session, owner_id)
    if (
        state.generation != command.generation
        or state.decision_version != command.decision_version
        or state.processed_generation >= state.generation
        or state.processed_date is None
        or command.effective_date < state.processed_date
        or state.algorithm_version != ALGORITHM_VERSION
        or not state.config_version
    ):
        raise Conflict("owner merge release view changed")
    survivor = await session.get(
        Stream, (owner_id, command.survivor_id), populate_existing=True
    )
    retired = await session.get(
        Stream, (owner_id, command.retired_id), populate_existing=True
    )
    if survivor is None or retired is None:
        raise NotFound("merge release stream unavailable")
    if (
        survivor.version != command.survivor_version
        or survivor.status == "merged"
        or retired.version != command.retired_version
        or retired.status != "merged"
        or retired.survivor_id != survivor.id
    ):
        raise Conflict("merge release stream version changed")
    edges = (
        await session.scalars(
            select(Lineage)
            .where(Lineage.owner_id == owner_id, Lineage.parent_id == retired.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(edges) != 1 or edges[0].child_id != survivor.id:
        raise Conflict("merge release lineage unavailable")
    edge = edges[0]
    structural = await session.scalar(
        select(Decision).where(
            Decision.owner_id == owner_id,
            Decision.version == edge.decision_version,
            Decision.stream_id == survivor.id,
            Decision.action == "merge",
        )
    )
    if structural is None:
        raise Conflict("merge release decision unavailable")
    visible = await load_evidence(
        session, owner_id, state.generation, decision_version=state.decision_version
    )
    current = {
        row.source_id: row
        for row in visible
        if row.posted_date <= command.effective_date
    }
    selected_versions = (
        await session.scalars(
            select(EvidenceVersion)
            .where(
                EvidenceVersion.owner_id == owner_id,
                EvidenceVersion.id.in_(command.evidence_version_ids),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    selected_sources = {row.source_id for row in selected_versions}
    if (
        len(selected_versions) != len(command.evidence_version_ids)
        or len(selected_sources) != len(selected_versions)
        or any(
            row.valid_to is not None
            or row.valid_from > state.generation
            or row.source_id not in current
            or current[row.source_id].version_id != row.id
            or row.posted_date > command.effective_date
            for row in selected_versions
        )
    ):
        raise Conflict("merge release needs exact current posted versions")
    source_rows = (
        await session.scalars(
            select(Source)
            .where(Source.owner_id == owner_id, Source.id.in_(selected_sources))
            .execution_options(populate_existing=True)
        )
    ).all()
    provenance = {row.id: row for row in source_rows}
    banks = (
        await session.scalars(
            select(BankConnection)
            .where(
                BankConnection.owner_id == owner_id,
                BankConnection.id.in_({row.connection_id for row in selected_versions}),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    bank_by_id = {row.id: row for row in banks}
    cards = (
        await session.scalars(
            select(CardAccount)
            .where(CardAccount.id.in_({row.card_id for row in selected_versions}))
            .execution_options(populate_existing=True)
        )
    ).all()
    card_by_id = {row.id: row for row in cards}
    if len(provenance) != len(selected_sources) or any(
        provenance[row.source_id].connection_id != row.connection_id
        or provenance[row.source_id].card_id != row.card_id
        or row.connection_id not in bank_by_id
        or bank_by_id[row.connection_id].lifecycle_status != "active"
        or row.card_id not in card_by_id
        or card_by_id[row.card_id].connection_id != row.connection_id
        for row in selected_versions
    ):
        raise Conflict("merge release source provenance unavailable")
    selected = tuple(current[source] for source in sorted(selected_sources))
    purchases = eligible(
        tuple(to_evidence(row) for row in visible), command.effective_date
    )
    if any(
        row.amount_cents <= 0 or not is_supported_currency(row.currency)
        for row in selected
    ) or not selected_sources <= {row.id for row in purchases.purchases}:
        raise Conflict("merge release requires supported posted spend")
    assignments = (
        await session.scalars(
            select(Assignment)
            .where(Assignment.owner_id == owner_id)
            .order_by(Assignment.decision_version, Assignment.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    latest = {row.source_id: row for row in assignments}
    if any(
        source not in latest
        or latest[source].action != "exclude"
        or latest[source].stream_id != survivor.id
        or latest[source].decision_version != edge.decision_version
        for source in selected_sources
    ):
        raise Conflict("merge release source choice changed")
    canonical_sources = {
        source
        for source, row in latest.items()
        if row.action == "pin"
        and row.stream_id == survivor.id
        and row.decision_version == edge.decision_version
        and source in current
    }
    if len(canonical_sources) < 2:
        raise Conflict("merge release canonical bank proof unavailable")
    selected_merchants = [identify(to_evidence(row)) for row in selected]
    canonical_merchants = [
        identify(to_evidence(current[source])) for source in canonical_sources
    ]
    if (
        any(
            merchant is None for merchant in (*selected_merchants, *canonical_merchants)
        )
        or len({merchant.key for merchant in selected_merchants if merchant}) != 1
        or len({merchant.key for merchant in canonical_merchants if merchant}) != 1
        or any(
            chosen.key == original.key
            or (chosen.entity_id and chosen.entity_id == original.entity_id)
            or (chosen.name and chosen.name == original.name)
            for chosen in selected_merchants
            for original in canonical_merchants
            if chosen and original
        )
    ):
        raise Conflict("merge release merchant identity is not distinct")
    raw = detect(
        group(tuple(to_evidence(row) for row in visible), command.effective_date),
        command.effective_date,
        DetectionConfig(version=state.config_version),
    )
    candidates = [
        prediction
        for prediction in raw
        if selected_sources.intersection(prediction.evidence_ids)
    ]
    if (
        len(candidates) != 1
        or set(candidates[0].evidence_ids) != selected_sources
        or candidates[0].duplicate_keys
        or candidates[0].kind in (StreamKind.TRANSFER, StreamKind.CARD_PAYMENT)
        or any(
            reason.code in _MERGE_RELEASE_AMBIGUOUS for reason in candidates[0].reasons
        )
    ):
        raise Conflict("merge release needs one complete distinct raw candidate")
    # Credits with direct predecessor evidence or a matching merchant/card can
    # make the candidate's eventual actuals disputed; do not release it here.
    if any(
        credit.amount_cents < 0
        and (
            credit.predecessor_id in selected_sources
            or any(
                credit.card_id == purchase.card_id
                and credit.currency == purchase.currency
                and identify(to_evidence(credit)) == identify(to_evidence(purchase))
                and 0 <= (credit.posted_date - purchase.posted_date).days <= 120
                for purchase in selected
            )
        )
        for credit in visible
    ):
        raise Conflict("merge release credit allocation is disputed")
    current_settings = await latest_settings(session, owner_id, survivor.id)
    settings = replace(
        current_settings,
        version=state.decision_version + 1,
        effective_date=command.effective_date,
    )
    async with session.begin_nested():
        session.add(_record(owner_id, "merge", settings))
        await session.flush()
        for source in sorted(selected_sources):
            session.add(
                Assignment(
                    owner_id=owner_id,
                    source_id=source,
                    stream_id=survivor.id,
                    decision_version=settings.version,
                    action="release",
                )
            )
        state.decision_version = settings.version
        survivor.version += 1
        survivor.next_date = None
        survivor.expected_cents = None
        survivor.expected_currency = None
        await session.flush()
    return StreamVersion(
        survivor.id,
        survivor.version,
        survivor.status,
        survivor.prediction_key,
        state.decision_version,
    )


_CORRECTION_FACTS = (
    "source_id",
    "connection_id",
    "card_id",
    "institution_id",
    "posted_date",
    "amount_cents",
    "currency",
    "currency_source",
    "merchant_id",
    "merchant",
    "descriptor",
    "category",
    "predecessor_id",
)
_DUPLICATE_CHOICE_FACTS = tuple(
    field for field in _CORRECTION_FACTS if field not in ("descriptor", "category")
)


async def apply_released_correction(
    session: AsyncSession, owner_id: str, command: ResolveReleasedCorrectionCommand
) -> tuple[StreamVersion, StreamVersion]:
    """Rebind exact corrected versions without inheriting the old review consent.

    The owner choice commits while State is dirty. Detection and reconciliation
    run separately after commit; neither this command nor a stale confirmation
    is allowed to establish forecast money.
    """
    state = await _locked_state(session, owner_id)
    if (
        state.generation != command.generation
        or state.decision_version != command.decision_version
        or state.processed_generation >= state.generation
        or state.processed_date is None
        or command.effective_date < state.processed_date
        or state.algorithm_version != ALGORITHM_VERSION
        or not state.config_version
    ):
        raise Conflict("released correction owner view changed")
    survivor = await session.get(
        Stream, (owner_id, command.survivor_id), populate_existing=True
    )
    review = await session.get(
        Stream, (owner_id, command.review_id), populate_existing=True
    )
    if survivor is None or review is None:
        raise NotFound("released correction stream unavailable")
    if (
        survivor.version != command.survivor_version
        or review.version != command.review_version
        or survivor.status == "merged"
        or review.status == "merged"
    ):
        raise Conflict("released correction stream version changed")
    visible = await load_evidence(
        session, owner_id, state.generation, decision_version=state.decision_version
    )
    current = {
        row.source_id: row
        for row in visible
        if row.posted_date <= command.effective_date
    }
    versions = (
        await session.scalars(
            select(EvidenceVersion)
            .where(
                EvidenceVersion.owner_id == owner_id,
                EvidenceVersion.id.in_(command.evidence_version_ids),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    sources = {row.source_id for row in versions}
    if (
        len(versions) != len(command.evidence_version_ids)
        or len(sources) != len(versions)
        or any(
            row.valid_to is not None
            or row.valid_from > state.generation
            or row.source_id not in current
            or current[row.source_id].version_id != row.id
            for row in versions
        )
    ):
        raise Conflict("released correction needs exact current posted versions")
    provenance = {
        row.id: row
        for row in (
            await session.scalars(
                select(Source)
                .where(Source.owner_id == owner_id, Source.id.in_(sources))
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    banks = {
        row.id: row
        for row in (
            await session.scalars(
                select(BankConnection)
                .where(
                    BankConnection.owner_id == owner_id,
                    BankConnection.id.in_({row.connection_id for row in versions}),
                )
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    cards = {
        row.id: row
        for row in (
            await session.scalars(
                select(CardAccount)
                .where(CardAccount.id.in_({row.card_id for row in versions}))
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    if len(provenance) != len(sources) or any(
        provenance[row.source_id].connection_id != row.connection_id
        or provenance[row.source_id].card_id != row.card_id
        or row.connection_id not in banks
        or banks[row.connection_id].lifecycle_status != "active"
        or row.card_id not in cards
        or cards[row.card_id].connection_id != row.connection_id
        for row in versions
    ):
        raise Conflict("released correction source provenance unavailable")
    selected = tuple(current[source] for source in sorted(sources))
    purchases = eligible(
        tuple(to_evidence(row) for row in visible), command.effective_date
    )
    if any(
        row.amount_cents <= 0 or not is_supported_currency(row.currency)
        for row in selected
    ) or not sources <= {row.id for row in purchases.purchases}:
        raise Conflict("released correction requires supported posted spend")
    assignments = (
        await session.scalars(
            select(Assignment)
            .where(Assignment.owner_id == owner_id)
            .order_by(Assignment.decision_version, Assignment.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    latest = {row.source_id: row for row in assignments}
    if any(
        source not in latest
        or latest[source].action not in ("release", "exclude")
        or latest[source].stream_id != survivor.id
        for source in sources
    ):
        raise Conflict("released correction source choice changed")
    edges = (
        await session.scalars(
            select(Lineage)
            .where(Lineage.owner_id == owner_id, Lineage.child_id == survivor.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    structural_versions = {
        edge.decision_version
        for edge in edges
        if all(
            any(
                row.source_id == source
                and row.stream_id == survivor.id
                and row.action == "exclude"
                and row.decision_version == edge.decision_version
                for row in assignments
            )
            for source in sources
        )
    }
    if len(structural_versions) != 1:
        raise Conflict("released correction structural merge unavailable")
    structural_version = next(iter(structural_versions))
    edge = next(row for row in edges if row.decision_version == structural_version)
    retired = await session.get(
        Stream, (owner_id, edge.parent_id), populate_existing=True
    )
    structural = await session.scalar(
        select(Decision).where(
            Decision.owner_id == owner_id,
            Decision.version == structural_version,
            Decision.stream_id == survivor.id,
            Decision.action == "merge",
        )
    )
    if (
        retired is None
        or retired.status != "merged"
        or retired.survivor_id != survivor.id
        or structural is None
    ):
        raise Conflict("released correction merge history unavailable")
    if command.disposition == "keep_duplicate" and any(
        latest[source].action == "exclude"
        and not any(
            row.source_id == source
            and row.action == "release"
            and row.stream_id == survivor.id
            and structural_version
            < row.decision_version
            < latest[source].decision_version
            for row in assignments
        )
        for source in sources
    ):
        raise Conflict("released correction source was not released")
    memberships = (
        await session.scalars(
            select(Membership)
            .where(Membership.owner_id == owner_id, Membership.source_id.in_(sources))
            .order_by(Membership.valid_from, Membership.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    open_members = {row.source_id: row for row in memberships if row.valid_to is None}
    reviewed = {
        source: [
            row
            for row in memberships
            if row.source_id == source
            and row.stream_id == review.id
            and row.valid_from <= state.processed_generation
        ]
        for source in sources
    }
    # Reconciliation writes only processed generations. A later Membership is
    # an owner choice that a sync overtook before its drain.
    last_membership = {
        source: max(
            (
                row
                for row in memberships
                if row.source_id == source and row.valid_from < state.generation
            ),
            key=lambda row: row.valid_from,
            default=None,
        )
        for source in sources
    }
    if any(
        not reviewed[source]
        or last_membership[source] is None
        or last_membership[source].stream_id
        != (review.id if latest[source].action == "release" else survivor.id)
        or source in open_members
        and open_members[source].stream_id
        != (review.id if latest[source].action == "release" else survivor.id)
        or any(
            row.source_id == source and row.valid_from >= state.generation
            for row in memberships
        )
        for source in sources
    ):
        raise Conflict("released correction reviewed membership unavailable")
    canonical_sources = {
        source
        for source, row in latest.items()
        if row.action == "pin"
        and row.stream_id == survivor.id
        and row.decision_version == structural_version
        and source in current
    }
    if len(canonical_sources) < 2:
        raise Conflict("released correction canonical proof unavailable")
    canonical = tuple(current[source] for source in sorted(canonical_sources))
    processed = {
        row.source_id: row
        for row in await load_evidence(
            session,
            owner_id,
            state.processed_generation,
            decision_version=state.decision_version,
        )
    }
    if any(
        source not in processed
        or any(
            getattr(current[source], field) != getattr(processed[source], field)
            for field in _CORRECTION_FACTS
        )
        for source in canonical_sources
    ):
        raise Conflict("released correction canonical evidence changed")
    chosen_merchants = [identify(to_evidence(row)) for row in selected]
    canonical_merchants = [identify(to_evidence(row)) for row in canonical]
    if (
        any(merchant is None for merchant in (*chosen_merchants, *canonical_merchants))
        or len({merchant.key for merchant in canonical_merchants if merchant}) != 1
    ):
        raise Conflict("released correction merchant proof unavailable")
    raw = detect(
        group(tuple(to_evidence(row) for row in visible), command.effective_date),
        command.effective_date,
        DetectionConfig(version=state.config_version),
    )
    candidates = [
        prediction
        for prediction in raw
        if sources.intersection(prediction.evidence_ids)
    ]
    if len(candidates) != 1 or not sources <= set(candidates[0].evidence_ids):
        raise Conflict("released correction needs one complete raw candidate")
    candidate = candidates[0]
    if command.disposition == "rereview":
        if (
            set(candidate.evidence_ids) != sources
            or candidate.duplicate_keys
            or candidate.kind
            not in (StreamKind.SUBSCRIPTION, StreamKind.BILL, StreamKind.INSTALLMENT)
            or candidate.frequency is None
            or candidate.anchor is None
            or candidate.expected is None
            or not is_supported_currency(candidate.expected.currency)
            or any(
                reason.code in _MERGE_RELEASE_AMBIGUOUS for reason in candidate.reasons
            )
            or len({merchant.key for merchant in chosen_merchants if merchant}) != 1
            or any(
                chosen.key == original.key
                or (chosen.entity_id and chosen.entity_id == original.entity_id)
                or (chosen.name and chosen.name == original.name)
                for chosen in chosen_merchants
                for original in canonical_merchants
                if chosen and original
            )
        ):
            raise Conflict("released correction needs distinct supported recurrence")
    else:
        # A singleton restored duplicate can rejoin a detector track with
        # still-excluded siblings. None of those unchosen raw Sources may be
        # new, released, or excluded by another structural merge.
        other_sources = set(candidate.evidence_ids) - sources
        if any(
            other not in latest
            or latest[other].action != "exclude"
            or latest[other].stream_id != survivor.id
            or not any(
                row.source_id == other
                and row.stream_id == survivor.id
                and row.action == "exclude"
                and row.decision_version == structural_version
                for row in assignments
            )
            for other in other_sources
        ):
            raise Conflict("released correction raw group has unrelated sources")
        # A renewed duplicate exclusion keeps the original structural merge's
        # bank facts. Changed descriptor or eligible category can be explicitly
        # excluded when merchant, provenance, amount and slot prove a duplicate.
        # Unchosen excluded siblings remain bound to their original facts, or
        # to the complete facts of a later processed owner exclusion.
        retired_closes = [
            row.valid_to
            for row in memberships
            if row.stream_id == retired.id and row.valid_to is not None
        ]
        if not retired_closes:
            raise Conflict("released correction original evidence unavailable")
        merge_generation = max(retired_closes)
        original = {
            row.source_id: row
            for row in await load_evidence(
                session,
                owner_id,
                merge_generation,
                decision_version=structural_version,
            )
        }
        approved_others: dict[str, EvidenceRow] = {}
        renewed_others = {
            source
            for source in other_sources
            if latest[source].decision_version != structural_version
        }
        if renewed_others:
            decisions = {
                row.version: row
                for row in (
                    await session.scalars(
                        select(Decision).where(
                            Decision.owner_id == owner_id,
                            Decision.version.in_(
                                {
                                    latest[source].decision_version
                                    for source in renewed_others
                                }
                            ),
                        )
                    )
                ).all()
            }
            open_siblings = {
                row.source_id: row
                for row in (
                    await session.scalars(
                        select(Membership).where(
                            Membership.owner_id == owner_id,
                            Membership.source_id.in_(renewed_others),
                            Membership.valid_to.is_(None),
                        )
                    )
                ).all()
            }
            for source in renewed_others:
                choice = decisions.get(latest[source].decision_version)
                member = open_siblings.get(source)
                if (
                    choice is None
                    or choice.action != "edit"
                    or member is None
                    or member.stream_id != survivor.id
                    or not merge_generation < member.valid_from < state.generation
                    or not any(
                        row.source_id == source
                        and row.stream_id == survivor.id
                        and row.action == "release"
                        and structural_version
                        < row.decision_version
                        < latest[source].decision_version
                        for row in assignments
                    )
                ):
                    raise Conflict(
                        "released correction sibling owner proof unavailable"
                    )
                at_choice = {
                    row.source_id: row
                    for row in await load_evidence(
                        session,
                        owner_id,
                        member.valid_from,
                        decision_version=latest[source].decision_version,
                    )
                }
                if source not in at_choice:
                    raise Conflict("released correction sibling evidence unavailable")
                approved_others[source] = at_choice[source]
        if any(
            source not in original
            or any(
                getattr(current[source], field)
                != getattr(approved_others.get(source, original[source]), field)
                for field in (
                    _CORRECTION_FACTS
                    if source in other_sources
                    else _DUPLICATE_CHOICE_FACTS
                )
            )
            or source in approved_others
            and any(
                getattr(approved_others[source], field)
                != getattr(original[source], field)
                for field in _DUPLICATE_CHOICE_FACTS
            )
            for source in sources | other_sources
        ):
            raise Conflict("released correction is not the original duplicate")
        canonical_fit = best_fit(
            tuple(to_evidence(row) for row in canonical), command.effective_date
        )
        if canonical_fit is None:
            raise Conflict("released correction canonical cadence unavailable")
        slots = {
            _slot_index(
                canonical_fit.anchor, canonical_fit.frequency, row.posted_date
            ): row
            for row in canonical
        }
        if (
            None in slots
            or len(slots) != len(canonical)
            or any(
                chosen.key != canonical_merchants[0].key
                for chosen in chosen_merchants
                if chosen is not None
            )
            or any(
                (
                    slot := _slot_index(
                        canonical_fit.anchor, canonical_fit.frequency, row.posted_date
                    )
                )
                not in slots
                or row.amount_cents != slots[slot].amount_cents
                or row.currency != slots[slot].currency
                for row in selected
            )
        ):
            raise Conflict("released correction canonical duplicate slots unavailable")
    if any(
        credit.amount_cents < 0
        and (
            credit.predecessor_id in sources
            or any(
                credit.card_id == purchase.card_id
                and credit.currency == purchase.currency
                and identify(to_evidence(credit)) == identify(to_evidence(purchase))
                and 0 <= (credit.posted_date - purchase.posted_date).days <= 120
                for purchase in selected
            )
        )
        for credit in visible
    ):
        raise Conflict("released correction credit allocation is disputed")
    current_settings = await latest_settings(session, owner_id, review.id)
    reset = replace(
        current_settings,
        version=state.decision_version + 1,
        effective_date=command.effective_date,
        name=None,
        frequency=None,
        expected=None,
        confirmed=False,
        dismissed=False,
        canceled_on=None,
        cadence_confirmation_pending=False,
        confirmed_frequency=None,
        confirmed_currency=None,
        confirmed_anchor=None,
    )
    target = review.id if command.disposition == "rereview" else survivor.id
    async with session.begin_nested():
        session.add(_record(owner_id, "edit", reset))
        await session.flush()
        for source in sorted(sources):
            session.add(
                Assignment(
                    owner_id=owner_id,
                    source_id=source,
                    stream_id=survivor.id,
                    decision_version=reset.version,
                    action="release"
                    if command.disposition == "rereview"
                    else "exclude",
                )
            )
            previous = open_members.get(source)
            if previous is not None:
                previous.valid_to = state.generation
        await session.flush()
        for source in sorted(sources):
            session.add(
                Membership(
                    owner_id=owner_id,
                    source_id=source,
                    stream_id=target,
                    valid_from=state.generation,
                )
            )
        state.decision_version = reset.version
        review.version += 1
        review.status = "unsupported"
        review.next_date = None
        review.expected_cents = None
        review.expected_currency = None
        survivor.version += 1
        survivor.next_date = None
        survivor.expected_cents = None
        survivor.expected_currency = None
        await session.flush()
    return (
        StreamVersion(
            survivor.id,
            survivor.version,
            survivor.status,
            survivor.prediction_key,
            state.decision_version,
        ),
        StreamVersion(
            review.id,
            review.version,
            review.status,
            review.prediction_key,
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
        "merge",
        "split",
    }:
        raise ValueError("decision action requires its own guarded writer")
    canonical_ids = _merge_shape(command) if command.action == "merge" else None
    split_parts = _split_shape(command) if command.action == "split" else None
    review_ids = (
        _currency_review_ids(command) if command.action == "confirm_currency" else None
    )
    if (
        review_ids is None
        and canonical_ids is None
        and split_parts is None
        and (
            command.related_id is not None
            or command.related_version is not None
            or command.canonical_ids
            or command.parts
            or command.evidence_version_ids
            or command.currency is not None
        )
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
    if canonical_ids is not None:
        return await _merge(session, owner_id, command, state, stream, canonical_ids)
    if split_parts is not None:
        return await _split(session, owner_id, command, state, stream, split_parts)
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
