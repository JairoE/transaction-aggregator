"""Report publishing and durable slot enumeration in caller-owned transactions.

Prepare outside the writer. The runner finalizes its claim and enqueues eligible
alerts in the same transaction as persist. Roll back on any failure.
"""

import json
from dataclasses import InitVar, dataclass, field, is_dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from functools import cache
from hashlib import sha256
from types import UnionType
from typing import get_args, get_origin, get_type_hints
from uuid import UUID

from sqlalchemy import false, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.card_masks import normalize_card_mask
from app.models import BankConnection, SyncJob
from app.services.connection_health import classify_connection_health
from app.subscriptions.models import State

from . import domain
from .domain import JsonValue, Period, Snapshot, utc_datetime
from .models import Report, Request, Run, Schedule
from .schedule import (
    CATCHUP_BATCH_SIZE,
    REPORT_TIMEZONE,
    Schedule as Calendar,
    ScheduleMode,
    Slot,
    due,
    periods,
)


class Conflict(Exception):
    """Conflicting request, stale revision, preference or input version."""


class NotFound(Exception):
    """No such resource for this owner."""


async def lock_writes(session: AsyncSession) -> None:
    # sqlite3 legacy mode does not start a transaction on SELECT. Take the
    # writer first, including when the caller already holds it for a claim.
    await session.execute(
        update(Run)
        .where(false())
        .values(attempts=Run.attempts)
        .execution_options(synchronize_session=False)
    )


async def current_schedule(session: AsyncSession, owner_id: str) -> Calendar | None:
    row = await session.scalar(
        select(Schedule)
        .where(Schedule.owner_id == owner_id, Schedule.effective_until.is_(None))
        .execution_options(populate_existing=True)
    )
    if row is None:
        return None
    return Calendar(
        row.effective_at, ScheduleMode(row.mode), row.version, row.scanned_through
    )


async def _start(session: AsyncSession, owner_id: str, calendar: Calendar) -> Calendar:
    session.add(
        Schedule(
            owner_id=owner_id,
            version=calendar.version,
            mode=calendar.mode,
            effective_at=calendar.effective_at,
            scanned_through=calendar.scanned_through,
        )
    )
    await session.flush()
    return calendar


async def ensure_schedule(
    session: AsyncSession, owner_id: str, now: datetime
) -> Calendar:
    """Enable on first observation, without a historical backfill."""
    await lock_writes(session)
    current = await current_schedule(session, owner_id)
    return current or await _start(
        session, owner_id, Calendar(now, scanned_through=now)
    )


async def _scan(
    session: AsyncSession, owner_id: str, calendar: Calendar, through: datetime
) -> tuple[Slot, ...]:
    slots = due(calendar, through, limit=CATCHUP_BATCH_SIZE)
    if not slots:
        return ()
    existing = await session.scalars(
        select(Run)
        .where(
            Run.owner_id == owner_id, Run.local_date.in_([s.local_date for s in slots])
        )
        .execution_options(populate_existing=True)
    )
    known = {run.local_date: run for run in existing}
    for slot in slots:
        prior = known.get(slot.local_date)
        if prior is None:
            session.add(
                Run(
                    owner_id=owner_id,
                    local_date=slot.local_date,
                    due_at=slot.due_at,
                    schedule_version=calendar.version,
                )
            )
        elif prior.due_at != slot.due_at or prior.schedule_version != calendar.version:
            raise Conflict
    await session.flush()
    advanced = await session.scalar(
        update(Schedule)
        .where(
            Schedule.owner_id == owner_id,
            Schedule.version == calendar.version,
            Schedule.effective_until.is_(None),
            Schedule.scanned_through == calendar.scanned_through,
        )
        .values(scanned_through=slots[-1].due_at)
        .returning(Schedule.id)
    )
    if advanced is None:
        raise Conflict
    return slots


async def materialize(
    session: AsyncSession, owner_id: str, through: datetime
) -> tuple[Slot, ...]:
    """One durable batch. Repeat in fresh transactions while a batch is full."""
    await lock_writes(session)
    current = await current_schedule(session, owner_id)
    if current is None:
        raise NotFound
    return await _scan(session, owner_id, current, through)


