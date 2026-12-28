"""Offline synthetic archive, schedule and publish transaction checks."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.models import BankConnection, new_id
from app.reporting.domain import Change, Money, Period, Reason, Snapshot, SourceHealth
from app.reporting.models import Report, Request, Run, Schedule
from app.reporting.schedule import ScheduleMode, periods
from app.reporting.store import (
    Conflict,
    Manual,
    NotFound,
    Prepared,
    Revision,
    Scheduled,
    baseline,
    change_schedule,
    current_schedule,
    ensure_schedule,
    materialize,
    persist,
    replay,
)
from app.subscriptions.models import State
from tests.services.test_push_devices import setup_owners
from tests.services.test_reporting_domain import snapshot as snapshot_fixture  # noqa: F401

DUE = datetime(2026, 9, 1, 12, tzinfo=UTC)
NOW = DUE + timedelta(seconds=1)
WINDOWS = (
    Period(date(2026, 9, 1), date(2026, 9, 2)),
    Period(date(2026, 8, 1), date(2026, 8, 2)),
)


def prepare(
    owner="a", now=NOW, windows=WINDOWS, previous=None, fence=(0, 0), **overrides
):
    period, comparison = windows
    data = Snapshot(
        schema_version=1,
        algorithm_version="v1",
        config_version="v2",
        as_of=period.end_exclusive - timedelta(days=1),
        knowledge_at=now,
        generation=fence[0],
        decision_version=fence[1],
        period=period,
        comparison=comparison,
        previous_report_id=previous,
        active_count=0,
        confirmed_count=0,
        candidate_count=0,
        totals=(),
        renewals=(),
        changes=(),
        items=(),
        sources=(),
        warnings=("no_history",),
        partial=True,
    )
    return Prepared(owner, replace(data, **overrides).to_json_dict(), fence, now)


async def record_slot(session, due_at=DUE, owner="a"):
    """A genuine slot and first revision for synthetic outbox records."""
    await ensure_schedule(session, owner, due_at - timedelta(seconds=1))
    slots = await materialize(session, owner, due_at)
    slot = slots[-1]
    assert slot.due_at == due_at
    previous = await baseline(session, owner, slot.local_date, due_at)
    data = prepare(owner, due_at, periods(slot), previous.id if previous else None)
    report = await persist(session, owner, data, Scheduled(slot.local_date))
    run = await session.scalar(
        select(Run).where(Run.owner_id == owner, Run.local_date == slot.local_date)
    )
    run.status, run.report_id, run.attempts = "succeeded", report.id, 1
    await session.flush()
    return report


def test_validate_domain_snapshot_and_detach(snapshot_fixture):  # noqa: F811
    snapshot = snapshot_fixture
    payload = snapshot.to_json_dict()
    prepared = Prepared("a", payload, (9, 2), snapshot.knowledge_at)
    payload["items"].clear()
    assert prepared.data.to_json_dict() == snapshot.to_json_dict()
    assert "Synthetic Plan" not in repr(prepared)
    for update in (
        {"active_count": True},
        {"schema_version": 2},
        {"arbitrary": "text"},
        {"upcoming_count": 3},
        {"decision_version": 1},
        {"totals": [{"currency": "USD"}]},
        {"algorithm_version": ""},
        {"warnings": [["extra"]]},
    ):
        with pytest.raises(ValueError):
            Prepared(
                "a", snapshot.to_json_dict() | update, (9, 2), snapshot.knowledge_at
            )
    for key, value in (
        ("mask", "1234567890123456"),
        ("version", -1),
        ("included", 1),
        ("expected", {"currency": "USD", "cents": False}),
        ("descriptor", "raw"),
    ):
        payload = snapshot.to_json_dict()
        payload["items"][0][key] = value
        with pytest.raises(ValueError):
            Prepared("a", payload, (9, 2), snapshot.knowledge_at)


async def test_typed_values_and_opaque_ids_round_trip(database, snapshot_fixture):  # noqa: F811
    await setup_owners(database)
    opaque = "12345678-1234-4567-8901-123456789012"
    instant = NOW.replace(microsecond=999999)
    money = Money("USD", 1234567890123456)
    reason = Reason(
        "observed",
        (
            ("mask", "0042"),
            ("values", (money, DUE.date(), False, None, -5, "Plan 123456 É 7890123")),
        ),
    )
    item = replace(
        snapshot_fixture.items[0],
        name="Plan 123456 A 7890123",
        stream_id=opaque,
        duplicate_ids=(opaque,),
        reasons=(reason,),
    )
    prepared = prepare(
        now=instant,
        items=(item,),
        changes=(Change("card_change", opaque, opaque, "0042", "•••• 1234"),),
        sources=(SourceHealth(opaque, "Sample", instant, "ready", "none"),),
    )
    async with database.session_factory.begin() as session:
        session.add(
            BankConnection(
                owner_id="a",
                id=opaque,
                bank_slug="synthetic",
                institution_id="bank",
                institution_name="Sample",
                plaid_environment="sandbox",
                last_successful_sync_at=instant,
            )
        )
        report = await persist(session, "a", prepared, Manual(new_id()))
    await database.dispose()
    async with database.session() as session:
        saved = await session.get(Report, ("a", report.id))
        assert saved.generated_at == saved.knowledge_at == instant
        assert saved.snapshot == prepared.data.to_json_dict()
        assert saved.snapshot["sources"][0]["cache_as_of"].endswith(".999999Z")


async def test_revision_cannot_predate_prior_commit(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        first = await persist(session, "a", prepare(), Manual(new_id()))
        identity = Revision(new_id(), first.id)
        with pytest.raises(Conflict):
            await persist(
                session, "a", prepare(now=NOW - timedelta(microseconds=1)), identity
            )
        same = await persist(session, "a", prepare(), identity)
        assert same.generated_at == first.generated_at


async def test_schedule_cas_and_restart(database):
    await setup_owners(database)
    activation = DUE.replace(year=2024)
    async with database.session_factory.begin() as session:
        first = await ensure_schedule(session, "a", activation)
        assert first.scanned_through == activation
        assert await ensure_schedule(session, "a", NOW) == first
        assert await materialize(session, "a", activation) == ()
        slots = await materialize(session, "a", NOW)
        assert len(slots) == 24 and slots[0].local_date == date(2024, 9, 15)
    await database.dispose()
    async with database.session() as session:
        assert (await current_schedule(session, "a")).scanned_through == slots[
            -1
        ].due_at
        assert len(await materialize(session, "a", NOW)) == 24
        await session.rollback()

    async def scan():
        async with database.session_factory.begin() as session:
            return len(await materialize(session, "a", NOW))

    assert sorted(await asyncio.gather(scan(), scan())) == [0, 24]

    async def change():
        try:
            async with database.session_factory.begin() as session:
                return await change_schedule(session, "a", 1, ScheduleMode.MONTHLY, DUE)
        except Conflict:
            return None

    results = await asyncio.gather(change(), change())
    assert results.count(None) == 1
    async with database.session_factory.begin() as session:
        assert (await current_schedule(session, "a")).version == 2
        assert await session.scalar(select(func.count()).select_from(Run)) == 48
        assert (
            await session.scalar(select(Run.schedule_version).where(Run.due_at == DUE))
            == 1
        )
        assert (
            await session.scalar(
                select(Schedule.effective_until).where(Schedule.version == 1)
            )
            == DUE
        )
        assert await materialize(session, "a", DUE.replace(day=15)) == ()
        (slot,) = await materialize(session, "a", DUE.replace(month=10))
        assert slot.schedule_version == 2


async def test_change_catches_up_before_closing_old_version(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        await ensure_schedule(session, "a", DUE.replace(year=2025))
        cutover = DUE.replace(day=15)
        await change_schedule(session, "a", 1, ScheduleMode.MONTHLY, cutover)
        rows = list(await session.scalars(select(Run).order_by(Run.due_at)))
        assert len(rows) == 25 and rows[-1].due_at == cutover
        assert all(r.schedule_version == 1 and r.status == "queued" for r in rows)
        assert await materialize(session, "a", cutover) == ()


async def test_atomic_replay_and_revision_competition(database):
    await setup_owners(database)
    original = Manual(new_id())

    async def publish(identity):
        try:
            async with database.session_factory.begin() as session:
                return await persist(session, "a", prepare(), identity)
        except Conflict:
            return None

    first, again = await asyncio.gather(publish(original), publish(original))
    assert first.id == again.id and first.revision == 1
    assert first.logical_key == "manual/" + original.request_id
    commands = [Revision(new_id(), first.id) for _ in range(2)]
    results = await asyncio.gather(*map(publish, commands))
    assert results.count(None) == 1
    index = 1 - results.index(None)
    revision = results[index]
    assert revision.revision == 2 and revision.prior_revision_id == first.id
    await database.dispose()
    async with database.session_factory.begin() as session:
        session.add(State(owner_id="a", generation=2, decision_version=1))
        assert (
            await persist(session, "a", prepare(), commands[index])
        ).id == revision.id
        assert (await persist(session, "a", prepare(), original)).id == first.id
        assert await replay(session, "b", original) is None
        with pytest.raises(Conflict):
            await persist(session, "a", prepare(), Manual(commands[index].request_id))
        with pytest.raises(Conflict):
            await persist(
                session,
                "a",
                prepare(),
                Revision(commands[index].request_id, revision.id),
            )
        with pytest.raises(NotFound):
            await persist(session, "b", prepare("b"), Revision(new_id(), first.id))
        with pytest.raises(NotFound):
            await persist(session, "b", prepare(), original)
        assert (await persist(session, "b", prepare("b"), original)).id != first.id
        assert await session.scalar(select(func.count()).select_from(Request)) == 3


async def test_publish_fences_and_frozen_windows(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        first = await persist(session, "a", prepare(), Manual(new_id()))
        session.add(State(owner_id="a", generation=3, decision_version=2))
        identity = Revision(new_id(), first.id)
        for fence in ((2, 2), (3, 1)):
            with pytest.raises(Conflict):
                await persist(session, "a", prepare(fence=fence), identity)
        with pytest.raises(Conflict):
            await persist(
                session,
                "a",
                prepare(
                    fence=(3, 2),
                    windows=(Period(date(2026, 9, 1), date(2026, 9, 3)), WINDOWS[1]),
                ),
                identity,
            )
        revised = prepare(
            now=NOW + timedelta(days=20), fence=(3, 2), algorithm_version="v3"
        )
        report = await persist(session, "a", revised, identity)
        assert report.snapshot == revised.data.to_json_dict()
        assert (
            report.generated_at == revised.generated_at
            and report.algorithm_version == "v3"
        )
        assert report.config_version == "v2"
        assert report.as_of == first.as_of and report.knowledge_at > first.knowledge_at
        first.snapshot["warnings"].clear()
        assert first.snapshot == prepare().data.to_json_dict()
        assert await session.scalar(select(func.count()).select_from(Report)) == 2


async def test_health_fence_checks_cache_time_clock_and_active_sources(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        connection = BankConnection(
            owner_id="a",
            id="bank",
            bank_slug="synthetic",
            institution_id="bank",
            institution_name="Test",
            plaid_environment="sandbox",
            last_successful_sync_at=DUE,
        )
        session.add(connection)
        health = SourceHealth("bank", "Test", DUE, "ready", "none")
        data = prepare(sources=(health,))
        identity = Manual(new_id())
        with pytest.raises(Conflict):
            await persist(session, "a", prepare(), identity)
        with pytest.raises(Conflict):
            await persist(
                session,
                "a",
                data,
                identity,
                clock=SimpleNamespace(now=lambda: NOW + timedelta(hours=4)),
            )
        connection.last_successful_sync_at = NOW
        with pytest.raises(Conflict):
            await persist(session, "a", data, identity)
        connection.last_successful_sync_at = DUE
        assert (
            await persist(session, "a", data, identity)
        ).snapshot == data.data.to_json_dict()


async def test_scheduled_revisions_and_baseline_fence(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        old = await record_slot(session, DUE.replace(month=8, day=15))
        first = await record_slot(session)
        assert first.previous_report_id == old.id
        assert await baseline(session, "a", None, DUE) == old
        assert await baseline(session, "a", None, NOW) == first
        old_data = prepare(
            windows=(
                Period(old.period_start, old.period_end),
                Period(old.comparison_start, old.comparison_end),
            )
        )
        updated = await persist(session, "a", old_data, Revision(new_id(), old.id))
        identity = Revision(new_id(), first.id)
        windows = (
            Period(first.period_start, first.period_end),
            Period(first.comparison_start, first.comparison_end),
        )
        with pytest.raises(Conflict):
            await persist(
                session, "a", prepare(windows=windows, previous=old.id), identity
            )
        revised = await persist(
            session, "a", prepare(windows=windows, previous=updated.id), identity
        )
        assert revised.previous_report_id == updated.id
        assert first.snapshot["previous_report_id"] == old.id
        assert await persist(session, "a", old_data, Scheduled(DUE.date())) == first
        assert await baseline(session, "b", None, NOW) is None
        with pytest.raises(Conflict):
            await persist(
                session, "b", prepare("b", previous=first.id), Manual(new_id())
            )


async def test_durable_run_execution_and_scheduled_replay(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        await ensure_schedule(session, "a", DUE - timedelta(seconds=1))
        (slot,) = await materialize(session, "a", DUE)
        run = await session.scalar(select(Run))
        run.status, run.attempts, run.claim_token = "running", 1, new_id()
        run.lease_until = NOW + timedelta(seconds=120)
    await database.dispose()
    async with database.session_factory.begin() as session:
        recovered = await session.get(Run, ("a", run.id))
        assert recovered.claim_token == run.claim_token
        assert recovered.lease_until == run.lease_until
        recovered.status, recovered.retry_at = "retry", NOW + timedelta(minutes=5)
        recovered.claim_token = recovered.lease_until = None
    await database.dispose()
    async with database.session_factory.begin() as session:
        retried = await session.get(Run, ("a", run.id))
        assert retried.status == "retry" and retried.attempts == 1
        assert retried.retry_at == NOW + timedelta(minutes=5)
        retried.status, retried.failure_code, retried.retry_at = (
            "failed",
            "invalid_input",
            None,
        )
    async with database.session_factory.begin() as session:
        failed = await session.get(Run, ("a", run.id))
        assert failed.failure_code == "invalid_input"
        failed.status, failed.attempts, failed.failure_code = "queued", 0, None

    async def publish():
        data = prepare(now=NOW + timedelta(minutes=10), windows=periods(slot))
        async with database.session_factory.begin() as session:
            result = await persist(session, "a", data, Scheduled(slot.local_date))
            current = await session.get(Run, ("a", run.id))
            if current.status == "queued":
                current.status, current.report_id, current.attempts = (
                    "succeeded",
                    result.id,
                    1,
                )
            return result.id

    assert len(set(await asyncio.gather(publish(), publish()))) == 1
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Report)) == 1
        assert await session.scalar(select(func.count()).select_from(Request)) == 0


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("offset", [0, 1])
async def test_baseline_race_uses_preparation_instant(database, scheduled, offset):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        old = await record_slot(session, DUE.replace(month=8, day=15))
        (slot,) = await materialize(session, "a", DUE)
        slot_date = slot.local_date if scheduled else None
        identity = Scheduled(slot_date) if scheduled else Manual(new_id())
        windows = periods(slot) if scheduled else WINDOWS
        assert await baseline(session, "a", slot_date, NOW) == old
        frozen = prepare(previous=old.id, windows=windows)

    # A competing writer revises the earlier slot between preparation and persist.
    async with database.session_factory.begin() as session:
        revised = await persist(
            session,
            "a",
            prepare(
                now=NOW + timedelta(microseconds=offset),
                windows=(
                    Period(old.period_start, old.period_end),
                    Period(old.comparison_start, old.comparison_end),
                ),
            ),
            Revision(new_id(), old.id),
        )

    async with database.session_factory.begin() as session:
        expected = old if offset else revised
        assert (await baseline(session, "a", slot_date, NOW)).id == expected.id
        updated = prepare(previous=revised.id, windows=windows)
        with pytest.raises(Conflict):
            await persist(session, "a", updated if offset else frozen, identity)
        report = await persist(session, "a", frozen if offset else updated, identity)
        assert report.previous_report_id == expected.id
