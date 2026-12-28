from datetime import UTC, date, datetime

import pytest

from app.reporting.domain import Period
from app.reporting.schedule import Schedule, due, periods


@pytest.mark.parametrize("year", [2027, 2028])
def test_first_reports_the_full_previous_month_including_any_leap_day(year):
    cutoff = datetime(year, 3, 1, 13, tzinfo=UTC)
    schedule = Schedule(datetime(year, 2, 16, tzinfo=UTC), mode="monthly")

    (slot,) = due(schedule, cutoff)
    actual, comparison = periods(slot)

    assert actual == Period(date(year, 2, 1), date(year, 3, 1))
    assert comparison == Period(date(year, 1, 1), date(year, 2, 1))
    assert (actual.end_exclusive - actual.start).days == (29 if year == 2028 else 28)
    assert slot.local_date not in actual


def test_first_of_january_compares_december_to_november():
    schedule = Schedule(datetime(2027, 12, 31, tzinfo=UTC))
    (slot,) = due(schedule, datetime(2028, 1, 1, 13, tzinfo=UTC))

    assert periods(slot) == (
        Period(date(2027, 12, 1), date(2028, 1, 1)),
        Period(date(2027, 11, 1), date(2027, 12, 1)),
    )


def test_fifteenth_compares_the_same_fourteen_days_of_adjacent_months():
    schedule = Schedule(datetime(2028, 2, 2, tzinfo=UTC))
    midmonth, following_first = due(schedule, datetime(2028, 3, 1, 13, tzinfo=UTC))

    midmonth_actual, midmonth_comparison = periods(midmonth)
    full_month_actual, _ = periods(following_first)

    assert midmonth_actual == Period(date(2028, 2, 1), date(2028, 2, 15))
    assert midmonth_comparison == Period(date(2028, 1, 1), date(2028, 1, 15))
    assert date(2028, 2, 14) in midmonth_actual
    assert date(2028, 2, 15) not in midmonth_actual
    assert midmonth_actual.start == full_month_actual.start
    assert date(2028, 2, 29) in full_month_actual
