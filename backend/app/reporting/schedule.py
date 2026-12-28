"""Subscription report slots and windows in the reporting calendar."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from itertools import islice
from zoneinfo import ZoneInfo

from .domain import Clock, Period, utc_datetime

REPORT_TIMEZONE = ZoneInfo("America/New_York")
REPORT_TIME = time(8)
CATCHUP_BATCH_SIZE = 24
NOTIFICATION_LIFETIME = timedelta(hours=24)


class ScheduleMode(StrEnum):
    MONTHLY = "monthly"
    TWICE_MONTHLY = "twice_monthly"


def _validate_version(version: int) -> None:
    if type(version) is not int or version < 0:
        raise ValueError("schedule version must be a nonnegative integer")


@dataclass(frozen=True, slots=True)
class Schedule:
    """One version, effective in (effective_at, effective_until].

    Activation starts progress at effective_at. A change at effective_until
    leaves any slot due at that instant with this version.
    """

    effective_at: datetime
    mode: ScheduleMode = ScheduleMode.TWICE_MONTHLY
    version: int = 1
    scanned_through: datetime | None = None
    effective_until: datetime | None = None

    def __post_init__(self) -> None:
        _validate_version(self.version)
        object.__setattr__(self, "mode", ScheduleMode(self.mode))
        object.__setattr__(self, "effective_at", utc_datetime(self.effective_at))
        if self.scanned_through is not None:
            object.__setattr__(
                self, "scanned_through", utc_datetime(self.scanned_through)
            )
        if self.effective_until is not None:
            end = utc_datetime(self.effective_until)
            if end < self.effective_at:
                raise ValueError("schedule version ends before it takes effect")
            object.__setattr__(self, "effective_until", end)


@dataclass(frozen=True, slots=True)
class Slot:
    local_date: date
    due_at: datetime
    schedule_version: int

    def __post_init__(self) -> None:
        _validate_version(self.schedule_version)
        if not isinstance(self.local_date, date) or isinstance(
            self.local_date, datetime
        ):
            raise TypeError("expected a civil date for the slot")
        if self.local_date.day not in (1, 15):
            raise ValueError("a slot must fall on the first or fifteenth")
        due_at = utc_datetime(self.due_at)
        if due_at != _slot_instant(self.local_date):
            raise ValueError("slot due instant must match its reporting date")
        object.__setattr__(self, "due_at", due_at)


def _slot_instant(local_date: date) -> datetime:
    return datetime.combine(local_date, REPORT_TIME, REPORT_TIMEZONE).astimezone(UTC)


def _month_start(day: date, offset: int) -> date:
    year, month_index = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month_index + 1, 1)


def _slots(schedule: Schedule, after: datetime, through: datetime) -> Iterator[Slot]:
    after = max(after, schedule.effective_at)
    if schedule.effective_until is not None:
        through = min(through, schedule.effective_until)
    if after >= through:
        return

    month = after.astimezone(REPORT_TIMEZONE).date().replace(day=1)
    last_month = through.astimezone(REPORT_TIMEZONE).date().replace(day=1)
    days = (1,) if schedule.mode == ScheduleMode.MONTHLY else (1, 15)
    while True:
        for day in days:
            local_date = month.replace(day=day)
            due_at = _slot_instant(local_date)
            if after < due_at <= through:
                yield Slot(local_date, due_at, schedule.version)
        if month == last_month:
            break
        month = _month_start(month, 1)


def due(
    schedule: Schedule, through_utc: datetime, *, limit: int | None = None
) -> tuple[Slot, ...]:
    """Return due slots in ascending order after the saved scan progress.

    Pass CATCHUP_BATCH_SIZE for one bounded catch-up batch. Advance the durable
    cursor through the last returned due_at in the transaction recording the batch.
    """
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("slot limit must be a positive integer")
    through = utc_datetime(through_utc)
    after = schedule.scanned_through or schedule.effective_at
    return tuple(islice(_slots(schedule, after, through), limit))


def periods(slot: Slot) -> tuple[Period, Period]:
    """Return the actual and comparison windows for a scheduled report."""
    end = slot.local_date
    start = _month_start(end, -1 if end.day == 1 else 0)
    comparison_start = _month_start(start, -1)
    comparison_end = start if end.day == 1 else comparison_start.replace(day=15)
    return Period(start, end), Period(comparison_start, comparison_end)


def notification_slot(schedules: Iterable[Schedule], clock: Clock) -> Slot | None:
    """Return the latest due slot still inside its notification lifetime.

    Pass the owner's effective schedule versions, including any predecessor
    that ended in the last 24 hours. Scan progress and run status are independent
    of the slot's eligibility by time.
    """
    now = utc_datetime(clock.now())
    cutoff = now - NOTIFICATION_LIFETIME
    return max(
        (slot for schedule in schedules for slot in _slots(schedule, cutoff, now)),
        key=lambda slot: slot.due_at,
        default=None,
    )