async def change_schedule(
    session: AsyncSession,
    owner_id: str,
    expected_version: int,
    mode: ScheduleMode,
    now: datetime,
) -> Calendar:
    """The prior preference owns every slot up to and including the cutover."""
    now = utc_datetime(now)
    mode = ScheduleMode(mode)
    await lock_writes(session)
    old = await current_schedule(session, owner_id)
    if (
        old is None
        or type(expected_version) is not int
        or old.version != expected_version
        or now < old.scanned_through
    ):
        raise Conflict
    while batch := await _scan(session, owner_id, old, now):
        old = replace(old, scanned_through=batch[-1].due_at)
        if len(batch) < CATCHUP_BATCH_SIZE:
            break
    closed = await session.scalar(
        update(Schedule)
        .where(
            Schedule.owner_id == owner_id,
            Schedule.version == old.version,
            Schedule.effective_until.is_(None),
            Schedule.scanned_through == old.scanned_through,
        )
        .values(effective_until=now)
        .returning(Schedule.id)
    )
    if closed is None:
        raise Conflict
    return await _start(session, owner_id, Calendar(now, mode, old.version + 1, now))


@cache
def _fields(record: type) -> dict:
    # Use the published domain schema. Resolve 'date' in the module rather
    # than the slots of Charge and Renewal, which also have a field named date.
    return get_type_hints(record, localns=vars(domain))


def _decode(expected, value, *, identifier=False):
    """Inverse of Snapshot.to_json_dict for schema 1, without coercions."""
    if expected is domain.ReportValue:
        if type(value) is str:
            return _decode(str, value)
        if value is None or type(value) in (int, bool):
            return value
        return _decode(domain.Money, value)
    if expected is domain.Reason:
        # Facts have dynamic keys, but cannot bypass the private field policy.
        facts = value["facts"]
        if {"descriptor", "card_number", "access_token"}.intersection(facts):
            raise ValueError
        mask = facts.get("mask")
        if mask is not None and normalize_card_mask(mask) != mask:
            raise ValueError
        return domain.Reason(
            _decode(str, value["code"]),
            tuple(
                (
                    _decode(str, key),
                    _decode(
                        tuple[domain.ReportValue, ...]
                        if type(fact) is list
                        else domain.ReportValue,
                        fact,
                    ),
                )
                for key, fact in facts.items()
            ),
        )
    if get_origin(expected) is UnionType:
        # All other unions in v1 are T | None.
        return (
            None
            if value is None
            else _decode(get_args(expected)[0], value, identifier=identifier)
        )
    if get_origin(expected) is tuple and type(value) is list:
        return tuple(
            _decode(get_args(expected)[0], item, identifier=identifier)
            for item in value
        )
    if is_dataclass(expected) and type(value) is dict:
        return expected(
            **{
                # Only declared resource references are opaque. Dynamic
                # fact names and string atoms are always displayable text.
                key: _decode(kind, value[key], identifier=key.endswith(("_id", "_ids")))
                for key, kind in _fields(expected).items()
            }
        )
    if expected in (date, datetime):
        return expected.fromisoformat(value)
    if expected in (str, int, bool) and type(value) is expected:
        if expected is str and (
            "\0" in value
            or (not identifier and domain._safe_bank_label(value) != value)
        ):
            raise ValueError
        return value
    if isinstance(expected, type) and issubclass(expected, StrEnum):
        return expected(value)
    raise ValueError


