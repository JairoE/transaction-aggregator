"""Offline delivery tests use owner-scoped synthetic data and a recording sender."""

import asyncio
import os
import socket
import threading
from datetime import timedelta
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from alembic import command
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select

from app.config import Settings
from app.db import create_database
from app.models import new_id
from app.push import transport, worker
from app.push.devices import DeviceKeys, register
from app.push.identity import VapidIdentity
from app.push.models import Attempt, Device, Outbox
from app.push.outbox import REPORT_TTL, TEST_TTL, enqueue
from app.push.transport import RecordingTransport, SendResult, WebPushTransport
from app.push.worker import DeliveryWorker
from tests.conftest import alembic_config
from tests.services.test_push_devices import NOW, registration, setup_owners
from tests.services.test_push_outbox import queue


async def setup_worker(database, monkeypatch, report_id=None):
    await setup_owners(database)
    keys = DeviceKeys(os.urandom(32), 1, 1)
    reg = registration(monkeypatch)
    async with database.session_factory.begin() as session:
        device = await register(session, "a", reg, keys, NOW)
        if report_id is None:
            row_id = await queue(session, device)
        else:
            row_id = await enqueue(
                session, "a", "report/" + report_id, device.id, 1, NOW, NOW + REPORT_TTL
            )
    delivery = DeliveryWorker(
        database,
        keys,
        RecordingTransport(),
        Mock(return_value=NOW),
        is_latest=AsyncMock(return_value=True),
        jitter=lambda low, high: low,
    )
    return delivery, device, row_id


async def history(database, row_id):
    async with database.session() as session:
        row = await session.get(Outbox, ("a", row_id))
        attempts = list(
            await session.scalars(
                select(Attempt)
                .where(Attempt.owner_id == "a", Attempt.outbox_id == row_id)
                .order_by(Attempt.number)
            )
        )
        device = await session.get(Device, ("a", row.device_id))
    assert row.attempts == len(attempts)
    if row.state != "running":
        assert row.claim_token is row.lease_until is row.sending_at is None
        assert all(a.ended_at >= a.started_at for a in attempts)
    return row, attempts, device


async def test_test_payload_remaining_ttl_and_device_acceptance(database, monkeypatch):
    delivery, device, row_id = await setup_worker(database, monkeypatch)
    delivery.now.return_value = NOW - timedelta(microseconds=1)
    assert not await delivery.run_once()
    delivery.now.return_value = NOW + timedelta(seconds=15, microseconds=1)
    assert await delivery.run_once()
    assert not await delivery.run_once()
    assert delivery.transport.calls == [
        (delivery.keys.for_delivery(device, 1), {"kind": "test"}, 284)
    ]
    delivery.is_latest.assert_not_awaited()
    row, [attempt], current = await history(database, row_id)
    assert (row.state, attempt.outcome, attempt.status) == ("accepted", "accepted", 201)
    assert attempt.started_at == current.last_accepted_at == delivery.now()
    assert current.last_failed_at is None


@pytest.mark.parametrize("age", [TEST_TTL, TEST_TTL - timedelta(microseconds=999999)])
async def test_no_rounding_past_expiry(database, monkeypatch, age):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    delivery.now.return_value += age
    assert await delivery.run_once()
    assert not delivery.transport.calls
    row, _, device = await history(database, row_id)
    assert row.state == "expired" and device.enabled


@pytest.fixture
async def before_report_storage(settings_env):
    # SI-04B owns the real report/schedule integration. Isolate this predicate
    # test to 0012, the last schema that allows synthetic report IDs.
    settings = Settings(_env_file=None)
    assert settings.database_url == settings_env["DATABASE_URL"]
    command.upgrade(alembic_config(settings.database_url), "0012")
    database = create_database(settings)
    try:
        yield database
    finally:
        await database.dispose()


