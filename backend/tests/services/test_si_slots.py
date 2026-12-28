from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.reporting.schedule import Schedule, ScheduleMode, Slot, due

NEW_YORK = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("mode", "expected_days"),
    [("monthly", (1,)), ("twice_monthly", (1, 15))],
)
def test_schedule_modes_use_the_new_york_calendar(mode, expected_days):
    schedule = Schedule(datetime(2028, 1, 31, 23, tzinfo=NEW_YORK), mode, version=7)

    slots = due(schedule, datetime(2028, 2, 29, 23, tzinfo=NEW_YORK))

    assert slots == tuple(
        Slot(date(2028, 2, day), datetime(2028, 2, day, 13, tzinfo=UTC), 7)
        for day in expected_days
    )
    assert schedule.mode is ScheduleMode(mode)
    assert schedule.effective_at == datetime(2028, 2, 1, 4, tzinfo=UTC)
    assert all(slot.due_at.tzinfo is UTC for slot in slots)


@pytest.mark.parametrize(
    ("start", "end", "expected_due_times"),
    [
        (
            datetime(2026, 3, 1, tzinfo=UTC),
            datetime(2026, 3, 15, 12, tzinfo=UTC),
            (
                datetime(2026, 3, 1, 13, tzinfo=UTC),
                datetime(2026, 3, 15, 12, tzinfo=UTC),
            ),
        ),
        (
            datetime(2026, 10, 15, tzinfo=UTC),
            datetime(2026, 11, 1, 13, tzinfo=UTC),
            (
                datetime(2026, 10, 15, 12, tzinfo=UTC),
                datetime(2026, 11, 1, 13, tzinfo=UTC),
            ),
        ),
    ],
)
def test_default_schedule_keeps_eight_am_through_dst(start, end, expected_due_times):
    schedule = Schedule(start)

    slots = due(schedule, end)

    assert schedule.mode is ScheduleMode.TWICE_MONTHLY
    assert tuple(slot.due_at for slot in slots) == expected_due_times
    assert all(slot.due_at.astimezone(NEW_YORK).hour == 8 for slot in slots)
    assert all(
        slot.local_date == slot.due_at.astimezone(NEW_YORK).date() for slot in slots
    )


def test_due_boundary_accepts_equivalent_aware_instants():
    schedule = Schedule(datetime(2026, 3, 2, tzinfo=UTC))
    due_local = datetime(2026, 3, 15, 8, tzinfo=NEW_YORK)

    assert due(schedule, due_local - timedelta(microseconds=1)) == ()
    assert due(schedule, due_local) == (
        Slot(date(2026, 3, 15), datetime(2026, 3, 15, 12, tzinfo=UTC), 1),
    )


@pytest.mark.parametrize(
    "field", ["effective_at", "effective_until", "scanned_through"]
)
def test_schedule_rejects_naive_boundaries(field):
    values = {"effective_at": datetime(2026, 1, 1, tzinfo=UTC)}
    values[field] = datetime(2026, 1, 2)

    with pytest.raises(ValueError, match="timezone-aware"):
        Schedule(**values)


def test_due_rejects_naive_cutoff():
    schedule = Schedule(datetime(2026, 1, 1, tzinfo=UTC))

    with pytest.raises(ValueError, match="timezone-aware"):
        due(schedule, datetime(2026, 2, 1))


def test_slot_rejects_an_instant_inconsistent_with_its_local_date():
    with pytest.raises(ValueError, match="must match its reporting date"):
        Slot(date(2026, 3, 15), datetime(2026, 3, 15, 13, tzinfo=UTC), 1)
