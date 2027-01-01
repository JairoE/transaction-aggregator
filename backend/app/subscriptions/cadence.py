"""Fit posted purchases to fixed calendar slots without moving the anchor."""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from typing import Sequence

from app.reporting.domain import Evidence, Frequency


_DAYS = {Frequency.WEEKLY: 7, Frequency.BIWEEKLY: 14}
_MONTHS = {
    Frequency.MONTHLY: 1,
    Frequency.QUARTERLY: 3,
    Frequency.SEMIANNUAL: 6,
    Frequency.ANNUAL: 12,
}
_DRIFT = {
    Frequency.WEEKLY: 2,
    Frequency.BIWEEKLY: 2,
    Frequency.MONTHLY: 4,
    Frequency.QUARTERLY: 4,
    Frequency.SEMIANNUAL: 4,
    Frequency.ANNUAL: 7,
}


def slot_at(anchor: date, frequency: Frequency, index: int) -> date:
    """Add periods to the original anchor, clamping only the target month."""
    if index < 0:
        raise ValueError("slot index must be nonnegative")
    frequency = Frequency(frequency)
    if frequency in _DAYS:
        return anchor + timedelta(days=_DAYS[frequency] * index)
    month = anchor.year * 12 + anchor.month - 1 + _MONTHS[frequency] * index
    year, zero_month = divmod(month, 12)
    target_month = zero_month + 1
    return date(year, target_month, min(anchor.day, monthrange(year, target_month)[1]))


@dataclass(frozen=True, slots=True)
class Fit:
    frequency: Frequency
    anchor: date
    matched: tuple[tuple[int, Evidence], ...]
    unmatched: tuple[Evidence, ...]
    empty_interior: int
    longest_gap: int
    drift_days: int
    next_date: date
    timing_tie: bool = False
    anchor_tie: bool = False

    @property
    def matched_ids(self) -> tuple[str, ...]:
        return tuple(row.id for _, row in self.matched)

    @property
    def unmatched_ids(self) -> tuple[str, ...]:
        return tuple(row.id for row in self.unmatched)

    @property
    def quality(self) -> tuple[int, int, int]:
        return (len(self.matched), -self.empty_interior, -self.drift_days)


def _approx_index(anchor: date, frequency: Frequency, day: date) -> int:
    if frequency in _DAYS:
        return (day - anchor).days // _DAYS[frequency]
    elapsed = (day.year - anchor.year) * 12 + day.month - anchor.month
    return elapsed // _MONTHS[frequency]


def _anchors(rows: Sequence[Evidence], frequency: Frequency) -> set[date]:
    drift = _DRIFT[frequency]
    choices: set[date] = set()
    for row in rows:
        assert row.posted_date is not None
        day = row.posted_date
        for offset in range(-drift, drift + 1):
            try:
                choices.add(day + timedelta(days=offset))
            except OverflowError:
                pass
        if (
            frequency in _MONTHS
            and day.day >= monthrange(day.year, day.month)[1] - drift
        ):
            # A February 28 purchase may belong to a January 31 anchor.
            month = day.year * 12 + day.month - 1 - _MONTHS[frequency]
            year, prior_zero_month = divmod(month, 12)
            if year >= 1:
                prior_month = prior_zero_month + 1
                for anchor_day in range(
                    29, min(31, monthrange(year, prior_month)[1]) + 1
                ):
                    choices.add(date(year, prior_month, anchor_day))
    # Anchors in the same calendar phase generate identical slots after the
    # earliest observed posting. Keep the earliest representative only.
    phases: dict[int | tuple[int, int], date] = {}
    for anchor in choices:
        if frequency in _DAYS:
            phase: int | tuple[int, int] = anchor.toordinal() % _DAYS[frequency]
        else:
            phase = (
                (anchor.year * 12 + anchor.month - 1) % _MONTHS[frequency],
                anchor.day,
            )
        if phase not in phases or anchor < phases[phase]:
            phases[phase] = anchor
    return set(phases.values())


def _fit(
    rows: Sequence[Evidence], frequency: Frequency, anchor: date, as_of: date
) -> Fit | None:
    drift = _DRIFT[frequency]
    positions: dict[int, list[tuple[int, Evidence]]] = {}
    unmatched: list[Evidence] = []
    for row in rows:
        assert row.posted_date is not None
        approximate = _approx_index(anchor, frequency, row.posted_date)
        options = []
        for index in range(max(0, approximate - 2), max(0, approximate + 2) + 1):
            try:
                slot = slot_at(anchor, frequency, index)
            except (OverflowError, ValueError):
                continue
            delta = abs((row.posted_date - slot).days)
            if delta <= drift:
                options.append((delta, index))
        if options:
            delta, index = min(options)
            positions.setdefault(index, []).append((delta, row))
        else:
            unmatched.append(row)
    if len(positions) < 2:
        return None
    selected = []
    for index, choices in sorted(positions.items()):
        delta, row = min(choices, key=lambda choice: (choice[0], choice[1].id))
        selected.append((index, row, delta))
        unmatched.extend(other for _, other in choices if other.id != row.id)
    indexes = [index for index, _, _ in selected]
    empty = indexes[-1] - indexes[0] + 1 - len(indexes)
    longest = max(
        (second - first - 1 for first, second in pairwise(indexes)), default=0
    )
    next_index = max(0, _approx_index(anchor, frequency, as_of) - 2)
    while True:
        try:
            next_slot = slot_at(anchor, frequency, next_index)
        except (OverflowError, ValueError):
            return None
        if next_slot > as_of and next_index not in positions:
            break
        next_index += 1
    return Fit(
        frequency,
        anchor,
        tuple((index, row) for index, row, _ in selected),
        tuple(sorted(unmatched, key=lambda row: (row.posted_date, row.id))),
        empty,
        longest,
        sum(delta for _, _, delta in selected),
        next_slot,
    )


def best_fit(rows: Sequence[Evidence], as_of: date) -> Fit | None:
    """Rank matched count, interior gaps and drift before stable calendar order."""
    usable = tuple(
        sorted(
            (
                row
                for row in rows
                if row.posted_date is not None and row.posted_date <= as_of
            ),
            key=lambda row: (row.posted_date, row.id),
        )
    )
    if len(usable) < 2:
        return None
    best_per_frequency: list[Fit] = []
    anchor_ties: dict[Frequency, bool] = {}
    for frequency in Frequency:
        choices = (
            _fit(usable, frequency, anchor, as_of)
            for anchor in _anchors(usable, frequency)
        )
        fits = [choice for choice in choices if choice is not None]
        if fits:
            best = min(
                fits,
                key=lambda fit: (
                    -fit.quality[0],
                    -fit.quality[1],
                    -fit.quality[2],
                    fit.matched[0][0],
                    fit.anchor,
                ),
            )
            anchor_ties[frequency] = (
                sum(fit.quality == best.quality for fit in fits) > 1
            )
            best_per_frequency.append(best)
    if not best_per_frequency:
        return None
    chosen = min(
        best_per_frequency,
        key=lambda fit: (
            -fit.quality[0],
            -fit.quality[1],
            -fit.quality[2],
            tuple(Frequency).index(fit.frequency),
        ),
    )
    return Fit(
        chosen.frequency,
        chosen.anchor,
        chosen.matched,
        chosen.unmatched,
        chosen.empty_interior,
        chosen.longest_gap,
        chosen.drift_days,
        chosen.next_date,
        timing_tie=any(
            other.frequency != chosen.frequency and other.quality == chosen.quality
            for other in best_per_frequency
        ),
        anchor_tie=anchor_ties[chosen.frequency],
    )
