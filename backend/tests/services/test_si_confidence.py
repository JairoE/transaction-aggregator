"""Confidence must follow slot, price and ambiguity evidence."""

from dataclasses import replace
from datetime import date

from app.reporting.domain import Confidence, Reason, StreamKind
from app.subscriptions.confidence import assess
from app.subscriptions.cadence import best_fit
from app.subscriptions.grouping import Candidate
from tests.services.test_si_cadence import posting


def candidate(rows):
    return Candidate(
        "hint", tuple(rows), (Reason("observations", (("count", len(rows)),)),)
    )


def test_high_requires_80_percent_coverage_and_no_unmatched_purchase():
    regular = [posting(str(month), date(2026, month, 5)) for month in (1, 2, 3, 4, 5)]
    fit = best_fit(regular, date(2026, 5, 10))
    assert (
        assess(candidate(regular), fit, (), date(2026, 5, 10)).confidence
        is Confidence.HIGH
    )
    with_visit = regular + [posting("visit", date(2026, 3, 19))]
    fit = best_fit(with_visit, date(2026, 5, 10))
    judgment = assess(candidate(with_visit), fit, (), date(2026, 5, 10))
    assert judgment.confidence is Confidence.POSSIBLE
    assert judgment.kind in (StreamKind.HABITUAL, StreamKind.UNCLASSIFIED)


def test_card_change_requires_unique_contiguous_slots():
    rows = [
        posting(str(month), date(2026, month, 5), card="A" if month < 3 else "B")
        for month in (1, 2, 3, 4)
    ]
    fit = best_fit(rows, date(2026, 4, 10))
    assert (
        assess(candidate(rows), fit, (), date(2026, 4, 10)).confidence
        is Confidence.HIGH
    )
    swapped = rows + [replace(rows[2], id="double", card_id="A")]
    fit = best_fit(swapped, date(2026, 4, 10))
    assert (
        assess(candidate(swapped), fit, (), date(2026, 4, 10)).confidence
        is Confidence.POSSIBLE
    )


def test_missing_slot_reduces_coverage_and_long_gap_blocks_subscription():
    one_gap = [posting(str(month), date(2026, month, 5)) for month in (1, 2, 4)]
    fit = best_fit(one_gap, date(2026, 4, 10))
    judgment = assess(candidate(one_gap), fit, (), date(2026, 4, 10))
    assert judgment.confidence is Confidence.PROBABLE
    assert "missed_slots" in {reason.code for reason in judgment.reasons}
    two_gaps = [posting(str(month), date(2026, month, 5)) for month in (1, 2, 5)]
    fit = best_fit(two_gaps, date(2026, 5, 10))
    judgment = assess(candidate(two_gaps), fit, (), date(2026, 5, 10))
    assert judgment.confidence is Confidence.POSSIBLE
    assert judgment.kind is StreamKind.UNCLASSIFIED


def test_cadence_tie_cannot_be_high_confidence():
    rows = [
        posting("a", date(2026, 1, 1)),
        posting("b", date(2026, 1, 2)),
        posting("c", date(2026, 1, 12)),
    ]
    fit = best_fit(rows, date(2026, 1, 14))
    judgment = assess(candidate(rows), fit, (), date(2026, 1, 14))
    assert judgment.confidence is Confidence.POSSIBLE
    assert "timing_tie" in {reason.code for reason in judgment.reasons}


def test_repeated_unexplained_price_changes_are_unclassified():
    rows = [
        posting(str(month), date(2026, month, 5), amount)
        for month, amount in zip((1, 2, 3, 4), (1200, 1600, 2100, 1200), strict=True)
    ]
    fit = best_fit(rows, date(2026, 4, 10))
    judgment = assess(candidate(rows), fit, (), date(2026, 4, 10))
    assert judgment.kind is StreamKind.UNCLASSIFIED
    assert judgment.confidence is Confidence.POSSIBLE
    assert judgment.expected is None
    assert "contradictory_prices" in {reason.code for reason in judgment.reasons}
