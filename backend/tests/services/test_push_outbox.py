import asyncio
import os
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.models import new_id
from app.push.devices import (
    DeviceKeys,
    expire,
    invalidate_vapid,
    register,
    replace,
    revoke,
    set_enabled,
)
from app.push.models import Attempt, Device, Outbox
from app.push.outbox import (
    REPORT_TTL,
    TEST_TTL,
    IneligibleDevice,
    RequestConflict,
    TestRateLimited,
    enqueue,
)
from app.reporting.models import Report, Run
from tests.services.test_push_devices import NOW, registration, setup_owners
from tests.services.test_report_store import DUE, record_slot


@pytest.fixture
async def devices(database, monkeypatch):
    keys = DeviceKeys(os.urandom(32), 1, 1)
    await setup_owners(database)
    regs = [registration(monkeypatch, str(i)) for i in range(3)]
    async with database.session_factory.begin() as session:
        return [
            await register(session, owner, reg, keys, NOW)
            for owner, reg in zip(("a", "a", "b"), regs, strict=True)
        ]


async def queue(session, device, now=NOW, event=None):
    return await enqueue(
        session,
        device.owner_id,
        event or "test/" + new_id(),
        device.id,
        device.registration_version,
        now,
        now + TEST_TTL,
    )


async def test_default_test_event_is_ready_on_worker_clock(database, devices):
    async with database.session_factory.begin() as session:
        row_id = await queue(session, devices[0])
        row = await session.get(Outbox, ("a", row_id))
        assert NOW.hour == 0
        assert row.due_at == row.next_at == NOW
        assert row.expires_at == NOW + TEST_TTL


async def test_atomic_rollback_and_report_fanout(database, devices):
    first, second, foreign = devices
    async with database.session() as session:
        # A caller can roll back its own writes and the outbox as one unit.
        device = await session.get(Device, ("a", first.id))
        device.label = "Uncommitted"
        event = "report/" + (await record_slot(session)).id
        await enqueue(session, "a", event, first.id, 1, DUE, DUE + REPORT_TTL)
        await session.rollback()
    async with database.session_factory.begin() as session:
        assert (await session.get(Device, ("a", first.id))).label == "Phone"
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 0
        assert await session.scalar(select(func.count()).select_from(Report)) == 0
        assert await session.scalar(select(func.count()).select_from(Run)) == 0
        event = "report/" + (await record_slot(session)).id
        for d in (first, second):
            row_id = await enqueue(session, "a", event, d.id, 1, DUE, DUE + REPORT_TTL)
            assert row_id == await enqueue(
                session, "a", event, d.id, 2, DUE, DUE + REPORT_TTL
            )
            row = await session.get(Outbox, ("a", row_id))
            assert row.state == "queued" and row.attempts == 0 and row.next_at == DUE
            assert row.device_version == 1
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 2
        for key, version, at in (
            (foreign.id, 1, DUE),
            (first.id, 2, DUE),
            (first.id, 1, NOW - timedelta(seconds=1)),
        ):
            with pytest.raises(IneligibleDevice):
                await enqueue(
                    session,
                    "a",
                    "report/" + new_id(),
                    key,
                    version,
                    at,
                    at + REPORT_TTL,
                )


async def test_reject_bad_event_and_ttl(database, devices):
    first, *_ = devices
    async with database.session() as session:
        for event, ttl in (
            ("arbitrary/" + new_id(), TEST_TTL),
            ("test/bad", TEST_TTL),
            ("test/" + new_id(), REPORT_TTL),
            ("report/" + new_id(), timedelta(0)),
            ("report/" + new_id(), REPORT_TTL + timedelta(seconds=1)),
        ):
            with pytest.raises(ValueError):
                await enqueue(session, "a", event, first.id, 1, NOW, NOW + ttl)


async def test_test_request_replay_and_rolling_limits(database, devices):
    first, second, foreign = devices
    event = "test/" + new_id()
    async with database.session_factory.begin() as session:
        original = await queue(session, first, event=event)
        assert await queue(session, first, event=event) == original
        with pytest.raises(RequestConflict):
            await queue(session, second, event=event)
        with pytest.raises(TestRateLimited) as limited:
            await queue(session, first, NOW + timedelta(milliseconds=500))
        assert limited.value.retry_after_seconds == 60
        for minute in range(1, 5):
            await queue(session, first, NOW + timedelta(minutes=minute))
        await revoke(session, "a", first.id, 1, NOW + TEST_TTL)
        with pytest.raises(TestRateLimited) as limited:
            await queue(session, second, NOW + TEST_TTL)
        assert limited.value.retry_after_seconds == 3300
        assert await queue(session, foreign, event=event) != original
        await queue(session, second, NOW + timedelta(hours=1))