def _canonical(payload: dict) -> str:
    return json.dumps(payload, allow_nan=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class Prepared:
    """Validate and detach before acquiring the writer, including nested money,
    history, masks, structured facts and explicit nulls. Never log the payload.
    """

    owner_id: str
    snapshot: InitVar[dict[str, JsonValue]]
    fence: tuple[int, int]
    generated_at: datetime
    stale_after_minutes: int | None = None
    data: Snapshot = field(init=False, repr=False)
    snapshot_json: str = field(init=False, repr=False)

    def __post_init__(self, snapshot: dict[str, JsonValue]) -> None:
        now = utc_datetime(self.generated_at)
        try:
            data: Snapshot = _decode(Snapshot, snapshot)
            encoded = _canonical(data.to_json_dict())
            if (
                data.schema_version != domain.SNAPSHOT_SCHEMA_VERSION
                or not data.algorithm_version.strip()
                or not data.config_version.strip()
                or data.confirmed_count > data.active_count
                or any(item.version < 0 for item in data.items)
                or data.knowledge_at > now
                or data.period.end_exclusive != data.as_of + timedelta(days=1)
                or data.comparison.end_exclusive > data.period.start
                or self.fence != (data.generation, data.decision_version)
                or any(type(v) is not int for v in self.fence)
                or encoded != _canonical(snapshot)
            ):
                raise ValueError
        except (TypeError, AttributeError, KeyError, OverflowError, ValueError):
            raise ValueError("Invalid report snapshot or fence") from None
        object.__setattr__(self, "generated_at", now)
        object.__setattr__(self, "data", data)
        object.__setattr__(self, "snapshot_json", encoded)


def _uuid(value: str) -> None:
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError("Expected a canonical UUID")


@dataclass(frozen=True, slots=True)
class Manual:
    request_id: str

    def __post_init__(self) -> None:
        _uuid(self.request_id)


@dataclass(frozen=True, slots=True)
class Revision:
    request_id: str
    report_id: str

    def __post_init__(self) -> None:
        _uuid(self.request_id)
        _uuid(self.report_id)


@dataclass(frozen=True, slots=True)
class Scheduled:
    local_date: date

    def __post_init__(self) -> None:
        if type(self.local_date) is not date or self.local_date.day not in (1, 15):
            raise ValueError("Invalid slot date")


type Identity = Manual | Revision | Scheduled


def _digest(identity: Manual | Revision) -> bytes:
    # Hash the HTTP operation and input, never today's date or derived data.
    operation = (
        {"action": "manual"}
        if isinstance(identity, Manual)
        else {
            "action": "revision",
            "report_id": identity.report_id,
        }
    )
    return sha256(_canonical(operation).encode()).digest()


async def replay(
    session: AsyncSession, owner_id: str, identity: Identity
) -> Report | None:
    """Optional read before preparation. persist rechecks under the writer."""
    if isinstance(identity, Scheduled):
        return await session.scalar(
            select(Report).where(
                Report.owner_id == owner_id,
                Report.slot_date == identity.local_date,
                Report.revision == 1,
            )
        )
    request = await session.get(Request, (owner_id, identity.request_id))
    if request is None:
        return None
    if request.digest != _digest(identity):
        raise Conflict
    return await session.get(Report, (owner_id, request.report_id))


async def baseline(
    session: AsyncSession,
    owner_id: str,
    slot_date: date | None,
    generated_at: datetime,
) -> Report | None:
    """Latest committed revision known at preparation for an earlier slot."""
    generated_at = utc_datetime(generated_at)
    return await session.scalar(
        select(Report)
        .join(
            Run,
            (Report.owner_id == Run.owner_id) & (Report.slot_date == Run.local_date),
        )
        .where(
            Report.owner_id == owner_id,
            Report.generated_at <= generated_at,
            Report.slot_date < slot_date if slot_date else Run.due_at < generated_at,
        )
        .order_by(Report.slot_date.desc(), Report.revision.desc())
        .limit(1)
    )


async def _check_inputs(
    session: AsyncSession, owner_id: str, prepared: Prepared, now: datetime
) -> None:
    row = (
        await session.execute(
            select(State.generation, State.decision_version).where(
                State.owner_id == owner_id
            )
        )
    ).one_or_none()
    if (tuple(row) if row else (0, 0)) != prepared.fence:
        raise Conflict

    # A sync job or a connection status can change without new transactions.
    active_job = (
        select(SyncJob.id)
        .where(
            SyncJob.connection_id == BankConnection.id,
            SyncJob.state.in_(("queued", "running")),
        )
        .exists()
    )
    connections = await session.execute(
        select(BankConnection, active_job)
        .options(
            load_only(
                BankConnection.lifecycle_status,
                BankConnection.last_successful_sync_at,
                BankConnection.last_error_code,
                BankConnection.consent_expiration_at,
            )
        )
        .where(
            BankConnection.owner_id == owner_id,
            BankConnection.lifecycle_status == "active",
        )
        .execution_options(populate_existing=True)
    )
    sources = {source.connection_id: source for source in prepared.data.sources}
    if len(sources) != len(prepared.data.sources):
        raise Conflict
    for connection, syncing in connections:
        source = sources.pop(connection.id, None)
        health = classify_connection_health(
            connection,
            syncing,
            now=now,
            stale_after_minutes=prepared.stale_after_minutes,
        )
        if source is None or (source.state, source.action, source.cache_as_of) != (
            health.state,
            health.action,
            health.cache_as_of,
        ):
            raise Conflict
    if sources:
        raise Conflict


def _manual_periods(generated_at: datetime) -> tuple[Period, Period]:
    today = generated_at.astimezone(REPORT_TIMEZONE).date()
    start = today.replace(day=1)
    prior = (start - timedelta(days=1)).replace(day=1)
    return Period(start, today + timedelta(days=1)), Period(
        prior, min(start, prior + timedelta(days=today.day))
    )


async def persist(
    session: AsyncSession,
    owner_id: str,
    prepared: Prepared,
    identity: Identity,
    *,
    clock: domain.Clock | None = None,
) -> Report:
    """Resolve replay first, then compare input, baseline and revision fences."""
    if prepared.owner_id != owner_id:
        raise NotFound
    await lock_writes(session)
    saved = await replay(session, owner_id, identity)
    if saved is not None:
        return saved

    data = prepared.data
    prior = None
    if isinstance(identity, Revision):
        prior = await session.get(Report, (owner_id, identity.report_id))
        if prior is None:
            raise NotFound
        key, slot_date = prior.logical_key, prior.slot_date
        latest = await session.scalar(
            select(Report.id)
            .where(Report.owner_id == owner_id, Report.logical_key == key)
            .order_by(Report.revision.desc())
            .limit(1)
        )
        if latest != prior.id or prior.generated_at > prepared.generated_at:
            raise Conflict
        windows = (
            Period(prior.period_start, prior.period_end),
            Period(prior.comparison_start, prior.comparison_end),
        )
    elif isinstance(identity, Scheduled):
        slot_date = identity.local_date
        key = "scheduled/" + slot_date.isoformat()
        run = await session.scalar(
            select(Run).where(Run.owner_id == owner_id, Run.local_date == slot_date)
        )
        if run is None:
            raise NotFound
        if run.due_at > prepared.generated_at:
            raise Conflict
        windows = periods(Slot(slot_date, run.due_at, run.schedule_version))
    else:
        slot_date = None
        key = "manual/" + identity.request_id
        windows = _manual_periods(prepared.generated_at)
    if windows != (data.period, data.comparison):
        raise Conflict
    now = utc_datetime(clock.now()) if clock else prepared.generated_at
    await _check_inputs(session, owner_id, prepared, now)
    previous = await baseline(session, owner_id, slot_date, prepared.generated_at)
    if data.previous_report_id != (previous.id if previous else None):
        raise Conflict

    report = Report(
        owner_id=owner_id,
        logical_key=key,
        slot_date=slot_date,
        kind="scheduled" if slot_date else "manual",
        revision=prior.revision + 1 if prior else 1,
        prior_revision_id=prior.id if prior else None,
        previous_report_id=data.previous_report_id,
        generated_at=prepared.generated_at,
        knowledge_at=data.knowledge_at,
        as_of=data.as_of,
        period_start=data.period.start,
        period_end=data.period.end_exclusive,
        comparison_start=data.comparison.start,
        comparison_end=data.comparison.end_exclusive,
        schema_version=data.schema_version,
        algorithm_version=data.algorithm_version,
        config_version=data.config_version,
        generation=data.generation,
        decision_version=data.decision_version,
        snapshot_json=prepared.snapshot_json,
    )
    session.add(report)
    await session.flush()
    if not isinstance(identity, Scheduled):
        session.add(
            Request(
                owner_id=owner_id,
                id=identity.request_id,
                digest=_digest(identity),
                report_id=report.id,
            )
        )
        await session.flush()
    return report
