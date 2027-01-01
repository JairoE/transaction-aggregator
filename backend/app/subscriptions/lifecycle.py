"""Pure lifecycle estimates. Silence is evidence only after covered healthy slots."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from app.reporting.domain import Frequency, Lifecycle

from .cadence import slot_at


_DRIFT_DAYS = {
    Frequency.WEEKLY: 2,
    Frequency.BIWEEKLY: 2,
    Frequency.MONTHLY: 4,
    Frequency.QUARTERLY: 4,
    Frequency.SEMIANNUAL: 4,
    Frequency.ANNUAL: 7,
}


@dataclass(frozen=True, slots=True)
class LifecycleEvidence:
    anchor: date | None
    frequency: Frequency | None
    last_posted: date | None
    covered_through: date | None
    source_ready: bool = True


def missing_slots(evidence: LifecycleEvidence, as_of: date) -> int:
    """Count completed slots after the last observed charge, with a safe bound."""
    if (
        evidence.anchor is None
        or evidence.frequency is None
        or evidence.last_posted is None
        or evidence.covered_through is None
        or not evidence.source_ready
    ):
        return 0
    frequency = Frequency(evidence.frequency)
    drift = _DRIFT_DAYS[frequency]
    through = min(as_of, evidence.covered_through)
    if through <= evidence.last_posted:
        return 0
    last_slot = None
    # A slot matched early still counts as observed. Search through the last
    # posting plus maximum jitter to choose the closest eligible original slot.
    for index in range(10_000):
        try:
            slot = slot_at(evidence.anchor, frequency, index)
        except (OverflowError, ValueError):
            break
        if slot > evidence.last_posted + timedelta(days=drift):
            break
        if abs((slot - evidence.last_posted).days) <= drift:
            candidate = (abs((slot - evidence.last_posted).days), index)
            if last_slot is None or candidate < last_slot:
                last_slot = candidate
    if last_slot is None:
        return 0
    misses = 0
    for index in range(last_slot[1] + 1, 10_000):
        try:
            slot = slot_at(evidence.anchor, frequency, index)
        except (OverflowError, ValueError):
            break
        if slot + timedelta(days=drift) > through:
            break
        misses += 1
    return misses


def lifecycle(evidence: LifecycleEvidence, as_of: date) -> Lifecycle:
    if (
        evidence.last_posted is None
        or not evidence.source_ready
        or evidence.covered_through is None
        or evidence.covered_through < as_of
    ):
        return Lifecycle.UNSUPPORTED
    count = missing_slots(evidence, as_of)
    if count >= 2:
        return Lifecycle.POSSIBLY_CANCELED
    if count == 1:
        return Lifecycle.LATE
    return Lifecycle.ACTIVE
