from datetime import timedelta
from unittest.mock import Mock

import pytest

from app.push.outbox import REPORT_TTL
from app.push.retry import retry_at
from app.push.transport import SendResult
from tests.services.test_push_devices import NOW
from tests.services.test_push_worker import history, setup_worker


@pytest.mark.parametrize("number, upper", [(1, 60), (2, 120), (3, 240), (4, 480)])
def test_jitter_windows_and_long_provider_minimum(number, upper):
    jitter = Mock(return_value=upper)
    expiry = NOW + REPORT_TTL
    assert retry_at(number, NOW, expiry, None, jitter) == NOW + timedelta(seconds=upper)
    jitter.assert_called_once_with(30, upper)
    assert retry_at(number, NOW, expiry, 3600, jitter) == NOW + timedelta(hours=1)


def test_exhaustion_and_expiry_leave_no_unusable_retry():
    expiry = NOW + timedelta(seconds=90)
    assert retry_at(5, NOW, expiry, None, min) is None
    assert retry_at(1, NOW, expiry, 89, min) == expiry - timedelta(seconds=1)
    assert retry_at(1, NOW, expiry, 90, min) is None
    assert retry_at(1, NOW, expiry, 86400, min) is None


async def test_rate_limit_survives_restart_and_delays_until_exact_boundary(
    database, monkeypatch
):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    delivery.transport.results.append(SendResult("transient", 429, 95))
    assert await delivery.run_once()
    row, [attempt], current = await history(database, row_id)
    assert row.state == "retry" and row.next_at == NOW + timedelta(seconds=95)
    assert attempt.outcome == "transient" and attempt.status == 429
    assert current.last_failed_at == NOW
    await database.dispose()
    delivery.now.return_value = row.next_at - timedelta(microseconds=1)
    assert not await delivery.run_once()
    delivery.now.return_value = row.next_at
    assert await delivery.run_once()
    row, attempts, current = await history(database, row_id)
    assert row.state == "accepted"
    assert current.last_accepted_at == attempts[1].started_at == delivery.now()
    assert [ttl for _, _, ttl in delivery.transport.calls] == [300, 205]


async def test_exhaust_five_definite_failures(database, monkeypatch):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    statuses = [None, 500, 429, 503, 502]
    delivery.transport.results.extend(SendResult("transient", s) for s in statuses)
    for i in range(5):
        delivery.now.return_value = NOW + timedelta(seconds=i * 30)
        assert await delivery.run_once()
        assert not await delivery.run_once()
    row, attempts, current = await history(database, row_id)
    assert row.state == "failed" and len(delivery.transport.calls) == 5
    assert [a.number for a in attempts] == [1, 2, 3, 4, 5]
    assert len({a.claim_token for a in attempts}) == 5
    assert [a.status for a in attempts] == statuses
    assert all(a.outcome == "transient" for a in attempts)
    assert current.enabled and current.last_failed_at == delivery.now()


async def test_retry_after_past_expiry_retires_only_event(database, monkeypatch):
    delivery, _, row_id = await setup_worker(database, monkeypatch)
    delivery.transport.results.append(SendResult("transient", 503, 301))
    assert await delivery.run_once()
    row, [attempt], device = await history(database, row_id)
    assert row.state == "expired" and device.enabled
    assert attempt.outcome == "transient"
    delivery.now.return_value += timedelta(hours=1)
    assert not await delivery.run_once()