async def test_same_endpoint_reopt_in_keeps_minute_window(database, monkeypatch):
    await setup_owners(database)
    keys = DeviceKeys(os.urandom(32), 1, 1)
    reg = registration(monkeypatch)
    async with database.session_factory.begin() as session:
        first = await register(session, "a", reg, keys, NOW)
        await queue(session, first)
        await revoke(session, "a", first.id, 1, NOW)
        again = await register(session, "a", reg, keys, NOW)
        with pytest.raises(TestRateLimited):
            await queue(session, again)
        await queue(session, again, NOW + timedelta(minutes=1))


@pytest.mark.parametrize("race", ["replay", "minute", "hour"])
async def test_atomic_limits_under_racing_writers(database, devices, race):
    first, second, _ = devices
    if race == "hour":
        async with database.session_factory.begin() as session:
            for minute in range(4):
                await queue(session, first, NOW + timedelta(minutes=minute))

    async def send(device, event):
        try:
            async with database.session_factory.begin() as session:
                return await queue(session, device, NOW + TEST_TTL, event)
        except TestRateLimited:
            return None

    event = "test/" + new_id()
    results = await asyncio.gather(
        send(first, event),
        send(second if race == "hour" else first, event if race == "replay" else None),
    )
    if race == "replay":
        assert results[0] == results[1] and results[0]
    else:
        assert results.count(None) == 1
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Outbox)) == (
            5 if race == "hour" else 1
        )


@pytest.mark.parametrize(
    "change,status",
    [
        ("revoke", "revoked"),
        ("disable", "disabled"),
        ("replace", "active"),
        ("expire", "expired"),
        ("vapid", "reregister"),
    ],
)
async def test_device_change_fences_claims_but_keeps_inflight_marker(
    database, monkeypatch, change, status
):
    await setup_owners(database)
    secret = os.urandom(32)
    keys = DeviceKeys(secret, 1, 1)
    reg = registration(monkeypatch)
    replacement = registration(monkeypatch, "replacement")
    async with database.session_factory.begin() as session:
        device = await register(session, "a", reg, keys, DUE.replace(month=8))

    # The caller samples time before acquiring the writer. A worker commits
    # claims on both sides of that timestamp before the device change runs.
    requested = DUE + timedelta(seconds=2)
    async with database.session_factory.begin() as session:
        for seconds, sending, due in (
            (1, False, DUE.replace(month=8)),
            (3, False, DUE.replace(month=8, day=15)),
            (4, True, DUE),
        ):
            report = await record_slot(session, due)
            started = DUE + timedelta(seconds=seconds)
            row_id = await enqueue(
                session, "a", "report/" + report.id, device.id, 1, due, due + REPORT_TTL
            )
            row = await session.get(Outbox, ("a", row_id))
            row.state, row.attempts, row.claim_token = "running", 1, new_id()
            row.lease_until = started + timedelta(seconds=120)
            if sending:
                row.sending_at = started
                submitted = row_id
            session.add(
                Attempt(
                    owner_id="a",
                    outbox_id=row_id,
                    number=1,
                    started_at=started,
                    claim_token=row.claim_token,
                )
            )

    async with database.session_factory.begin() as session:
        if change == "revoke":
            await revoke(session, "a", device.id, 1, requested)
        elif change == "disable":
            await set_enabled(session, "a", device.id, 1, False, keys, requested)
        elif change == "replace":
            await replace(session, "a", device.id, 1, replacement, keys, requested)
        elif change == "expire":
            assert await expire(session, "a", device.id, 1, keys, requested)
        else:
            new_keys = DeviceKeys(secret, 1, 2)
            assert await invalidate_vapid(session, new_keys, requested) == 1

    async with database.session() as session:
        current = await session.get(Device, ("a", device.id))
        assert (current.status, current.registration_version) == (status, 2)
        results = (await session.execute(select(Outbox, Attempt).join(Attempt))).all()
        assert len(results) == 3
        for row, attempt in results:
            if row.id == submitted:
                assert row.state == "running" and row.claim_token == attempt.claim_token
                assert row.sending_at == attempt.started_at
                assert row.lease_until == attempt.started_at + timedelta(seconds=120)
                assert attempt.ended_at is attempt.outcome is None
            else:
                assert row.state == "suppressed"
                assert row.claim_token is row.lease_until is row.sending_at is None
                assert attempt.outcome == "suppressed"
                assert attempt.ended_at == max(requested, attempt.started_at)
