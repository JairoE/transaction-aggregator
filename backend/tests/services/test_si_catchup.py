from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.reporting.schedule import (
    CATCHUP_BATCH_SIZE,
    Schedule,
    Slot,
    due,
    notification_slot,
)

FIRST = datetime(2026, 3, 1, 13, tzinfo=UTC)
FIFTEENTH = datetime(2026, 3, 15, 12, tzinfo=UTC)
APRIL = datetime(2026, 4, 1, 12, tzinfo=UTC)
NEW_YORK = ZoneInfo("America/New_York")


@dataclass
class FixedClock:
    instant: datetime

    def now(self) -> datetime:
        return self.instant


def test_activation_excludes_slots_at_or_before_the_initial_scan_progress():
    instant_before = FIRST - timedelta(microseconds=1)
    instant_after = FIRST + timedelta(microseconds=1)

    assert due(Schedule(instant_before), FIRST) == (Slot(date(2026, 3, 1), FIRST, 1),)
    assert due(Schedule(FIRST), FIRST) == ()
    assert due(Schedule(instant_after), instant_after) == ()
    assert due(Schedule(FIRST), FIFTEENTH) == (Slot(date(2026, 3, 15), FIFTEENTH, 1),)


@pytest.mark.parametrize(
    ("old_mode", "new_mode", "change", "old_days", "new_days"),
    [
        ("twice_monthly", "monthly", FIFTEENTH, (1, 15), ()),
        ("monthly", "twice_monthly", FIFTEENTH, (1,), ()),
        ("monthly", "twice_monthly", FIRST, (1,), (15,)),
        (
            "monthly",
            "twice_monthly",
            FIFTEENTH - timedelta(microseconds=1),
            (1,),
            (15,),
        ),
    ],
)
def test_due_instant_change_transfers_only_future_work(
    old_mode, new_mode, change, old_days, new_days
):
    local_change = change.astimezone(NEW_YORK)
    previous = Schedule(
        datetime(2026, 2, 16, tzinfo=UTC), old_mode, 3, effective_until=local_change
    )
    current = Schedule(local_change, new_mode, 4, scanned_through=local_change)
    cutoff = APRIL + timedelta(hours=1)
    expected_march = {1: FIRST, 15: FIFTEENTH}

    assert due(previous, cutoff) == tuple(
        Slot(date(2026, 3, day), expected_march[day], 3) for day in old_days
    )
    new_march_slots = tuple(
        Slot(date(2026, 3, day), expected_march[day], 4) for day in new_days
    )
    assert due(current, cutoff) == new_march_slots + (Slot(date(2026, 4, 1), APRIL, 4),)


def test_versions_leave_gap_slots_inert():
    older = Schedule(datetime(2026, 2, 16, tzinfo=UTC), effective_until=FIRST)
    newer = Schedule(APRIL, version=2)
    cutoff = datetime(2026, 4, 15, 12, tzinfo=UTC)

    assert due(older, cutoff) == (Slot(date(2026, 3, 1), FIRST, 1),)
    assert due(newer, cutoff) == (Slot(date(2026, 4, 15), cutoff, 2),)
    assert notification_slot((older, newer), FixedClock(FIFTEENTH)) is None


def test_catchup_resumes_in_ascending_batches_without_losing_or_repeating_slots():
    schedule = Schedule(datetime(2024, 1, 1, tzinfo=UTC), version=5)
    cutoff = datetime(2026, 2, 16, tzinfo=UTC)
    cursor = schedule
    batches = []
    while batch := due(cursor, cutoff, limit=CATCHUP_BATCH_SIZE):
        assert batch == due(cursor, cutoff, limit=CATCHUP_BATCH_SIZE)
        batches.append(batch)
        cursor = replace(cursor, scanned_through=batch[-1].due_at.astimezone(NEW_YORK))

    accumulated = tuple(slot for batch in batches for slot in batch)
    expected_dates = tuple(
        date(year, month, day)
        for year, month_count in ((2024, 12), (2025, 12), (2026, 2))
        for month in range(1, month_count + 1)
        for day in (1, 15)
    )
    assert [len(batch) for batch in batches] == [24, 24, 4]
    assert accumulated == due(schedule, cutoff)
    assert tuple(slot.local_date for slot in accumulated) == expected_dates
    assert all(slot.schedule_version == 5 for slot in accumulated)
    assert due(cursor, cursor.scanned_through) == ()


