"""Calendar fits for the six billing rhythms on synthetic posted evidence."""

from datetime import UTC, date, datetime, timedelta

import pytest

from app.reporting.domain import CurrencySource, Evidence, Frequency
from app.subscriptions.cadence import best_fit, slot_at


def posting(
    identifier: str,
    day: date,
    amount: int = 1200,
    card: str = "A",
    category: str | None = None,
) -> Evidence:
    return Evidence(
        identifier,
        card,
        "bank",
        day,
        amount,
        "USD",
        CurrencySource.EXPLICIT,
        "merchant",
        "Studio",
        "Studio",
        category,
        None,
        datetime(2025, 1, 1, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("frequency", "anchor", "expected"),
    [
        (Frequency.WEEKLY, date(2026, 1, 1), date(2026, 1, 15)),
        (Frequency.BIWEEKLY, date(2026, 1, 1), date(2026, 1, 29)),
        (Frequency.MONTHLY, date(2024, 1, 31), date(2024, 3, 31)),
        (Frequency.QUARTERLY, date(2024, 1, 31), date(2024, 7, 31)),
        (Frequency.SEMIANNUAL, date(2024, 1, 31), date(2025, 1, 31)),
        (Frequency.ANNUAL, date(2024, 2, 29), date(2026, 2, 28)),
    ],
)
def test_slots_keep_original_anchor(frequency, anchor, expected):
    assert slot_at(anchor, frequency, 2) == expected


def test_month_end_fit_recovers_original_day_from_clamped_february():
    rows = [
        posting("feb", date(2024, 2, 29)),
        posting("mar", date(2024, 3, 31)),
        posting("apr", date(2024, 4, 30)),
    ]
    result = best_fit(rows, date(2024, 5, 2))
    assert result is not None
    assert result.frequency is Frequency.MONTHLY
    assert result.anchor.day == 31
    assert result.matched_ids == ("feb", "mar", "apr")
    assert result.next_date == date(2024, 5, 31)


def test_annual_leap_anchor_returns_to_february_29():
    assert slot_at(date(2024, 2, 29), Frequency.ANNUAL, 4) == date(2028, 2, 29)


def test_weekly_drift_and_one_to_one_assignment():
    start = date(2026, 1, 2)
    rows = [
        posting(str(i), start + timedelta(days=7 * i + drift))
        for i, drift in enumerate((0, 1, -1, 2))
    ]
    result = best_fit(rows, date(2026, 1, 25))
    assert result is not None and result.frequency is Frequency.WEEKLY
    assert len(result.matched_ids) == 4
    assert len(set(result.matched_ids)) == 4
    assert result.empty_interior == 0


def test_missing_slot_beats_faster_cadence_and_two_misses_are_visible():
    rows = [
        posting(str(i), date(2026, month, 5)) for i, month in enumerate((1, 2, 4, 5))
    ]
    result = best_fit(rows, date(2026, 5, 8))
    assert result is not None and result.frequency is Frequency.MONTHLY
    assert result.empty_interior == 1
    assert result.longest_gap == 1


def test_two_same_slot_rows_cannot_create_two_matched_observations():
    rows = [
        posting("a", date(2026, 1, 1)),
        posting("b", date(2026, 1, 1), card="B"),
        posting("c", date(2026, 2, 1)),
    ]
    result = best_fit(rows, date(2026, 2, 5))
    assert result is not None
    assert len(result.matched_ids) == 2
    assert len(result.unmatched_ids) == 1


@pytest.mark.parametrize(
    ("frequency", "days", "as_of", "next_day"),
    [
        (
            Frequency.WEEKLY,
            (date(2026, 1, 1), date(2026, 1, 8), date(2026, 1, 15)),
            date(2026, 1, 16),
            date(2026, 1, 22),
        ),
        (
            Frequency.BIWEEKLY,
            (date(2026, 1, 1), date(2026, 1, 15), date(2026, 1, 29)),
            date(2026, 2, 1),
            date(2026, 2, 12),
        ),
        (
            Frequency.QUARTERLY,
            (date(2026, 1, 31), date(2026, 4, 30), date(2026, 7, 31)),
            date(2026, 8, 1),
            date(2026, 10, 31),
        ),
        (
            Frequency.SEMIANNUAL,
            (date(2026, 1, 31), date(2026, 7, 31), date(2027, 1, 31)),
            date(2027, 2, 1),
            date(2027, 7, 31),
        ),
    ],
)
def test_all_other_billing_frequencies(frequency, days, as_of, next_day):
    fit = best_fit([posting(str(i), day) for i, day in enumerate(days)], as_of)
    assert fit is not None
    assert fit.frequency is frequency
    assert fit.next_date == next_day


def test_equal_quality_across_cadences_is_exposed_as_a_tie():
    rows = [
        posting("a", date(2026, 1, 1)),
        posting("b", date(2026, 1, 2)),
        posting("c", date(2026, 1, 12)),
    ]
    fit = best_fit(rows, date(2026, 1, 14))
    assert fit is not None
    assert fit.timing_tie
    assert len(fit.unmatched) == 1


def test_equal_quality_monthly_anchors_are_exposed_as_a_tie():
    rows = [
        posting(str(month), date(2026, month, 5 if month % 2 else 6))
        for month in (1, 2, 3, 4)
    ]
    fit = best_fit(rows, date(2026, 4, 10))
    assert fit is not None
    assert fit.frequency is Frequency.MONTHLY
    assert fit.anchor == date(2026, 1, 5)
    assert fit.anchor_tie
    assert not fit.timing_tie


def test_posting_outside_weekly_drift_stays_unmatched():
    rows = [
        posting(str(i), day)
        for i, day in enumerate(
            (date(2026, 1, 1), date(2026, 1, 10), date(2026, 1, 13), date(2026, 1, 25))
        )
    ]
    fit = best_fit(rows, date(2026, 1, 26))
    assert fit is not None
    assert "3" in fit.unmatched_ids
