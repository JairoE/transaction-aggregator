"""Conservative, explainable classification of a fitted candidate track."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from itertools import pairwise

from app.reporting.domain import Confidence, Evidence, Money, Reason, StreamKind

from .cadence import Fit
from .eligibility import currency_bucket, non_spend_kind
from .grouping import Candidate, compatible_price
from .merchant import normalize


_FINITE_PAYMENT = re.compile(
    r"\b(?:installment|instalment|payment|loan)\s+(\d+)\s*(?:of|/)\s*(\d+)\b"
)
_HABITUAL_CATEGORIES = ("grocer", "restaurant", "food", "dining", "coffee")
_HABITUAL_WORDS = frozenset(("bar", "bars"))
_BILL_CATEGORIES = ("utilit", "bill", "rent", "insurance", "telephone", "internet")


@dataclass(frozen=True, slots=True)
class Assessment:
    kind: StreamKind
    confidence: Confidence
    expected: Money | None
    next_date: date | None
    reasons: tuple[Reason, ...]


def _kind(candidate: Candidate, fit: Fit | None) -> tuple[StreamKind, Reason | None]:
    rows = candidate.purchases
    non_spend = {kind for row in rows if (kind := non_spend_kind(row)) is not None}
    if non_spend:
        kind = sorted(non_spend, key=lambda kind: kind.value)[0]
        return kind, Reason(kind.value)
    categories = [normalize(row.category) for row in rows]
    # Retain the separator for an explicit finite count such as "1/12".
    # Only integer counts enter the reason; the raw descriptor stays private.
    descriptions = [
        unicodedata.normalize("NFKC", row.descriptor).casefold() for row in rows
    ]
    for value in descriptions:
        match = _FINITE_PAYMENT.search(value)
        if match and 0 < int(match[1]) <= int(match[2]):
            return StreamKind.INSTALLMENT, Reason(
                "finite_payment_count",
                (("position", int(match[1])), ("total", int(match[2]))),
            )
    if any("loan" in category or "mortgage" in category for category in categories):
        return StreamKind.INSTALLMENT, Reason("loan_category")
    if any(
        any(signal in category for signal in _BILL_CATEGORIES)
        for category in categories
    ):
        return StreamKind.BILL, Reason("bill_category")
    if any(
        any(signal in category for signal in _HABITUAL_CATEGORIES)
        or any(word in _HABITUAL_WORDS for word in category.split())
        for category in categories
    ):
        return StreamKind.HABITUAL, Reason("habitual_category")
    if fit is None or fit.longest_gap > 1 or fit.unmatched:
        return StreamKind.UNCLASSIFIED, None
    return StreamKind.SUBSCRIPTION, None


def _pricing(rows: tuple[Evidence, ...]) -> tuple[str, tuple[Reason, ...]]:
    """Return a price status using an established level, never chained jitter."""
    if len(rows) < 2:
        return "stable", ()
    amounts = [row.amount_cents for row in rows]
    changes = tuple(
        Reason(
            "price_change",
            (
                ("date", current.posted_date),
                ("delta_cents", current.amount_cents - previous.amount_cents),
            ),
        )
        for previous, current in pairwise(rows)
        if previous.amount_cents != current.amount_cents
    )
    baseline = amounts[0]
    outside = [
        i for i, amount in enumerate(amounts) if not compatible_price(baseline, amount)
    ]
    if not outside:
        return "stable", changes
    first = outside[0]
    new_level = amounts[first]
    if (
        len(rows) >= 3
        and first == 1
        and baseline < new_level
        and all(compatible_price(new_level, amount) for amount in amounts[1:])
    ):
        return "introductory", changes + (Reason("introductory_price_possible"),)
    if outside == [first] and first < len(amounts) - 1:
        return "isolated", changes + (Reason("isolated_price_step"),)
    if outside == list(range(first, len(amounts))) and all(
        compatible_price(new_level, amount) for amount in amounts[first:]
    ):
        if len(amounts) - first == 1:
            return "provisional", changes + (Reason("price_step_provisional"),)
        return "sustained", changes + (Reason("price_step_sustained"),)
    return "contradictory", changes + (Reason("contradictory_prices"),)


def _valid_card_change(fit: Fit) -> bool:
    matched = fit.matched
    cards = [row.card_id for _, row in matched]
    if len(set(cards)) <= 1:
        return True
    if sum(first != second for first, second in pairwise(cards)) != 1:
        return False
    if any(
        second_index - first_index > 2
        for (first_index, _), (second_index, _) in pairwise(matched)
    ):
        return False
    if fit.unmatched:
        return False
    return all(
        compatible_price(first.amount_cents, second.amount_cents)
        for first, second in pairwise(row for _, row in matched)
        if first.card_id != second.card_id
    )


def assess(
    candidate: Candidate,
    fit: Fit | None,
    disputed_ids: tuple[str, ...],
    as_of: date,
    *,
    min_high_observations: int = 3,
    min_high_coverage_percent: int = 80,
) -> Assessment:
    """Score observed slots only; classifications never imply owner confirmation."""
    rows = tuple(
        sorted(
            (
                row
                for row in candidate.purchases
                if row.posted_date is not None and row.posted_date <= as_of
            ),
            key=lambda row: (row.posted_date, row.id),
        )
    )
    if not rows:
        return Assessment(StreamKind.UNCLASSIFIED, Confidence.POSSIBLE, None, None, ())
    kind, kind_reason = _kind(candidate, fit)
    reasons: list[Reason] = []
    if kind_reason is not None:
        reasons.append(kind_reason)
    if fit is None:
        reasons.append(Reason("insufficient_history", (("count", len(rows)),)))
    else:
        reasons.append(Reason("matched_slots", (("count", len(fit.matched)),)))
        if fit.empty_interior:
            reasons.append(
                Reason(
                    "missed_slots",
                    (
                        ("count", fit.empty_interior),
                        ("max_consecutive", fit.longest_gap),
                    ),
                )
            )
        if fit.unmatched:
            reasons.append(
                Reason("unmatched_purchase", (("count", len(fit.unmatched)),))
            )
        if fit.drift_days:
            reasons.append(Reason("total_drift_days", (("count", fit.drift_days),)))
        if fit.anchor_tie:
            reasons.append(Reason("anchor_tie"))
        if fit.timing_tie:
            reasons.append(Reason("timing_tie"))
    matched_rows = tuple(row for _, row in fit.matched) if fit else rows
    price_status, price_reasons = _pricing(matched_rows)
    reasons.extend(price_reasons)
    if kind is StreamKind.SUBSCRIPTION and price_status == "contradictory":
        kind = StreamKind.UNCLASSIFIED
    cards = {row.card_id for row in rows}
    card_change_valid = fit is not None and _valid_card_change(fit)
    if len(cards) > 1:
        reasons.append(
            Reason(
                "possible_card_change" if card_change_valid else "ambiguous_card_change"
            )
        )
    disputed = any(row.id in disputed_ids for row in rows)
    codes = {reason.code for reason in candidate.reasons}
    if disputed and "possible_duplicate" not in codes:
        reasons.append(Reason("disputed_evidence"))
    currency_buckets = {currency_bucket(row) for row in rows}
    usable_currency = (
        next(iter(currency_buckets)) if len(currency_buckets) == 1 else None
    )
    if usable_currency is None or usable_currency == "legacy_unknown":
        reasons.append(Reason("uncertain_currency"))
        usable_currency = None
    if price_status == "contradictory":
        reasons.append(Reason("contradictory_purchase"))
    ambiguous = (
        disputed
        or "possible_duplicate" in codes
        or "ambiguous_merchant" in codes
        or "concurrent_amounts" in codes
        or "concurrent_phases" in codes
        or (len(cards) > 1 and not card_change_valid)
    )
    non_spend = kind in (StreamKind.TRANSFER, StreamKind.CARD_PAYMENT)
    contradiction = (
        fit is None
        or bool(fit.unmatched)
        or fit.longest_gap > 1
        or price_status == "contradictory"
        or ambiguous
        or usable_currency is None
        or non_spend
    )
    if contradiction:
        confidence = Confidence.POSSIBLE
    elif kind is StreamKind.SUBSCRIPTION and len(fit.matched) >= 2:
        coverage = 100 * len(fit.matched) // (len(fit.matched) + fit.empty_interior)
        if (
            len(fit.matched) >= min_high_observations
            and coverage >= min_high_coverage_percent
            and not fit.timing_tie
            and price_status not in ("provisional", "introductory")
        ):
            confidence = Confidence.HIGH
        else:
            confidence = Confidence.PROBABLE
    elif fit is not None and len(fit.matched) >= 2:
        confidence = Confidence.PROBABLE
    else:
        confidence = Confidence.POSSIBLE
    can_project = (
        fit is not None
        and usable_currency is not None
        and not non_spend
        and not ambiguous
        and not fit.unmatched
        and fit.longest_gap <= 1
        and price_status != "contradictory"
        and kind in (StreamKind.SUBSCRIPTION, StreamKind.BILL, StreamKind.INSTALLMENT)
    )
    expected = Money(usable_currency, rows[-1].amount_cents) if can_project else None
    next_date = fit.next_date if can_project else None
    return Assessment(kind, confidence, expected, next_date, tuple(reasons))