def test_bounded_catchup_finishes_the_old_version_through_the_change_instant():
    change = datetime(2025, 3, 1, 13, tzinfo=UTC)
    old = Schedule(datetime(2024, 1, 1, tzinfo=UTC), effective_until=change)
    new = Schedule(change, mode="monthly", version=2)
    through = datetime(2025, 4, 2, tzinfo=UTC)

    first_batch = due(old, through, limit=CATCHUP_BATCH_SIZE)
    cursor = replace(old, scanned_through=first_batch[-1].due_at)
    old_tail = due(cursor, through, limit=CATCHUP_BATCH_SIZE)

    assert len(first_batch) == CATCHUP_BATCH_SIZE
    assert tuple(slot.local_date for slot in old_tail) == (
        date(2025, 1, 1),
        date(2025, 1, 15),
        date(2025, 2, 1),
        date(2025, 2, 15),
        date(2025, 3, 1),
    )
    assert old_tail[-1] == Slot(date(2025, 3, 1), change, 1)
    assert (
        due(replace(old, scanned_through=change), through, limit=CATCHUP_BATCH_SIZE)
        == ()
    )
    assert due(new, through, limit=CATCHUP_BATCH_SIZE) == (
        Slot(date(2025, 4, 1), datetime(2025, 4, 1, 12, tzinfo=UTC), 2),
    )


def test_notification_uses_latest_due_slot_even_if_catchup_has_only_scanned_old_work():
    all_due = Schedule(datetime(2024, 1, 1, tzinfo=UTC))
    now = APRIL + timedelta(hours=2)
    first_batch = due(all_due, now, limit=CATCHUP_BATCH_SIZE)
    progressed = replace(all_due, scanned_through=first_batch[-1].due_at)
    latest = Slot(date(2026, 4, 1), APRIL, 1)

    assert notification_slot((progressed,), FixedClock(now)) == latest
    committed = replace(progressed, scanned_through=latest.due_at)
    assert not due(committed, now)
    assert notification_slot((committed,), FixedClock(now)) == latest


def test_notification_lifetime_ends_at_exactly_24_elapsed_hours_after_due():
    schedule = Schedule(datetime(2026, 2, 16, tzinfo=UTC))
    expires_at = FIFTEENTH + timedelta(hours=24)
    slot = Slot(date(2026, 3, 15), FIFTEENTH, 1)

    assert notification_slot((schedule,), FixedClock(FIFTEENTH)) == slot
    just_before = (expires_at - timedelta(microseconds=1)).astimezone(NEW_YORK)
    assert notification_slot((schedule,), FixedClock(just_before)) == slot
    assert notification_slot((schedule,), FixedClock(expires_at)) is None
    assert (
        notification_slot((schedule,), FixedClock(expires_at + timedelta(days=1)))
        is None
    )


def test_notification_keeps_fresh_due_work_from_prior_version_without_reviving_it():
    previous = Schedule(datetime(2026, 2, 16, tzinfo=UTC), effective_until=FIFTEENTH)
    current = Schedule(FIFTEENTH, mode="monthly", version=2)
    schedules = (current, previous)

    assert notification_slot(schedules, FixedClock(FIFTEENTH)) == Slot(
        date(2026, 3, 15), FIFTEENTH, 1
    )
    assert (
        notification_slot(schedules, FixedClock(FIFTEENTH + timedelta(days=1))) is None
    )
    assert notification_slot(schedules, FixedClock(APRIL)) == Slot(
        date(2026, 4, 1), APRIL, 2
    )