@pytest.mark.parametrize("answer", [True, False, None, "error"])
async def test_dispatch_requires_explicit_latest_slot(
    before_report_storage, monkeypatch, answer
):
    database = before_report_storage
    report_id = new_id()
    delivery, _, row_id = await setup_worker(database, monkeypatch, report_id)
    delivery.now.return_value = NOW + REPORT_TTL - timedelta(seconds=45)

    async def latest(session, owner, revision, due_at, checked_at):
        assert session.in_transaction()
        assert (owner, revision, due_at, checked_at) == (
            "a",
            report_id,
            NOW,
            delivery.now(),
        )
        if answer == "error":
            raise RuntimeError("schedule unavailable")
        return answer

    delivery.is_latest = latest
    if answer == "error":
        with pytest.raises(RuntimeError, match="schedule unavailable"):
            await delivery.run_once()
        row, [attempt], _ = await history(database, row_id)
        assert row.state == "running" and row.sending_at is attempt.outcome is None
        assert not delivery.transport.calls
    else:
        assert await delivery.run_once()
        row, [attempt], _ = await history(database, row_id)
        if answer is True:
            assert row.state == attempt.outcome == "accepted"
            assert delivery.transport.calls[0][1:] == (
                {"kind": "report", "report_id": report_id},
                45,
            )
        else:
            assert row.state == attempt.outcome == "suppressed"
            assert not delivery.transport.calls


@pytest.mark.parametrize("status", [404, 410])
async def test_retire_matching_version_and_suppress_remaining_jobs(
    database, monkeypatch, status
):
    delivery, device, row_id = await setup_worker(database, monkeypatch)
    async with database.session_factory.begin() as session:
        later = await queue(session, device, NOW + timedelta(minutes=1))
    delivery.transport.results.append(SendResult("expired", status))
    assert await delivery.run_once()
    row, [attempt], current = await history(database, row_id)
    assert row.state == attempt.outcome == current.status == "expired"
    assert attempt.status == status
    assert current.registration_version == 2 and current.last_failed_at == NOW
    assert not current.enabled
    assert (await history(database, later))[0].state == "suppressed"


@pytest.mark.parametrize(
    "status, outcome",
    [(400, "permanent"), (401, "configuration"), (403, "configuration")],
)
async def test_terminal_provider_failure(database, monkeypatch, status, outcome):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    delivery.transport.results.append(SendResult("permanent", status))
    assert await delivery.run_once()
    row, [attempt], device = await history(database, row_id)
    assert (row.state, attempt.outcome, attempt.status) == ("failed", outcome, status)
    assert device.enabled and device.last_failed_at == NOW


async def test_credentials_fail_closed(database, monkeypatch):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    delivery.keys = DeviceKeys(os.urandom(32), 1, 1)
    assert await delivery.run_once()
    row, [attempt], _ = await history(database, row_id)
    assert (row.state, attempt.outcome) == ("failed", "configuration")
    assert not delivery.transport.calls


async def test_transport_exception_does_not_leak_or_retry(
    database, monkeypatch, caplog
):
    delivery, device, row_id = await setup_worker(database, monkeypatch)
    secret = delivery.keys.for_delivery(device, 1).endpoint
    delivery.transport.send = Mock(side_effect=OSError(secret))
    assert await delivery.run_once()
    assert not await delivery.run_once()
    row, [attempt], current = await history(database, row_id)
    assert row.state == attempt.outcome == "unknown"
    assert attempt.status is current.last_accepted_at is current.last_failed_at is None
    assert secret not in caplog.text


def offline_sender(monkeypatch, resolve):
    identity = VapidIdentity(
        ec.generate_private_key(ec.SECP256R1()), "mailto:test@example.org", 1
    )
    sender = WebPushTransport(identity, lambda: NOW)
    # Fail closed even if the deadline check regresses. No actual provider socket.
    connection = Mock(side_effect=AssertionError("late provider connection"))
    monkeypatch.setattr(transport, "HTTPSConnection", connection)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return sender, connection


async def test_executor_queue_and_dns_share_one_deadline(database, monkeypatch):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    clock = Mock(return_value=0)
    monkeypatch.setattr(worker, "monotonic", clock)
    monkeypatch.setattr(transport, "monotonic", clock)
    to_thread = asyncio.to_thread

    async def queued(submit):
        clock.return_value = 10
        return await to_thread(submit)

    def resolve(*args, **kwargs):
        clock.return_value = 16  # 6s into DNS, 16s after the worker started.
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]

    monkeypatch.setattr(asyncio, "to_thread", queued)
    delivery.transport, connection = offline_sender(monkeypatch, resolve)
    assert await delivery.run_once()
    assert clock.return_value == 16
    connection.assert_not_called()
    assert transport.send_budget.get() is None
    row, [attempt], _ = await history(database, row_id)
    assert row.state == attempt.outcome == "unknown"


