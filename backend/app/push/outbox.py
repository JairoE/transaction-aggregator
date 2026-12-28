"""Caller-owned transactions for push events. No provider I/O or commits.

The report runner selects the latest due slot and checks its remaining lifetime
in the report transaction. The delivery worker rechecks those facts before I/O.
"""

from datetime import datetime, timedelta
from math import ceil
from uuid import UUID

from sqlalchemy import false, func, literal, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import UtcDateTime
from app.push.models import Attempt, Device, Outbox

TEST_TTL = timedelta(minutes=5)
REPORT_TTL = timedelta(days=1)


class IneligibleDevice(Exception):
    """Absent, stale, or outside the current consent interval."""


class RequestConflict(Exception):
    """The owner already used this test UUID on another device."""


class TestRateLimited(Exception):
    __test__ = False

    def __init__(self, retry_after_seconds: int):
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Push test limit reached")


async def lock_writes(session: AsyncSession) -> None:
    # A SELECT alone doesn't start a transaction under sqlite3 legacy mode.
    # Acquire the SQLite writer before checking uniqueness, versions or quotas,
    # even if the caller already started a transaction. No rows are modified.
    await session.execute(
        update(Device)
        .where(false())
        .values(enabled=Device.enabled)
        .execution_options(synchronize_session=False)
    )


async def eligible_devices(
    session: AsyncSession, owner_id: str, due_at: datetime
) -> list[tuple[str, int]]:
    """Call inside the report writer after checking the slot and schedule fence."""
    rows = await session.execute(
        select(Device.id, Device.registration_version).where(
            Device.owner_id == owner_id,
            Device.enabled,
            Device.consent_since <= due_at,
        )
    )
    return [(row.id, row.registration_version) for row in rows]


async def _check_limits(session: AsyncSession, device: Device, now: datetime) -> None:
    # Count committed requests regardless of outcome, version changes or revoke.
    # A fresh opt-in on the same endpoint cannot reset its one-minute limit.
    rows = (
        await session.scalars(
            select(Outbox)
            .where(
                Outbox.owner_id == device.owner_id,
                text("event_id GLOB 'test/*'"),
                Outbox.due_at > now - timedelta(hours=1),
            )
            .order_by(Outbox.due_at.desc())
            .limit(5)
        )
    ).all()
    retry_at = now
    if len(rows) == 5:
        retry_at = rows[-1].due_at + timedelta(hours=1)
    for row in rows:
        # Across encryption rotation fingerprints aren't comparable. Conservatively
        # wait out the remaining minute for that owner's prior-key requests.
        if (
            row.device_id == device.id
            or row.test_key_id != device.key_id
            or row.test_fingerprint == device.fingerprint
        ):
            retry_at = max(retry_at, row.due_at + timedelta(minutes=1))
    if retry_at > now:
        raise TestRateLimited(ceil((retry_at - now).total_seconds()))


async def enqueue(
    session: AsyncSession,
    owner_id: str,
    event_id: str,
    device_id: str,
    device_version: int,
    due_at: datetime,
    expires_at: datetime,
) -> str:
    """Return the durable event row ID. For a test, due_at is server UTC now."""
    kind, _, identifier = event_id.partition("/")
    if kind not in ("test", "report") or str(UUID(identifier)) != identifier:
        raise ValueError("Invalid push event")
    lifetime = expires_at - due_at
    test = kind == "test"
    if (test and lifetime != TEST_TTL) or not timedelta(0) < lifetime <= REPORT_TTL:
        raise ValueError("Invalid push lifetime")

    await lock_writes(session)
    device = await session.get(Device, (owner_id, device_id), populate_existing=True)
    if device is None:
        raise IneligibleDevice
    existing = select(Outbox).where(
        Outbox.owner_id == owner_id, Outbox.event_id == event_id
    )
    if not test:
        existing = existing.where(Outbox.device_id == device_id)
    prior = await session.scalar(existing)
    if prior is not None:
        if prior.device_id != device_id:
            raise RequestConflict
        return prior.id

    if (
        not device.enabled
        or device.registration_version != device_version
        or device.consent_since is None
        or device.consent_since > due_at
    ):
        raise IneligibleDevice
    if test:
        await _check_limits(session, device, due_at)
    row = Outbox(
        owner_id=owner_id,
        event_id=event_id,
        device_id=device_id,
        device_version=device_version,
        due_at=due_at,
        next_at=due_at,
        expires_at=expires_at,
        test_fingerprint=device.fingerprint if test else None,
        test_key_id=device.key_id if test else None,
    )
    session.add(row)
    await session.flush()
    return row.id


async def suppress_pending(
    session: AsyncSession, device: Device, now: datetime
) -> None:
    """Cancel unsent work for the old version. A submitted send needs its own ack."""
    pending = await session.scalars(
        update(Outbox)
        .where(
            Outbox.owner_id == device.owner_id,
            Outbox.device_id == device.id,
            Outbox.device_version == device.registration_version,
            Outbox.state.in_(("queued", "retry", "running")),
            Outbox.sending_at.is_(None),
        )
        .values(state="suppressed", claim_token=None, lease_until=None)
        .returning(Outbox.id)
    )
    ids = list(pending)
    if ids:
        # A worker can start after the caller samples now but win the writer.
        # Compare each start against the same UTC text format used on disk.
        ended_at = func.max(Attempt.started_at, literal(now, type_=UtcDateTime))
        await session.execute(
            update(Attempt)
            .where(
                Attempt.owner_id == device.owner_id,
                Attempt.outbox_id.in_(ids),
                Attempt.ended_at.is_(None),
            )
            .values(outcome="suppressed", ended_at=ended_at)
        )
