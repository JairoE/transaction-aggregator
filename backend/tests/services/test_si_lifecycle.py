"""Silence advances lifecycle only after complete covered deadlines."""

from datetime import date

from app.reporting.domain import Frequency, Lifecycle
from app.subscriptions.lifecycle import LifecycleEvidence, lifecycle, missing_slots


def test_first_and_second_covered_monthly_misses_are_not_cancellation():
    anchor = date(2026, 1, 31)
    last = date(2026, 3, 31)
    evidence = LifecycleEvidence(anchor, Frequency.MONTHLY, last, date(2026, 4, 30))
    assert lifecycle(evidence, date(2026, 4, 30)) is Lifecycle.ACTIVE
    evidence = LifecycleEvidence(anchor, Frequency.MONTHLY, last, date(2026, 5, 5))
    assert missing_slots(evidence, date(2026, 5, 5)) == 1
    assert lifecycle(evidence, date(2026, 5, 5)) is Lifecycle.LATE
    evidence = LifecycleEvidence(anchor, Frequency.MONTHLY, last, date(2026, 6, 5))
    assert missing_slots(evidence, date(2026, 6, 5)) == 2
    assert lifecycle(evidence, date(2026, 6, 5)) is Lifecycle.POSSIBLY_CANCELED


def test_stale_and_unavailable_sources_cannot_establish_missing_slots():
    base = LifecycleEvidence(
        date(2026, 1, 5), Frequency.MONTHLY, date(2026, 3, 5), None
    )
    assert lifecycle(base, date(2026, 8, 10)) is Lifecycle.UNSUPPORTED
    unavailable = LifecycleEvidence(
        base.anchor, base.frequency, base.last_posted, date(2026, 8, 10), False
    )
    assert missing_slots(unavailable, date(2026, 8, 10)) == 0
    assert lifecycle(unavailable, date(2026, 8, 10)) is Lifecycle.UNSUPPORTED


def test_resumed_evidence_restores_active_status():
    old = LifecycleEvidence(
        date(2026, 1, 5), Frequency.MONTHLY, date(2026, 2, 5), date(2026, 4, 10)
    )
    assert lifecycle(old, date(2026, 4, 10)) is Lifecycle.POSSIBLY_CANCELED
    resumed = LifecycleEvidence(
        old.anchor, old.frequency, date(2026, 4, 5), old.covered_through
    )
    assert lifecycle(resumed, date(2026, 4, 10)) is Lifecycle.ACTIVE


def test_weekly_deadline_counts_after_jitter_without_false_miss():
    evidence = LifecycleEvidence(
        date(2026, 1, 1), Frequency.WEEKLY, date(2026, 1, 16), date(2026, 1, 24)
    )
    assert missing_slots(evidence, date(2026, 1, 24)) == 1


def test_last_posted_near_date_max_does_not_overflow_alignment_search():
    evidence = LifecycleEvidence(
        date(9997, 12, 30), Frequency.ANNUAL, date(9999, 12, 30), date.max
    )
    assert missing_slots(evidence, date.max) == 0
    assert lifecycle(evidence, date.max) is Lifecycle.ACTIVE


def test_future_slot_at_date_max_has_no_completed_deadline():
    evidence = LifecycleEvidence(
        date(9996, 12, 31), Frequency.ANNUAL, date(9998, 12, 31), date.max
    )
    assert missing_slots(evidence, date(9999, 12, 20)) == 0
    assert lifecycle(evidence, date(9999, 12, 20)) is Lifecycle.ACTIVE
    assert missing_slots(evidence, date.max) == 0


def test_annual_miss_counts_on_seventh_day_after_slot():
    anchor = date(2023, 12, 31)
    last = date(2024, 12, 31)
    before = LifecycleEvidence(anchor, Frequency.ANNUAL, last, date(2026, 1, 6))
    on_deadline = LifecycleEvidence(anchor, Frequency.ANNUAL, last, date(2026, 1, 7))
    assert missing_slots(before, before.covered_through) == 0
    assert missing_slots(on_deadline, on_deadline.covered_through) == 1
