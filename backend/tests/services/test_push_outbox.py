import asyncio
import os
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.models import new_id
from app.push.devices import DeviceKeys, register, revoke
from app.push.models import Attempt, Device, Outbox
from app.push.outbox import (
    REPORT_TTL,
    TEST_TTL,
    IneligibleDevice,
    RequestConflict,
    TestRateLimited,
    enqueue,
)
from tests.services.test_push_devices import NOW, registration, setup_owners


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


async def test_atomic_rollback_and_report_fanout(database, devices):
    first, second, foreign = devices
    event = "report/" + new_id()
    async with database.session() as session:
        # A caller can roll back its own writes and the outbox as one unit.
        device = await session.get(Device, ("a", first.id))
        device.label = "Uncommitted"
        await enqueue(session, "a", event, first.id, 1, NOW, NOW + REPORT_TTL)
        await session.rollback()
    async with database.session_factory.begin() as session:
        assert (await session.get(Device, ("a", first.id))).label == "Phone"
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 0
        for d in (first, second):
            row_id = await enqueue(session, "a", event, d.id, 1, NOW, NOW + REPORT_TTL)
            assert row_id == await enqueue(
                session, "a", event, d.id, 2, NOW, NOW + REPORT_TTL
            )
            row = await session.get(Outbox, ("a", row_id))
            assert row.state == "queued" and row.attempts == 0 and row.next_at == NOW
            assert row.device_version == 1
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 2
        for key, version, at in (
            (foreign.id, 1, NOW),
            (first.id, 2, NOW),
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


async def test_revoke_fences_claims_but_keeps_inflight_marker(database, devices):
    first, *_ = devices
    async with database.session_factory.begin() as session:
        for sending in (False, True):
            row_id = await enqueue(
                session, "a", "report/" + new_id(), first.id, 1, NOW, NOW + REPORT_TTL
            )
            row = await session.get(Outbox, ("a", row_id))
            row.state, row.attempts, row.claim_token = "running", 1, new_id()
            row.lease_until = NOW + timedelta(seconds=120)
            row.sending_at = NOW if sending else None
            session.add(
                Attempt(
                    owner_id="a",
                    outbox_id=row_id,
                    number=1,
                    started_at=NOW,
                    claim_token=row.claim_token,
                )
            )
        await revoke(session, "a", first.id, 1, NOW + timedelta(seconds=1))
    async with database.session() as session:
        results = (await session.execute(select(Outbox, Attempt).join(Attempt))).all()
        assert len(results) == 2
        for row, attempt in results:
            if row.sending_at:
                assert row.state == "running" and row.claim_token == attempt.claim_token
                assert attempt.ended_at is None
            else:
                assert (
                    row.state == "suppressed"
                    and row.claim_token is row.lease_until is None
                )
                assert attempt.outcome == "suppressed" and attempt.ended_at > NOW
