"""One durable push job per poll. No provider work holds a database session."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID

from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import Database
from app.models import UtcDateTime, new_id
from app.push.devices import CredentialsUnavailable, DeviceConflict, DeviceKeys, expire
from app.push.models import Attempt, Device, Outbox
from app.push.outbox import REPORT_TTL, TEST_TTL, lock_writes
from app.push.retry import MAX_ATTEMPTS, Jitter, retry_at
from app.push.transport import (
    PROVIDER_TIMEOUT_SECONDS,
    Payload,
    SendBudget,
    SendResult,
    Subscription,
    Transport,
    send_budget,
)

LEASE = timedelta(seconds=120)
Latest = Callable[[AsyncSession, str, str, datetime, datetime], Awaitable[bool]]


class _LostClaim(Exception):
    """Roll back the whole transition, including device and attempt changes."""


@dataclass(frozen=True)
class _Claim:
    owner_id: str
    row_id: str
    token: str


def _ready(at: datetime):
    return and_(
        Outbox.state.in_(("queued", "retry")),
        Outbox.due_at <= at,
        or_(Outbox.next_at <= at, Outbox.expires_at <= at),
    )


async def _change(
    session: AsyncSession,
    row: Outbox,
    at: datetime,
    *,
    recovery: bool = False,
    **values,
) -> None:
    if row.state == "running":
        guard = Outbox.lease_until <= at if recovery else Outbox.lease_until > at
    else:
        guard = _ready(at)
    changed = await session.scalar(
        update(Outbox)
        .where(
            Outbox.owner_id == row.owner_id,
            Outbox.id == row.id,
            Outbox.state == row.state,
            Outbox.attempts == row.attempts,
            Outbox.claim_token == row.claim_token,
            Outbox.sending_at == row.sending_at,
            guard,
        )
        .values(**values)
        .returning(Outbox.id)
        .execution_options(synchronize_session=False)
    )
    if changed is None:
        raise _LostClaim


async def _close_attempt(
    session: AsyncSession, row: Outbox, at: datetime, outcome: str, status: int | None
) -> None:
    closed = await session.scalar(
        update(Attempt)
        .where(
            Attempt.owner_id == row.owner_id,
            Attempt.outbox_id == row.id,
            Attempt.claim_token == row.claim_token,
            Attempt.number == row.attempts,
            Attempt.ended_at.is_(None),
        )
        .values(
            ended_at=func.max(Attempt.started_at, literal(at, type_=UtcDateTime)),
            outcome=outcome,
            status=status,
        )
        .returning(Attempt.id)
        .execution_options(synchronize_session=False)
    )
    if closed is None:
        raise _LostClaim


async def _finish(
    session: AsyncSession,
    row: Outbox,
    at: datetime,
    state: str,
    outcome: str,
    status: int | None = None,
    next_at: datetime | None = None,
    *,
    recovery: bool = False,
) -> None:
    await _change(
        session,
        row,
        at,
        recovery=recovery,
        state=state,
        next_at=next_at or row.next_at,
        claim_token=None,
        lease_until=None,
        sending_at=None,
    )
    if row.state == "running":
        await _close_attempt(session, row, at, outcome, status)


async def _claim(session: AsyncSession, row: Outbox, at: datetime) -> _Claim | None:
    recovery = row.state == "running"
    if row.sending_at is not None:
        # Even an expired or revoked event may already have been accepted.
        await _finish(session, row, at, "unknown", "unknown", recovery=True)
        return None
    if row.expires_at <= at or row.attempts >= MAX_ATTEMPTS:
        state = "expired" if row.expires_at <= at else "failed"
        await _finish(session, row, at, state, "abandoned", recovery=recovery)
        return None
    if recovery:
        await _close_attempt(session, row, at, "abandoned", None)

    token = new_id()
    number = row.attempts + 1
    await _change(
        session,
        row,
        at,
        recovery=recovery,
        state="running",
        attempts=number,
        claim_token=token,
        lease_until=at + LEASE,
    )
    session.add(
        Attempt(
            owner_id=row.owner_id,
            outbox_id=row.id,
            number=number,
            claim_token=token,
            started_at=at,
        )
    )
    return _Claim(row.owner_id, row.id, token)


async def _owned(session: AsyncSession, claim: _Claim, *, sending: bool) -> Outbox:
    await lock_writes(session)
    row = await session.get(Outbox, (claim.owner_id, claim.row_id))
    if (
        row is None
        or row.state != "running"
        or row.claim_token != claim.token
        or (row.sending_at is not None) != sending
    ):
        raise _LostClaim
    return row


async def _current_device(session: AsyncSession, row: Outbox) -> Device | None:
    device = await session.get(Device, (row.owner_id, row.device_id))
    if (
        device is None
        or not device.enabled
        or device.registration_version != row.device_version
        or device.consent_since is None
        or device.consent_since > row.due_at
    ):
        return None
    return device


def _payload(row: Outbox) -> Payload:
    kind, _, identifier = row.event_id.partition("/")
    if str(UUID(identifier)) != identifier:
        raise ValueError
    lifetime = row.expires_at - row.due_at
    if kind == "test" and lifetime == TEST_TTL:
        return {"kind": "test"}
    if kind == "report" and timedelta(0) < lifetime <= REPORT_TTL:
        return {"kind": "report", "report_id": identifier}
    raise ValueError


class DeliveryWorker:
    """Bind is_latest(session, owner_id, report_id, due_at, checked_at) at startup.

    The predicate runs under the dispatch writer. Check persisted schedules
    including newer due slots that have not yet been materialized. Only an
    explicit True authorizes a report. Tests do not consult the schedule.
    """

    def __init__(
        self,
        database: Database,
        keys: DeviceKeys,
        transport: Transport,
        now: Callable[[], datetime],
        *,
        is_latest: Latest,
        jitter: Jitter = random.uniform,
    ) -> None:
        self.database = database
        self.keys = keys
        self.transport = transport
        self.now = now
        self.is_latest = is_latest
        self.jitter = jitter

    async def run_once(self) -> bool:
        """Return False if idle. Recover expired leases before new work."""
        try:
            async with self.database.session_factory.begin() as session:
                await lock_writes(session)
                at = self.now()
                stale = and_(Outbox.state == "running", Outbox.lease_until <= at)
                row = await session.scalar(
                    select(Outbox)
                    .where(or_(stale, _ready(at)))
                    .order_by(stale.desc(), Outbox.next_at, Outbox.owner_id, Outbox.id)
                    .limit(1)
                )
                if row is None:
                    return False
                claim = await _claim(session, row, self.now())
            if claim is not None:
                await self._deliver(claim)
        except _LostClaim:
            # A competing transition won or the lease expired. No replay.
            pass
        return True

    async def _deliver(self, claim: _Claim) -> None:
        async with self.database.session_factory.begin() as session:
            row = await _owned(session, claim, sending=False)
            device = await _current_device(session, row)
            if device is None:
                await _finish(session, row, self.now(), "suppressed", "suppressed")
                return
            try:
                subscription = self.keys.for_delivery(device, row.device_version)
                payload = _payload(row)
            except (CredentialsUnavailable, DeviceConflict, ValueError):
                await _finish(session, row, self.now(), "failed", "configuration")
                return
            if payload["kind"] == "report":
                eligible = await self.is_latest(
                    session, row.owner_id, payload["report_id"], row.due_at, self.now()
                )
                if eligible is not True:
                    await _finish(session, row, self.now(), "suppressed", "suppressed")
                    return
            at = self.now()
            if at < row.due_at:
                raise _LostClaim
            if row.expires_at - at < timedelta(seconds=1):
                await _finish(session, row, at, "expired", "expired")
                return
            await _change(session, row, at, sending_at=at)

        # A crash or cancellation from this point leaves a submitted marker.
        # Recovery must record unknown even if the event expires meanwhile.
        result = await self._send(row, subscription, payload)
        await self._acknowledge(claim, result)

    async def _send(
        self, row: Outbox, subscription: Subscription, payload: Payload
    ) -> SendResult:
        assert row.lease_until is not None
        remaining = (min(row.lease_until, row.expires_at) - self.now()).total_seconds()
        seconds = min(PROVIDER_TIMEOUT_SECONDS, remaining)

        def remaining_ttl() -> int:
            now = self.now()
            if not row.due_at <= now < row.lease_until:
                return 0
            return int((row.expires_at - now).total_seconds())

        budget = SendBudget(monotonic() + seconds, remaining_ttl)

        def submit() -> SendResult:
            # to_thread may queue before this code runs. Never grant a new
            # timeout or a full original TTL after waiting for a thread.
            ttl = remaining_ttl()
            if budget.cancelled.is_set() or monotonic() >= budget.deadline or ttl <= 0:
                return SendResult("unknown")
            return self.transport.send(subscription, payload, ttl)

        token = send_budget.set(budget)
        try:
            async with asyncio.timeout(seconds):
                result = await asyncio.to_thread(submit)
            if monotonic() < budget.deadline:
                return result
        except Exception:
            # Never expose raw transport errors or retry an ambiguous send.
            pass
        finally:
            budget.cancelled.set()
            send_budget.reset(token)
        return SendResult("unknown")

    async def _acknowledge(self, claim: _Claim, result: SendResult) -> None:
        async with self.database.session_factory.begin() as session:
            row = await _owned(session, claim, sending=True)
            device = await _current_device(session, row)
            at = self.now()
            outcome: str = result.outcome
            state = outcome
            next_at = None
            if outcome == "permanent":
                state = "failed"
                if result.status in (401, 403):
                    outcome = "configuration"
            elif outcome == "transient":
                if device is None:
                    state = "suppressed"
                elif row.attempts >= MAX_ATTEMPTS:
                    state = "failed"
                else:
                    next_at = retry_at(
                        row.attempts,
                        at,
                        row.expires_at,
                        result.retry_after_seconds,
                        self.jitter,
                    )
                    state = "retry" if next_at is not None else "expired"

            await _finish(session, row, at, state, outcome, result.status, next_at)
            if device is None or outcome == "unknown":
                return
            if outcome == "accepted":
                device.last_accepted_at = at
            elif outcome == "expired" and result.status in (404, 410):
                await expire(
                    session,
                    row.owner_id,
                    row.device_id,
                    row.device_version,
                    self.keys,
                    at,
                )
            else:
                device.last_failed_at = at
