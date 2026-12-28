import asyncio
import threading
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from app.push.devices import replace, revoke
from app.push.transport import SendResult
from app.push.worker import LEASE, _LostClaim
from tests.services.test_push_devices import NOW, registration
from tests.services.test_push_worker import history, setup_worker


async def test_simultaneous_writers_claim_once(database, monkeypatch):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    polls = await asyncio.gather(*(delivery.run_once() for _ in range(4)))
    assert polls.count(True) == len(delivery.transport.calls) == 1
    row, [attempt], _ = await history(database, row_id)
    assert row.state == attempt.outcome == "accepted"


async def pause_before_dispatch(delivery):
    deliver = delivery._deliver
    paused = AsyncMock()
    delivery._deliver = paused
    try:
        assert await delivery.run_once()
        return paused.await_args.args[0]
    finally:
        delivery._deliver = deliver


async def test_crash_before_submission_old_token_cannot_send(database, monkeypatch):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    first = await pause_before_dispatch(delivery)
    row, [attempt], _ = await history(database, row_id)
    assert row.lease_until == NOW + LEASE
    assert row.claim_token == attempt.claim_token == first.token
    delivery.now.return_value = row.lease_until - timedelta(microseconds=1)
    assert not await delivery.run_once()
    delivery.now.return_value = row.lease_until

    # Resume the stalled worker while its successor holds a fresh lease.
    second = await pause_before_dispatch(delivery)
    assert first.token != second.token
    with pytest.raises(_LostClaim):
        await delivery._deliver(first)
    assert not delivery.transport.calls
    await delivery._deliver(second)
    row, attempts, _ = await history(database, row_id)
    assert row.state == "accepted" and len(delivery.transport.calls) == 1
    assert [a.outcome for a in attempts] == ["abandoned", "accepted"]
    assert attempts[0].ended_at == attempts[1].started_at == delivery.now()


async def test_expired_unsent_crash_becomes_expired(database, monkeypatch):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    await pause_before_dispatch(delivery)
    delivery.now.return_value += timedelta(days=1)
    assert await delivery.run_once()
    row, [attempt], _ = await history(database, row_id)
    assert row.state == "expired" and attempt.outcome == "abandoned"
    assert not delivery.transport.calls


async def test_revoke_between_claim_and_dispatch(database, monkeypatch):
    delivery, device, row_id = await setup_worker(database, monkeypatch)
    deliver = delivery._deliver

    async def interrupt(claim):
        async with database.session_factory.begin() as session:
            await revoke(session, "a", device.id, 1, NOW)
        await deliver(claim)

    delivery._deliver = interrupt
    assert await delivery.run_once()
    row, [attempt], current = await history(database, row_id)
    assert row.state == attempt.outcome == "suppressed"
    assert current.status == "revoked" and not delivery.transport.calls


@pytest.mark.parametrize(
    "operation,result,expected",
    [
        ("replace", SendResult("expired", 410), "expired"),
        ("revoke", SendResult("accepted", 201), "accepted"),
        ("revoke", SendResult("transient", 503), "suppressed"),
        ("recover", SendResult("expired", 404), "unknown"),
        ("lose_lease", SendResult("accepted", 201), "unknown"),
    ],
)
async def test_committed_marker_unlocked_during_io_and_late_ack_fenced(
    database, monkeypatch, operation, result, expected
):
    delivery, device, row_id = await setup_worker(database, monkeypatch)
    replacement = registration(monkeypatch, "new")
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def submit(*args):
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise TimeoutError
        return result

    delivery.transport.send = submit
    task = asyncio.create_task(delivery.run_once())
    try:
        async with asyncio.timeout(3):
            await started.wait()
            row, [attempt], _ = await history(database, row_id)
            assert row.sending_at == NOW and row.claim_token == attempt.claim_token
            assert not await delivery.run_once()
            if operation in ("recover", "lose_lease"):
                delivery.now.return_value = row.lease_until
                if operation == "recover":
                    assert await delivery.run_once()
            else:
                async with database.session_factory.begin() as session:
                    if operation == "revoke":
                        await revoke(session, "a", device.id, 1, NOW)
                    else:
                        await replace(
                            session, "a", device.id, 1, replacement, delivery.keys, NOW
                        )
    finally:
        release.set()
        await task

    if operation == "lose_lease":
        row, [attempt], _ = await history(database, row_id)
        assert row.state == "running" and attempt.ended_at is None
        assert await delivery.run_once()
    assert not await delivery.run_once()
    row, [attempt], current = await history(database, row_id)
    assert row.state == expected
    assert current.last_accepted_at is current.last_failed_at is None
    if operation == "replace":
        assert current.enabled and current.registration_version == 2
        assert delivery.keys.for_delivery(current, 2) == replacement.subscription
    elif operation == "revoke":
        assert current.status == "revoked" and current.ciphertext is None
    else:
        assert current.enabled and attempt.outcome == "unknown"
        assert attempt.status is None


async def test_zero_row_attempt_close_rolls_back_ack_and_expiration(
    database, monkeypatch
):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    delivery.transport.results.append(SendResult("expired", 410))
    async with database.session_factory.begin() as session:
        await session.execute(
            text(
                "CREATE TRIGGER block_close BEFORE UPDATE ON si_attempts "
                "BEGIN SELECT RAISE(IGNORE); END"
            )
        )
    assert await delivery.run_once()
    row, [attempt], current = await history(database, row_id)
    assert row.state == "running" and row.sending_at == NOW
    assert attempt.outcome is attempt.ended_at is None
    assert current.enabled and current.last_failed_at is None
    async with database.session_factory.begin() as session:
        await session.execute(text("DROP TRIGGER block_close"))
    delivery.now.return_value += LEASE
    assert await delivery.run_once()
    row, [attempt], _ = await history(database, row_id)
    assert row.state == attempt.outcome == "unknown"
    assert len(delivery.transport.calls) == 1
