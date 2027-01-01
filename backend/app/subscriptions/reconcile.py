"""Pure owner choices and forecast eligibility over detected streams.

The database-backed reconciliation and command writer are added in later
SI-03B changes. This module does not read mutable state or the clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Sequence

from app.reporting.domain import (
    Confidence,
    Frequency,
    Lifecycle,
    Money,
    Reason,
    StreamKind,
)

from .cadence import slot_at
from .decisions import DecisionSettings
from .detection import Prediction
from .lifecycle import LifecycleEvidence, lifecycle


_DRIFT_DAYS = {
    Frequency.WEEKLY: 2,
    Frequency.BIWEEKLY: 2,
    Frequency.MONTHLY: 4,
    Frequency.QUARTERLY: 4,
    Frequency.SEMIANNUAL: 4,
    Frequency.ANNUAL: 7,
}
_EXCLUSION_REASONS = frozenset(
    {
        "disputed_evidence",
        "possible_duplicate",
        "ambiguous_merchant",
        "concurrent_phases",
        "concurrent_amounts",
        "ambiguous_card_change",
        "identity_conflict",
        "manual_exclusion",
        "uncertain_currency",
    }
)


@dataclass(frozen=True, slots=True)
class Link:
    stream_id: str
    prediction_key: str | None
    evidence_ids: tuple[str, ...]
    last_posted: date | None = None
    covered_through: date | None = None
    source_ready: bool = True
    survivor_id: str | None = None


@dataclass(frozen=True, slots=True)
class Resolved:
    stream_id: str
    prediction: Prediction | None
    decision: DecisionSettings | None
    lifecycle: Lifecycle
    included: bool
    historically_recognized: bool
    expected: Money | None
    frequency: Frequency | None
    next_date: date | None
    evidence_ids: tuple[str, ...]
    reasons: tuple[Reason, ...]


def _aligned_last_posting(
    anchor: date | None, frequency: Frequency | None, last_posted: date | None
) -> bool:
    """Require an observed last slot before projecting from its cadence."""
    if anchor is None or frequency is None or last_posted is None:
        return False
    drift = _DRIFT_DAYS[frequency]
    for index in range(10_000):
        try:
            slot = slot_at(anchor, frequency, index)
        except (OverflowError, ValueError):
            break
        if abs((slot - last_posted).days) <= drift:
            return True
        if slot > last_posted + timedelta(days=drift):
            break
    return False


def _next_future_slot(anchor: date, frequency: Frequency, as_of: date) -> date | None:
    for index in range(10_000):
        try:
            slot = slot_at(anchor, frequency, index)
        except (OverflowError, ValueError):
            return None
        if slot > as_of:
            return slot
    return None


def _latest_slot_on_or_before(
    anchor: date, frequency: Frequency, day: date
) -> date | None:
    latest = None
    for index in range(10_000):
        try:
            slot = slot_at(anchor, frequency, index)
        except (OverflowError, ValueError):
            break
        if slot > day:
            break
        latest = slot
    return latest


def _needs_cadence_confirmation(
    choice: DecisionSettings | None,
    prediction: Prediction | None,
    frequency: Frequency | None,
) -> bool:
    """Require proof for manual or detector cadence changes before forecasting."""
    if choice is None or prediction is None:
        return False
    if choice.cadence_confirmation_pending:
        return True
    if choice.confirmed:
        # A legacy or directly constructed confirmed flag has no cadence
        # provenance. It still recognizes posted spend, but cannot project.
        return choice.confirmed_frequency != frequency
    return choice.frequency is not None and choice.frequency != prediction.frequency


def _phase_aligned_from(earlier: date, later: date, frequency: Frequency) -> bool:
    """Match an anchor to a slot, then check that their future slots agree."""
    drift = _DRIFT_DAYS[frequency]
    for index in range(10_000):
        try:
            slot = slot_at(earlier, frequency, index)
        except (OverflowError, ValueError):
            break
        delta = (slot - later).days
        if delta > drift:
            break
        if abs(delta) > drift:
            continue
        # A clamped February slot can coincide with a different billing
        # phase. Twenty-four slots cover two years for monthly schedules and
        # multiple leap years for longer calendar cadences.
        for offset in range(24):
            earlier_slot = later_slot = None
            try:
                earlier_slot = slot_at(earlier, frequency, index + offset)
            except (OverflowError, ValueError):
                pass
            try:
                later_slot = slot_at(later, frequency, offset)
            except (OverflowError, ValueError):
                pass
            if earlier_slot is None or later_slot is None:
                # Both series have ended at date.max, so no later forecast
                # can expose a different phase. One ending first is a split.
                return earlier_slot is later_slot
            if abs((earlier_slot - later_slot).days) > drift:
                return False
        return True
    return False


def _anchor_conflict(
    choice: DecisionSettings | None,
    prediction: Prediction | None,
    frequency: Frequency | None,
) -> bool:
    """Detect a corrected billing phase outside the confirmed slot drift."""
    if (
        choice is None
        or not choice.confirmed
        or prediction is None
        or frequency is None
        or choice.confirmed_frequency != frequency
    ):
        return False
    old = choice.confirmed_anchor
    new = prediction.anchor
    if type(old) is not date or type(new) is not date:
        return True
    # The first selected observation can move forward or backward by whole
    # slots after a correction. Compare corresponding future slots in either
    # direction instead of accepting one matching (possibly clamped) date.
    return not (
        _phase_aligned_from(old, new, frequency)
        or _phase_aligned_from(new, old, frequency)
    )


def resolve(
    predictions: Sequence[Prediction],
    decisions: Sequence[DecisionSettings],
    links: Sequence[Link],
    as_of: date,
) -> tuple[Resolved, ...]:
    """Overlay owner choices without modifying evidence or past reports."""
    by_key = {item.key: item for item in predictions}
    if len(by_key) != len(predictions):
        raise ValueError("duplicate prediction key")
    if len({link.stream_id for link in links}) != len(links):
        raise ValueError("duplicate stream link")
    active_keys = [link.prediction_key for link in links if not link.survivor_id]
    keys = [key for key in active_keys if key is not None]
    if len(set(keys)) != len(keys):
        raise ValueError("prediction assigned to multiple streams")

    latest: dict[str, DecisionSettings] = {}
    for decision in decisions:
        if decision.effective_date is not None and decision.effective_date > as_of:
            continue
        prior = latest.get(decision.stream_id)
        if prior is None or decision.version > prior.version:
            latest[decision.stream_id] = decision

    results = []
    for link in sorted(links, key=lambda item: item.stream_id):
        prediction = by_key.get(link.prediction_key)
        choice = latest.get(link.stream_id)
        frequency = (
            choice.frequency
            if choice and choice.frequency
            else prediction.frequency
            if prediction
            else None
        )
        # An edit does not confirm a conflicting cadence. Evaluate the chosen
        # slots before using that cadence for money or a forward date.
        aligned = bool(
            prediction
            and _aligned_last_posting(prediction.anchor, frequency, link.last_posted)
        )
        lifecycle_last_posted = link.last_posted
        if (
            prediction
            and choice
            and choice.confirmed
            and not choice.cadence_confirmation_pending
            and choice.frequency
            and choice.frequency != prediction.frequency
            and not aligned
            and prediction.anchor
            and link.last_posted
        ):
            # Explicit confirmation adopts the owner's cadence even when old
            # purchases were off its slots. Misses still advance from the last
            # chosen slot at or before the final observed charge.
            lifecycle_last_posted = _latest_slot_on_or_before(
                prediction.anchor, frequency, link.last_posted
            )
            aligned = lifecycle_last_posted is not None
        if link.survivor_id:
            status = Lifecycle.MERGED
        elif choice and choice.dismissed:
            status = Lifecycle.DISMISSED
        elif choice and choice.canceled_on and choice.canceled_on <= as_of:
            status = Lifecycle.CANCELED
        elif prediction is None:
            status = Lifecycle.UNSUPPORTED
        else:
            status = lifecycle(
                LifecycleEvidence(
                    prediction.anchor,
                    frequency,
                    lifecycle_last_posted,
                    link.covered_through,
                    link.source_ready,
                ),
                as_of,
            )
            if status is Lifecycle.ACTIVE and not aligned:
                status = Lifecycle.UNSUPPORTED

        chosen_expected = (
            choice.expected
            if choice and choice.expected
            else prediction.expected
            if prediction
            else None
        )
        detected_currency = (
            prediction.expected.currency if prediction and prediction.expected else None
        )
        override_currency = (
            choice.expected.currency if choice and choice.expected else None
        )
        override_conflict = bool(
            detected_currency
            and override_currency
            and override_currency != detected_currency
        )
        confirmed_currency = (
            choice.confirmed_currency if choice and choice.confirmed else None
        )
        confirmation_conflict = bool(
            choice
            and choice.confirmed
            and detected_currency
            and confirmed_currency != detected_currency
        )
        currency_conflict = override_conflict or confirmation_conflict
        anchor_conflict = _anchor_conflict(choice, prediction, frequency)
        # Prediction.expected is the pure contract's only validated evidence
        # currency. An owner's amount alone cannot fill that missing proof.
        currency_unverified = bool(prediction and prediction.expected is None)
        expected = (
            None
            if currency_conflict or currency_unverified or anchor_conflict
            else chosen_expected
        )
        historical_expected = (
            prediction.expected
            if (currency_conflict or anchor_conflict) and prediction
            else expected
        )
        if currency_unverified:
            historical_expected = chosen_expected
        reasons = prediction.reasons if prediction else ()
        if currency_conflict:
            currency_facts = [("detected_currency", detected_currency)]
            if override_conflict:
                currency_facts.append(("override_currency", override_currency))
            if confirmation_conflict:
                currency_facts.append(("confirmed_currency", confirmed_currency))
            reasons += (Reason("currency_conflict", tuple(currency_facts)),)
        if currency_unverified:
            reasons += (Reason("currency_unverified"),)
        if anchor_conflict:
            assert choice is not None and prediction is not None
            reasons += (
                Reason(
                    "anchor_conflict",
                    (
                        ("confirmed_anchor", choice.confirmed_anchor),
                        ("detected_anchor", prediction.anchor),
                    ),
                ),
            )
        eligible_kind = bool(
            prediction
            and (
                prediction.kind is StreamKind.SUBSCRIPTION
                or (
                    choice
                    and choice.confirmed
                    and prediction.kind
                    not in (StreamKind.TRANSFER, StreamKind.CARD_PAYMENT)
                )
            )
        )
        high_or_confirmed = bool(
            prediction
            and (
                prediction.confidence is Confidence.HIGH
                or (choice and choice.confirmed)
            )
        )
        financially_supported = bool(
            eligible_kind
            and high_or_confirmed
            and frequency is not None
            and (
                (historical_expected is not None and historical_expected.cents > 0)
                or (choice and choice.confirmed and currency_unverified)
            )
            and prediction.anchor is not None
            and not prediction.duplicate_keys
            and not any(
                reason.code in _EXCLUSION_REASONS for reason in prediction.reasons
            )
        )
        historical = bool(
            financially_supported
            and prediction is not None
            and prediction.evidence_ids
            and link.evidence_ids
            and link.last_posted is not None
            and status not in (Lifecycle.DISMISSED, Lifecycle.MERGED)
        )
        future_date = None
        if prediction and frequency:
            if frequency == prediction.frequency:
                if prediction.next_date is not None and prediction.next_date > as_of:
                    future_date = prediction.next_date
            elif prediction.anchor is not None:
                future_date = _next_future_slot(prediction.anchor, frequency, as_of)
        included = bool(
            historical
            and status is Lifecycle.ACTIVE
            and aligned
            and future_date is not None
            and expected is not None
            and not currency_conflict
            and not currency_unverified
            and not anchor_conflict
            and not _needs_cadence_confirmation(choice, prediction, frequency)
        )
        next_date = future_date if included else None
        results.append(
            Resolved(
                link.stream_id,
                prediction,
                choice,
                status,
                included,
                historical,
                expected,
                frequency,
                next_date,
                link.evidence_ids,
                reasons,
            )
        )
    return tuple(results)