@pytest.mark.parametrize("cancel", [True, False])
async def test_slow_dns_never_submits_after_timeout_or_shutdown(
    database, monkeypatch, cancel
):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    loop = asyncio.get_running_loop()
    started, done = asyncio.Event(), asyncio.Event()
    release = threading.Event()

    def resolve(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        release.wait(4)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]

    sender, connection = offline_sender(monkeypatch, resolve)
    send = sender.send

    def observed(*args):
        try:
            return send(*args)
        finally:
            loop.call_soon_threadsafe(done.set)

    sender.send = observed
    delivery.transport = sender
    if not cancel:
        monkeypatch.setattr(worker, "PROVIDER_TIMEOUT_SECONDS", 0.2)
    task = asyncio.create_task(delivery.run_once())
    try:
        await asyncio.wait_for(started.wait(), 2)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await asyncio.wait_for(task, 2)
        assert not done.is_set()
    finally:
        release.set()
        await asyncio.wait_for(done.wait(), 2)
    connection.assert_not_called()
    delivery.now.return_value += worker.LEASE
    assert await delivery.run_once() is cancel
    row, [attempt], _ = await history(database, row_id)
    assert row.state == attempt.outcome == "unknown"


@pytest.mark.parametrize("ttl", [8, 0])
async def test_provider_ttl_rechecked_after_handshake(database, monkeypatch, ttl):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    delivery.now.return_value = NOW + TEST_TTL - timedelta(seconds=12)
    # Exercise the actual WebPushTransport through a fully offline wire.
    dns = Mock(
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]
    )
    sender, _ = offline_sender(monkeypatch, dns)
    delivery.transport = sender
    connection = MagicMock()
    tls = MagicMock()
    tls.makefile.return_value = BytesIO(b"HTTP/1.1 201 Created\r\n\r\n")

    def handshake(*args, **kwargs):
        delivery.now.return_value = NOW + TEST_TTL - timedelta(seconds=ttl)
        return tls

    context = Mock()
    context.wrap_socket.side_effect = handshake
    monkeypatch.setattr(transport, "ssl", Mock(SSLContext=Mock(return_value=context)))
    monkeypatch.setattr(transport, "socket", MagicMock(getaddrinfo=socket.getaddrinfo))
    monkeypatch.setattr(transport, "HTTPSConnection", Mock(return_value=connection))
    assert await delivery.run_once()
    context.wrap_socket.assert_called_once()
    row, _, _ = await history(database, row_id)
    if ttl:
        assert connection.request.call_args.args[3]["TTL"] == str(ttl)
        assert row.state == "accepted"
    else:
        connection.request.assert_not_called()
        assert row.state == "expired"


async def test_pre_send_crashes_also_exhaust_attempt_budget(
    before_report_storage, monkeypatch
):
    database = before_report_storage
    delivery, _, row_id = await setup_worker(database, monkeypatch, new_id())
    delivery._deliver = AsyncMock()
    for _ in range(5):
        assert await delivery.run_once()
        delivery.now.return_value += worker.LEASE
    assert await delivery.run_once()
    assert not await delivery.run_once()
    row, attempts, _ = await history(database, row_id)
    assert row.state == "failed" and len(attempts) == 5
    assert all(a.outcome == "abandoned" for a in attempts)
    assert not delivery.transport.calls


async def test_newer_slot_suppresses_a_report_retry(before_report_storage, monkeypatch):
    database = before_report_storage
    delivery, _, row_id = await setup_worker(database, monkeypatch, new_id())
    delivery.transport.results.append(SendResult("transient", 503))
    assert await delivery.run_once()
    row, _, _ = await history(database, row_id)
    assert row.state == "retry"
    delivery.now.return_value = row.next_at
    delivery.is_latest.return_value = False
    assert await delivery.run_once()
    row, attempts, _ = await history(database, row_id)
    assert row.state == "suppressed"
    assert [a.outcome for a in attempts] == ["transient", "suppressed"]
    assert len(delivery.transport.calls) == 1
