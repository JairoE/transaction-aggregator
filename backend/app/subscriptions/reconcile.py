"""Pure owner choices and owner-scoped projection over versioned evidence."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BankConnection, new_id

from app.reporting.domain import (
    Confidence,
    Evidence,
    Frequency,
    Lifecycle,
    Money,
    Reason,
    StreamKind,
)
from app.reporting.money import is_supported_currency

from .cadence import best_fit, slot_at
from .confidence import assess
from .decision_store import (
    Conflict as DecisionConflict,
    NotFound as DecisionNotFound,
    StreamVersion,
    _slot_index,
    _split_prediction,
    apply_decision as _apply_decision,
    apply_merge_exclusion_release as _apply_merge_exclusion_release,
    apply_released_correction as _apply_released_correction,
    apply_split_source_resolution as _apply_split_source_resolution,
    settings_from_row,
)
from .decisions import (
    DecisionCommand,
    DecisionSettings,
    ResolveMergeExclusionCommand,
    ResolveReleasedCorrectionCommand,
    SplitSourceResolutionCommand,
)
from .detection import ALGORITHM_VERSION, DetectionConfig, Prediction, detect
from .grouping import Candidate, group
from .lifecycle import LifecycleEvidence, lifecycle
from .lineage import MerchantKey, Prior, match_streams
from .merchant import identify
from .models import (
    Assignment,
    CurrencyApproval,
    Decision,
    EvidenceVersion,
    Lineage,
    Membership,
    State,
    Stream,
)
from .store import EvidenceRow, load_evidence


_REASON_FACTS = {
    "observations": {"count"},
    "matched_slots": {"count"},
    "insufficient_history": {"count"},
    "total_drift_days": {"count"},
    "unmatched_purchase": {"count"},
    "missed_slots": {"count", "max_consecutive"},
    "price_change": {"date", "delta_cents"},
    "finite_payment_count": {"position", "total"},
    "possible_duplicate": {"keys", "ids"},
    "currency_conflict": {
        "detected_currency",
        "override_currency",
        "confirmed_currency",
    },
    "currency_unverified": set(),
    "anchor_conflict": {"confirmed_anchor", "detected_anchor"},
    "identity_conflict": {
        "baseline_generation",
        "baseline_algorithm_version",
        "baseline_config_version",
    },
}
_REASON_CODES = frozenset(_REASON_FACTS) | frozenset(
    {
        "merchant_id",
        "merchant",
        "descriptor",
        "transfer",
        "card_payment",
        "ambiguous_merchant",
        "concurrent_phases",
        "concurrent_amounts",
        "legacy_unknown",
        "unmatched_amount",
        "unmatched_phase",
        "possible_card_change",
        "ambiguous_card_change",
        "bill_category",
        "loan_category",
        "habitual_category",
        "introductory_price_possible",
        "isolated_price_step",
        "price_step_provisional",
        "price_step_sustained",
        "timing_tie",
        "anchor_tie",
        "disputed_evidence",
        "uncertain_currency",
        "contradictory_purchase",
        "contradictory_prices",
        "identity_conflict",
        "manual_exclusion",
        "owner_merge",
        "release_review",
    }
)


class Conflict(ValueError):
    """The caller must reload a newer owner or stream revision."""


class NotFound(LookupError):
    """An owner-scoped record does not exist."""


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
        "release_review",
        "uncertain_currency",
    }
)
_RESTORED_FACTS = (
    "source_id",
    "connection_id",
    "card_id",
    "institution_id",
    "posted_date",
    "amount_cents",
    "currency",
    "currency_source",
    "merchant_id",
    "merchant",
    "descriptor",
    "category",
    "predecessor_id",
)
# The accepted predecessor to detector v3 reviewed only legacy fallback USD.
# V3 adds stored-null legacy evidence to that bucket; it does not change how
# existing fallback-USD facts group or fit.
_FALLBACK_USD_REVIEW_VERSION = "2"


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
        if (slot - last_posted).days > drift:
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


def _evidence(row: EvidenceRow) -> Evidence:
    return Evidence(
        row.id,
        row.card_id,
        row.institution_id,
        row.posted_date,
        row.amount_cents,
        row.currency,
        row.currency_source,
        row.merchant_id,
        row.merchant,
        row.descriptor,
        row.category,
        row.predecessor_id,
        row.observed_at,
    )


def _prior_detected_expected(
    rows: Sequence[EvidenceRow], as_of: date, config_version: str
) -> dict[frozenset[str], Money | None]:
    """Rebuild prior detector prices from posted versions, never manual overlays.

    A prior group must match the stream's full source set to prove its price.
    Partial or ambiguous historical groups have no safe price for identity
    matching; retained source overlap can still preserve the stream ID.
    """
    visible = tuple(_evidence(row) for row in rows if row.posted_date <= as_of)
    if not visible:
        return {}
    predictions = detect(
        group(visible, as_of),
        as_of,
        DetectionConfig(version=config_version),
    )
    return {
        frozenset(prediction.evidence_ids): prediction.expected
        for prediction in predictions
    }


def _merchant_key(rows: Sequence[EvidenceRow]) -> MerchantKey | None:
    """Only one fully identified payee can prove a card continuation."""
    identified = [identify(_evidence(row)) for row in rows]
    if not identified or any(item is None for item in identified):
        return None
    keys = {item.key for item in identified if item is not None}
    return next(iter(keys)) if len(keys) == 1 else None


def _mixed_merchants(rows: Sequence[EvidenceRow]) -> bool:
    """A corrected source may contradict its still-retained peers."""
    return (
        len(
            {
                merchant.key
                for row in rows
                if (merchant := identify(_evidence(row))) is not None
            }
        )
        > 1
    )


def _prior_identity_conflict(
    reasons: list[dict] | None,
) -> tuple[bool, tuple[int, str, str] | None]:
    """Keep an unproven legacy conflict sticky; only our bounded marker can clear."""
    conflicts = [
        reason
        for reason in reasons or ()
        if isinstance(reason, dict) and reason.get("code") == "identity_conflict"
    ]
    if not conflicts:
        return False, None
    if len(conflicts) != 1:
        return True, None
    facts = conflicts[0].get("facts")
    if not isinstance(facts, dict) or set(facts) != _REASON_FACTS["identity_conflict"]:
        return True, None
    generation = facts["baseline_generation"]
    algorithm = facts["baseline_algorithm_version"]
    config = facts["baseline_config_version"]
    if (
        type(generation) is not int
        or generation < 0
        or not _safe_version(algorithm)
        or not _safe_version(config)
    ):
        return True, None
    return True, (generation, algorithm, config)


def _safe_version(value: object) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= 32
        and value.isascii()
        and all(char.isalnum() or char in ".-_" for char in value)
    )


def _same_versioned_facts(current: EvidenceRow, baseline: EvidenceRow) -> bool:
    """Ignore only version times and IDs; every bank and detector fact must match."""
    return all(
        getattr(current, field) == getattr(baseline, field) for field in _RESTORED_FACTS
    )


def _unrelated_review_changes(
    members: set[str],
    baseline: dict[str, EvidenceRow],
    current: dict[str, EvidenceRow],
) -> bool:
    """Allow owner changes outside a review only when their payees are distinct."""
    changed = {
        source
        for source in (baseline.keys() | current.keys()) - members
        if source not in baseline
        or source not in current
        or not _same_versioned_facts(current[source], baseline[source])
    }
    if not changed:
        return True
    reviewed = [identify(_evidence(baseline[source])) for source in members]
    if any(merchant is None for merchant in reviewed):
        return False
    for source in changed:
        for row in (baseline.get(source), current.get(source)):
            if row is None:
                continue
            merchant = identify(_evidence(row))
            if merchant is None or any(
                merchant.key == original.key
                or (merchant.entity_id and merchant.entity_id == original.entity_id)
                or (merchant.name and merchant.name == original.name)
                for original in reviewed
                if original is not None
            ):
                return False
    return True


def _members_at(
    memberships: Sequence[Membership], stream_id: str, generation: int
) -> set[str]:
    return {
        row.source_id
        for row in memberships
        if row.stream_id == stream_id
        and row.valid_from <= generation
        and (row.valid_to is None or generation < row.valid_to)
    }


def _settings(row: Decision | None, stream_id: str) -> DecisionSettings:
    return settings_from_row(row, stream_id)


def _reason_json(reasons: Sequence[Reason]) -> list[dict]:
    def atom(value):
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, tuple):
            return [atom(entry) for entry in value]
        if value is None or isinstance(value, (str, int, bool)):
            return value
        raise ValueError("unsupported reason fact")

    result = []
    for reason in reasons:
        if reason.code not in _REASON_CODES:
            raise ValueError("unrecognized reason code")
        facts = dict(reason.facts)
        expected = _REASON_FACTS.get(reason.code, set())
        actual = set(facts)
        if reason.code == "currency_conflict":
            valid = "detected_currency" in actual and actual <= expected
        elif reason.code == "identity_conflict":
            valid = not actual or actual == expected
        else:
            valid = actual == expected
        if not valid or len(facts) != len(reason.facts):
            raise ValueError("unexpected reason facts")
        if reason.code == "possible_duplicate":
            if any(
                not isinstance(value, tuple)
                or any(
                    type(item) is not str or not item or len(item) > 36
                    for item in value
                )
                for value in facts.values()
            ):
                raise ValueError("unsafe duplicate identifiers")
        elif reason.code == "price_change":
            if type(facts["date"]) is not date or type(facts["delta_cents"]) is not int:
                raise ValueError("invalid price change facts")
        elif reason.code == "currency_conflict":
            if any(
                value is not None
                and (
                    type(value) is not str
                    or len(value) != 3
                    or not value.isascii()
                    or not value.isupper()
                    or not value.isalpha()
                )
                for value in facts.values()
            ):
                raise ValueError("invalid currency facts")
        elif reason.code == "anchor_conflict":
            if any(
                value is not None and type(value) is not date
                for value in facts.values()
            ):
                raise ValueError("invalid anchor facts")
        elif reason.code == "identity_conflict":
            if facts and (
                type(facts["baseline_generation"]) is not int
                or facts["baseline_generation"] < 0
                or not _safe_version(facts["baseline_algorithm_version"])
                or not _safe_version(facts["baseline_config_version"])
            ):
                raise ValueError("invalid identity baseline")
        elif any(type(value) is not int for value in facts.values()):
            raise ValueError("invalid numeric reason fact")
        result.append(
            {
                "code": reason.code,
                "facts": {key: atom(value) for key, value in facts.items()},
            }
        )
    return result


async def _latest_decisions(
    session: AsyncSession, owner_id: str, as_of: date
) -> dict[str, Decision]:
    rows = (
        await session.scalars(
            select(Decision)
            .where(Decision.owner_id == owner_id, Decision.effective_date <= as_of)
            .order_by(Decision.version)
            .execution_options(populate_existing=True)
        )
    ).all()
    result = {}
    for row in rows:
        result[row.stream_id] = row
    return result


async def _pins(
    session: AsyncSession, owner_id: str
) -> tuple[
    dict[str, str], set[str], dict[str, int], set[str], dict[str, str], set[str]
]:
    rows = (
        await session.scalars(
            select(Assignment)
            .where(Assignment.owner_id == owner_id)
            .order_by(Assignment.decision_version, Assignment.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    latest = {row.source_id: row for row in rows}
    merge_decisions = {
        (row.stream_id, row.version)
        for row in (
            await session.scalars(
                select(Decision).where(
                    Decision.owner_id == owner_id, Decision.action == "merge"
                )
            )
        ).all()
    }
    structural = {
        (edge.child_id, edge.decision_version)
        for edge in (
            await session.scalars(select(Lineage).where(Lineage.owner_id == owner_id))
        ).all()
        if (edge.child_id, edge.decision_version) in merge_decisions
    }
    historical_exclusions: dict[tuple[str, str], set[int]] = {}
    historical_releases = {
        (choice.source_id, choice.stream_id)
        for choice in rows
        if choice.action == "release"
    }
    for choice in rows:
        if (
            choice.action == "exclude"
            and (choice.stream_id, choice.decision_version) in structural
        ):
            historical_exclusions.setdefault(
                (choice.source_id, choice.stream_id), set()
            ).add(choice.decision_version)
    merge_excluded = {}
    renewed_excluded = set()
    for source_id, row in latest.items():
        if row.action != "exclude":
            continue
        original = historical_exclusions.get((source_id, row.stream_id), set())
        if len(original) > 1:
            raise Conflict("excluded source has ambiguous merge history")
        if original:
            merge_excluded[source_id] = next(iter(original))
            if row.decision_version != merge_excluded[source_id]:
                choice = await session.scalar(
                    select(Decision).where(
                        Decision.owner_id == owner_id,
                        Decision.version == row.decision_version,
                    )
                )
                if (
                    choice is not None
                    and choice.action == "edit"
                    and (source_id, row.stream_id) in historical_releases
                ):
                    renewed_excluded.add(source_id)
        else:
            choice = await session.scalar(
                select(Decision).where(
                    Decision.owner_id == owner_id,
                    Decision.version == row.decision_version,
                )
            )
            if (
                choice is not None
                and choice.action == "edit"
                and (source_id, row.stream_id) in historical_releases
            ):
                raise Conflict("renewed exclusion lacks structural merge proof")
    return (
        {
            source_id: row.stream_id
            for source_id, row in latest.items()
            if row.action == "pin"
        },
        {source_id for source_id, row in latest.items() if row.action == "exclude"},
        merge_excluded,
        set(latest),
        {
            source_id: row.stream_id
            for source_id, row in latest.items()
            if row.action == "release"
        },
        renewed_excluded,
    )


async def _one_currency_review_pins(
    session: AsyncSession,
    owner_id: str,
    state: State,
    streams: Sequence[Stream],
    memberships: Sequence[Membership],
    decisions: Sequence[Decision],
    stream_id: str,
    review_versions: set[int],
    current: dict[str, EvidenceRow],
    predictions: Sequence[Prediction],
    manual_pins: dict[str, str],
    excluded: set[str],
    as_of: date,
) -> dict[str, str]:
    """Keep an exact review together without persisting owner pins.

    Currency approval can split a detector group within one generation. A
    later correction can also split its identity, then restore the same bank
    facts under a new, unapproved version. In both cases, use the original
    review stream only after the selected version, source set, bank facts and
    competing owner choices have been proved against the preapproval view.
    """
    older_fallback_review = state.algorithm_version == _FALLBACK_USD_REVIEW_VERSION
    if (
        state.algorithm_version not in {ALGORITHM_VERSION, _FALLBACK_USD_REVIEW_VERSION}
        or type(state.config_version) is not str
        or not state.config_version
    ):
        return {}
    config = DetectionConfig(version=state.config_version)
    stream = next((row for row in streams if row.id == stream_id), None)
    if stream is None or stream.status == "merged":
        return {}
    first_review_version = min(review_versions) - 1
    reviews = (
        await session.scalars(
            select(CurrencyApproval).where(
                CurrencyApproval.owner_id == owner_id,
                CurrencyApproval.decision_version.in_(review_versions),
            )
        )
    ).all()
    approved_ids = {row.evidence_id for row in reviews}
    first_approved_ids = {
        row.evidence_id
        for row in reviews
        if row.decision_version == first_review_version + 1
    }
    versions = (
        await session.scalars(
            select(EvidenceVersion).where(
                EvidenceVersion.owner_id == owner_id,
                EvidenceVersion.id.in_(approved_ids),
            )
        )
    ).all()
    if not first_approved_ids or len(versions) != len(approved_ids):
        return {}
    approved_sources = {row.source_id for row in versions}
    generations = sorted(
        {row.valid_from for row in memberships if row.stream_id == stream_id}
        | {row.valid_from for row in versions}
    )
    for baseline_generation in generations:
        members = _members_at(memberships, stream_id, baseline_generation)
        if (
            len(members) < 2
            or not approved_sources <= members
            or any(source in manual_pins or source in excluded for source in members)
            or any(
                source not in members and target == stream_id
                for source, target in manual_pins.items()
            )
            or not members <= current.keys()
        ):
            continue
        parts = [p for p in predictions if members.intersection(p.evidence_ids)]
        if not parts or {source for p in parts for source in p.evidence_ids} != members:
            continue
        canonical = detect(
            group(tuple(_evidence(row) for row in current.values()), as_of),
            as_of,
            config,
        )
        if tuple(sorted(parts, key=lambda p: p.key)) != tuple(
            sorted(
                (p for p in canonical if members.intersection(p.evidence_ids)),
                key=lambda p: p.key,
            )
        ):
            continue
        current_owners = {
            row.stream_id
            for row in memberships
            if row.valid_to is None and row.source_id in members
        }
        if any(
            owner != stream_id
            and (
                any(decision.stream_id == owner for decision in decisions)
                or {
                    row.source_id
                    for row in memberships
                    if row.valid_to is None and row.stream_id == owner
                }
                - members
            )
            for owner in current_owners
        ):
            continue
        before = await load_evidence(
            session,
            owner_id,
            baseline_generation,
            decision_version=first_review_version,
        )
        baseline = {row.source_id: row for row in before if row.posted_date <= as_of}
        if not members <= baseline.keys() or any(
            baseline.get(version.source_id) is None
            or baseline[version.source_id].version_id != version.id
            for version in versions
            if version.id in first_approved_ids
        ):
            continue
        if not _unrelated_review_changes(members, baseline, current):
            continue
        if any(
            row.version_id != baseline[source].version_id
            and (
                source not in approved_sources
                or row.currency_source != "legacy_unknown"
                or row.currency not in (None, "USD")
            )
            or any(
                getattr(row, field) != getattr(baseline[source], field)
                for field in _RESTORED_FACTS
                if field not in {"currency", "currency_source"}
            )
            or (
                (row.currency, row.currency_source)
                != (baseline[source].currency, baseline[source].currency_source)
                and not (
                    baseline[source].currency_source == "legacy_unknown"
                    and baseline[source].currency in (None, "USD")
                    and (row.currency, row.currency_source)
                    == ("USD", "owner_confirmed")
                )
            )
            for source in members
            for row in (current[source],)
        ):
            continue
        original = detect(
            group(
                tuple(_evidence(row) for row in before if row.posted_date <= as_of),
                as_of,
            ),
            as_of,
            config,
        )
        claimed = [p for p in original if members.intersection(p.evidence_ids)]
        if (
            len(claimed) != 1
            or set(claimed[0].evidence_ids) != members
            or claimed[0].expected is not None
            or claimed[0].duplicate_keys
        ):
            continue
        if older_fallback_review and (
            any(
                baseline[source].currency_source != "legacy_unknown"
                or baseline[source].currency != "USD"
                for source in members
            )
            or stream.prediction_key != claimed[0].key
            or stream.kind != claimed[0].kind.value
            or stream.confidence != claimed[0].confidence.value
            or stream.frequency
            != (claimed[0].frequency.value if claimed[0].frequency else None)
            or stream.anchor != claimed[0].anchor
            or _prior_identity_conflict(stream.reasons)[0]
            or any(
                isinstance(reason, dict) and reason.get("code") == "release_review"
                for reason in stream.reasons or ()
            )
        ):
            # A persisted v2 review is compatible with this v3 identity only
            # when every member was reviewable by v2 and its saved detector
            # projection agrees with the current preapproval bank facts.
            # An old null-only or already-conflicted stream has no such proof.
            continue
        # When one candidate already owns exactly this current stream, normal
        # lineage matching needs no hint. A restored version may instead be
        # split across unchosen detector streams, including a single candidate
        # that claims two of them; the proved original identity takes priority.
        if len(parts) == 1 and current_owners == {stream_id}:
            return {}
        return dict.fromkeys(members, stream_id)
    return {}


async def _currency_review_pins(
    session: AsyncSession,
    owner_id: str,
    state: State,
    streams: Sequence[Stream],
    memberships: Sequence[Membership],
    current: dict[str, EvidenceRow],
    predictions: Sequence[Prediction],
    manual_pins: dict[str, str],
    excluded: set[str],
    as_of: date,
) -> dict[str, str]:
    """Recover independent review streams across unrelated owner decisions."""
    decisions = (
        await session.scalars(
            select(Decision)
            .where(
                Decision.owner_id == owner_id,
                Decision.version <= state.decision_version,
            )
            .order_by(Decision.version.desc())
        )
    ).all()
    latest_by_stream: dict[str, Decision] = {}
    for decision in decisions:
        latest_by_stream.setdefault(decision.stream_id, decision)
    hints: dict[str, str] = {}
    for stream_id, latest in latest_by_stream.items():
        if latest.action != "confirm_currency":
            continue
        review_versions: set[int] = set()
        for decision in decisions:
            if decision.stream_id != stream_id:
                continue
            if decision.action != "confirm_currency":
                break
            review_versions.add(decision.version)
        recovered = await _one_currency_review_pins(
            session,
            owner_id,
            state,
            streams,
            memberships,
            decisions,
            stream_id,
            review_versions,
            current,
            predictions,
            manual_pins,
            excluded,
            as_of,
        )
        if hints.keys() & recovered.keys():
            return {}
        hints.update(recovered)
    return hints


def _combine_owner_merges(
    predictions: Sequence[Prediction],
    pins: dict[str, str],
    excluded: set[str],
    by_source: dict,
    as_of: date,
) -> tuple[Prediction, ...]:
    """Refit a manual merge from canonical purchases before identity matching."""
    suppressed_keys = {
        prediction.key
        for prediction in predictions
        if set(prediction.evidence_ids) <= excluded
    }
    grouped: dict[str, list[Prediction]] = {}
    standalone: list[Prediction] = []
    for prediction in predictions:
        if prediction.key in suppressed_keys:
            continue
        targets = {pins[source] for source in prediction.evidence_ids if source in pins}
        if len(targets) == 1:
            grouped.setdefault(next(iter(targets)), []).append(prediction)
        else:
            standalone.append(prediction)
    for parts in grouped.values():
        part_keys = {part.key for part in parts}
        if any(
            set(part.duplicate_keys) - (part_keys | suppressed_keys) for part in parts
        ):
            # Another live duplicate remains disputed. A pin cannot silently
            # erase that warning or its withheld financial projection.
            standalone.extend(parts)
            continue
        if (
            len(parts) == 1
            and not excluded.intersection(parts[0].evidence_ids)
            and not set(parts[0].duplicate_keys).intersection(suppressed_keys)
        ):
            standalone.extend(parts)
            continue
        ids = {
            source_id
            for part in parts
            for source_id in part.evidence_ids
            if source_id not in excluded
        }
        rows = []
        for source_id in ids:
            rows.append(_evidence(by_source[source_id]))
        rows.sort(key=lambda row: (row.posted_date, row.id))
        if not rows:
            continue
        key = min(part.key for part in parts)
        candidate = Candidate(key, tuple(rows), (Reason("owner_merge"),))
        fit = best_fit(rows, as_of)
        judgment = assess(candidate, fit, (), as_of)
        standalone.append(
            Prediction(
                key,
                tuple(row.id for row in rows),
                judgment.kind,
                fit.frequency if fit else None,
                fit.anchor if fit else None,
                judgment.confidence,
                judgment.expected,
                judgment.next_date,
                candidate.reasons + judgment.reasons,
                (),
                parts[0].algorithm_version,
                parts[0].config_version,
            )
        )
    return tuple(sorted(standalone, key=lambda item: item.key))


async def _guard_corrected_merge_exclusions(
    session: AsyncSession,
    owner_id: str,
    state: State,
    merge_excluded: dict[str, int],
    renewed_excluded: set[str],
    raw_sources: set[str],
    current: dict[str, EvidenceRow],
) -> None:
    """A duplicate choice applies only while its original bank facts still hold."""
    sources = raw_sources.intersection(merge_excluded)
    if not sources:
        return
    decision_versions = {merge_excluded[source] for source in sources}
    edges = (
        await session.scalars(
            select(Lineage)
            .where(
                Lineage.owner_id == owner_id,
                Lineage.decision_version.in_(decision_versions),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    by_decision = {edge.decision_version: edge for edge in edges}
    if len(edges) != len(decision_versions) or len(by_decision) != len(edges):
        raise Conflict("excluded source merge proof unavailable")
    retired_ids = {edge.parent_id for edge in edges}
    closed = (
        await session.execute(
            select(Membership.stream_id, Membership.valid_to).where(
                Membership.owner_id == owner_id,
                Membership.stream_id.in_(retired_ids),
                Membership.valid_to.is_not(None),
            )
        )
    ).all()
    merge_generation: dict[str, int] = {}
    for stream_id, valid_to in closed:
        if valid_to is not None:
            merge_generation[stream_id] = max(
                merge_generation.get(stream_id, 0), valid_to
            )
    versions = (
        await session.scalars(
            select(EvidenceVersion)
            .where(
                EvidenceVersion.owner_id == owner_id,
                EvidenceVersion.source_id.in_(sources),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    by_source: dict[str, list[EvidenceVersion]] = {}
    for row in versions:
        by_source.setdefault(row.source_id, []).append(row)
    for source_id in sources:
        edge = by_decision[merge_excluded[source_id]]
        generation = merge_generation.get(edge.parent_id)
        if generation is None:
            raise Conflict("excluded source merge proof unavailable")
        rows = by_source.get(source_id, ())
        if source_id in renewed_excluded:
            # The owner choice opened a survivor Membership. A later processed
            # absence may close it, so use the last continuation of that
            # choice, never an older row from another Stream. An open row past
            # the processed generation is the choice itself: a sync arrived
            # before its drain. Its complete bank facts are the bound.
            renewed_members = (
                await session.scalars(
                    select(Membership)
                    .where(
                        Membership.owner_id == owner_id,
                        Membership.source_id == source_id,
                        Membership.valid_from > generation,
                    )
                    .order_by(Membership.valid_from.desc(), Membership.id.desc())
                )
            ).all()
            member = renewed_members[0] if renewed_members else None
            if (
                member is None
                or member.stream_id != edge.child_id
                or member.valid_to is not None
                and member.valid_to > state.processed_generation
            ):
                raise Conflict("excluded source renewal proof unavailable")
            generation = member.valid_from
        renewed = source_id in renewed_excluded
        baseline = [
            row
            for row in rows
            if (
                row.valid_from <= generation if renewed else row.valid_from < generation
            )
            and (
                row.valid_to is None
                or (
                    row.valid_to > generation if renewed else row.valid_to >= generation
                )
            )
        ]
        latest = [row for row in rows if row.id == current[source_id].version_id]
        if (
            len(baseline) != 1
            or len(latest) != 1
            or not _same_versioned_facts(latest[0], baseline[0])
        ):
            # The Source link persists for audit, but its current version may
            # describe a distinct plan. Keep this generation dirty for an
            # exact-version owner release or renewed exclusion.
            raise Conflict("excluded source evidence changed; owner review required")


async def _guard_changed_split_returns(
    session: AsyncSession,
    owner_id: str,
    prior_generation: int,
    decision_version: int,
    split_ids: set[str],
    excluded: set[str],
    memberships: Sequence[Membership],
    raw_sources: set[str],
    previous: dict[str, EvidenceRow],
    current: dict[str, EvidenceRow],
) -> None:
    """A split child cannot inherit consent from a changed return after absence.

    The immediately prior processed generation has no facts for an absent
    Source. Its latest historical Membership start proves one exact set of
    facts was reconciled to this split child. Later bank versions may have
    existed without ever being processed, so they cannot establish a new
    confirmation baseline.
    """
    returning = ((raw_sources & current.keys()) - previous.keys()) - excluded
    if not split_ids or not returning:
        return
    latest: dict[str, Membership] = {}
    for row in memberships:
        if row.source_id not in returning or row.valid_from > prior_generation:
            continue
        prior = latest.get(row.source_id)
        if prior is None or row.valid_from > prior.valid_from:
            latest[row.source_id] = row
    baselines: dict[int, dict[str, EvidenceRow]] = {}
    for source_id in sorted(returning):
        membership = latest.get(source_id)
        if membership is None or membership.stream_id not in split_ids:
            continue
        generation = membership.valid_from
        if generation not in baselines:
            baselines[generation] = {
                row.source_id: row
                for row in await load_evidence(
                    session,
                    owner_id,
                    generation,
                    decision_version=decision_version,
                )
            }
        baseline = baselines[generation].get(source_id)
        if baseline is None or not _same_versioned_facts(current[source_id], baseline):
            raise Conflict("split source evidence changed; owner review required")


def _unique_future_split_target(
    source: EvidenceRow,
    pinned_rows: dict[str, list[EvidenceRow]],
    as_of: date,
    algorithm_version: str,
    config_version: str,
) -> str | None:
    """Choose a child only from one current raw merchant and cadence phase."""
    compatible = []
    for target_id, rows in pinned_rows.items():
        if len(rows) < 2:
            continue
        old_merchant = _merchant_key(rows)
        if old_merchant is None or _merchant_key((*rows, source)) != old_merchant:
            continue
        prior = _split_prediction(
            "split-prior", tuple(rows), as_of, algorithm_version, config_version
        )
        if prior.expected is None or prior.frequency is None or prior.anchor is None:
            continue
        price_delta = abs(source.amount_cents - prior.expected.cents)
        if (
            source.currency != prior.expected.currency
            or source.currency_source not in ("explicit", "owner_confirmed")
            or source.amount_cents <= 0
            or (price_delta > 50 and price_delta * 20 > prior.expected.cents)
        ):
            # One out-of-band step may be provisional, even if the detector
            # refit has a non-null expected amount. It cannot establish a
            # confirmed child's next price or identify a new split member.
            continue
        new_slot = _slot_index(prior.anchor, prior.frequency, source.posted_date)
        occupied = {
            _slot_index(prior.anchor, prior.frequency, row.posted_date) for row in rows
        }
        if new_slot is None or new_slot in occupied or None in occupied:
            continue
        proposed = _split_prediction(
            "split-future",
            (*rows, source),
            as_of,
            algorithm_version,
            config_version,
        )
        if (
            proposed.expected is not None
            and proposed.frequency == prior.frequency
            and proposed.anchor == prior.anchor
            and proposed.expected.currency == prior.expected.currency
        ):
            compatible.append(target_id)
    return compatible[0] if len(compatible) == 1 else None


def _proved_split_slot_replacement(
    source: EvidenceRow,
    target_id: str,
    prior_rows: list[EvidenceRow],
    excluded_prior_targets: dict[str, str],
    by_source: dict[str, EvidenceRow],
    as_of: date,
    algorithm_version: str,
    config_version: str,
) -> bool:
    """Use an excluded prior purchase only as proof of one canonical slot."""
    removed = [
        by_source[source_id]
        for source_id, prior_target in excluded_prior_targets.items()
        if prior_target == target_id and source_id in by_source
    ]
    if len(removed) != 1 or len(prior_rows) < 2:
        return False
    old = removed[0]
    prior_merchant = _merchant_key((*prior_rows, old))
    if prior_merchant is None:
        return False
    previous = _split_prediction(
        "split-replaced-prior",
        (*prior_rows, old),
        as_of,
        algorithm_version,
        config_version,
    )
    if (
        previous.expected is None
        or previous.frequency is None
        or previous.anchor is None
    ):
        return False
    old_slot = _slot_index(previous.anchor, previous.frequency, old.posted_date)
    if (
        old_slot is None
        or _slot_index(previous.anchor, previous.frequency, source.posted_date)
        != old_slot
        or old.card_id != source.card_id
        or source.amount_cents <= 0
        or source.currency != previous.expected.currency
        or source.currency_source not in ("explicit", "owner_confirmed")
        or _merchant_key((*prior_rows, old, source)) != prior_merchant
    ):
        return False
    delta = abs(source.amount_cents - previous.expected.cents)
    if delta > 50 and delta * 20 > previous.expected.cents:
        return False
    current = _split_prediction(
        "split-replaced-current",
        (*prior_rows, source),
        as_of,
        algorithm_version,
        config_version,
    )
    return bool(
        current.expected is not None
        and current.frequency == previous.frequency
        and current.anchor == previous.anchor
        and current.expected.currency == previous.expected.currency
    )


def _partition_owner_splits(
    predictions: Sequence[Prediction],
    pins: dict[str, str],
    excluded: set[str],
    explicit_new_pins: set[str],
    excluded_prior_targets: dict[str, str],
    by_source: dict[str, EvidenceRow],
    as_of: date,
    split_families: tuple[frozenset[str], ...],
) -> tuple[Prediction, ...]:
    """Refit each pinned child of one raw grouped detector candidate."""
    result = []
    for prediction in predictions:
        targets = {
            pins[source_id]
            for source_id in prediction.evidence_ids
            if source_id in pins
        }
        future_sources = sorted(
            (source for source in prediction.evidence_ids if source not in pins),
            key=lambda source: (by_source[source].posted_date, source),
        )
        split_targets = set().union(*split_families) if split_families else set()
        if not targets or (
            len(targets) == 1
            and (not future_sources or not targets.intersection(split_targets))
            and not explicit_new_pins.intersection(prediction.evidence_ids)
        ):
            result.append(prediction)
            continue
        related = [family for family in split_families if targets <= family]
        if (
            not related
            or prediction.algorithm_version != ALGORITHM_VERSION
            or excluded.intersection(prediction.evidence_ids)
            or prediction.duplicate_keys
            or (
                explicit_new_pins.intersection(prediction.evidence_ids)
                and len(related) != 1
            )
        ):
            raise Conflict("split has uncertain future source or duplicate")
        if future_sources:
            if len(related) != 1:
                raise Conflict("split has uncertain future source or duplicate")
            pinned_rows = {
                target_id: [
                    by_source[source_id]
                    for source_id, target in pins.items()
                    if target == target_id and source_id in by_source
                ]
                for target_id in related[0]
            }
            for source_id in future_sources:
                target_id = _unique_future_split_target(
                    by_source[source_id],
                    pinned_rows,
                    as_of,
                    prediction.algorithm_version,
                    prediction.config_version,
                )
                if target_id is None or (
                    len(targets) == 1 and target_id not in targets
                ):
                    raise Conflict("split has uncertain future source or duplicate")
                pins[source_id] = target_id
                pinned_rows[target_id].append(by_source[source_id])
        if len(targets) == 1 and not explicit_new_pins.intersection(
            prediction.evidence_ids
        ):
            result.append(prediction)
            continue
        for target_id in sorted(targets):
            rows = tuple(
                by_source[source_id]
                for source_id in prediction.evidence_ids
                if pins[source_id] == target_id
            )
            fitted = _split_prediction(
                f"{prediction.key}:owner-split:{target_id}",
                rows,
                as_of,
                prediction.algorithm_version,
                prediction.config_version,
            )
            chosen = explicit_new_pins.intersection(fitted.evidence_ids)
            if chosen:
                previous = {
                    child_id: [
                        by_source[source_id]
                        for source_id, child_id_for_source in pins.items()
                        if child_id_for_source == child_id
                        and source_id in by_source
                        and source_id not in explicit_new_pins
                    ]
                    for child_id in related[0]
                }
                for source_id in sorted(chosen):
                    proved = _unique_future_split_target(
                        by_source[source_id],
                        previous,
                        as_of,
                        prediction.algorithm_version,
                        prediction.config_version,
                    )
                    if proved != target_id and not _proved_split_slot_replacement(
                        by_source[source_id],
                        target_id,
                        previous[target_id],
                        excluded_prior_targets,
                        by_source,
                        as_of,
                        prediction.algorithm_version,
                        prediction.config_version,
                    ):
                        fitted = replace(
                            fitted,
                            confidence=Confidence.POSSIBLE,
                            expected=None,
                            next_date=None,
                            reasons=fitted.reasons + (Reason("identity_conflict"),),
                        )
                        break
                    previous[target_id].append(by_source[source_id])
            result.append(fitted)
    return tuple(sorted(result, key=lambda item: item.key))


def _refit_after_split_exclusions(
    predictions: Sequence[Prediction],
    evidence: Sequence[EvidenceRow],
    excluded: set[str],
    pins: dict[str, str],
    prior_family_sources: set[str],
    active_split_ids: set[str],
    as_of: date,
) -> tuple[Prediction, ...]:
    """Re-detect raw facts after an explicit split exclusion removes a charge."""
    affected = any(
        excluded.intersection(part.evidence_ids)
        and (set(part.evidence_ids) & (set(pins) | prior_family_sources))
        for part in predictions
    )
    if not affected:
        return tuple(predictions)
    if not active_split_ids or not predictions:
        raise Conflict("split exclusion has no live family")
    revision = {(part.algorithm_version, part.config_version) for part in predictions}
    if len(revision) != 1 or next(iter(revision))[0] != ALGORITHM_VERSION:
        raise Conflict("split exclusion needs current detection revision")
    _, config_version = next(iter(revision))
    config = DetectionConfig(version=config_version)
    posted = tuple(_evidence(row) for row in evidence if row.posted_date <= as_of)
    canonical = detect(group(posted, as_of), as_of, config)
    if tuple(sorted(canonical, key=lambda item: item.key)) != tuple(
        sorted(predictions, key=lambda item: item.key)
    ):
        raise Conflict("split exclusion needs current raw predictions")
    remaining = tuple(row for row in posted if row.id not in excluded)
    return detect(group(remaining, as_of), as_of, config)


async def _locked_state(session: AsyncSession, owner_id: str) -> State:
    # UPDATE, including a no-op, acquires SQLite's writer lock before any
    # identity or decision read. The caller still owns commit or rollback.
    identifier = await session.scalar(
        update(State)
        .where(State.owner_id == owner_id)
        .values(processed_generation=State.processed_generation)
        .returning(State.id)
    )
    if identifier is None:
        raise NotFound("owner subscription state unavailable")
    state = await session.get(State, (owner_id, identifier))
    assert state is not None
    # expire_on_commit=False keeps earlier request objects in the identity
    # map. The no-op UPDATE locks the writer, but does not refresh that cache.
    await session.refresh(state)
    return state


def _erase_prediction(stream: Stream) -> bool:
    """Remove source-derived projection fields after their evidence is purged."""
    fields = (
        "prediction_key",
        "kind",
        "confidence",
        "frequency",
        "anchor",
        "next_date",
        "expected_cents",
        "expected_currency",
        "reasons",
        "duplicate_keys",
    )
    changed = any(getattr(stream, field) is not None for field in fields)
    for field in fields:
        setattr(stream, field, None)
    return changed


async def reconcile(
    session: AsyncSession,
    owner_id: str,
    generation: int,
    as_of: date,
    predictions: Sequence[Prediction],
) -> tuple[StreamVersion, ...]:
    """Persist one owner-generation projection without creating decisions.

    The caller supplies cutoff-limited predictions. The writer lock prevents a
    sync or owner choice from changing inputs until this transaction commits.
    """
    state = await _locked_state(session, owner_id)
    if state.generation != generation:
        raise Conflict("evidence generation changed")
    if state.processed_date is not None and as_of < state.processed_date:
        raise Conflict("processed date advanced")
    latest_assignment = (
        select(
            Assignment.source_id,
            func.max(Assignment.decision_version).label("version"),
        )
        .where(Assignment.owner_id == owner_id)
        .group_by(Assignment.source_id)
        .subquery()
    )
    # Every source's current correction must be effective. An unrelated later
    # choice cannot hide a pending reset and revive the consent it cleared.
    if (
        await session.scalar(
            select(Decision.id)
            .join(latest_assignment, latest_assignment.c.version == Decision.version)
            .where(
                Decision.owner_id == owner_id,
                Decision.action == "edit",
                Decision.effective_date > as_of,
            )
            .limit(1)
        )
        is not None
    ):
        raise Conflict("released correction date is not yet effective")
    versions = {(p.algorithm_version, p.config_version) for p in predictions}
    if len(versions) > 1:
        raise ValueError("mixed prediction revisions")
    by_key = {p.key: p for p in predictions}
    if len(by_key) != len(predictions):
        raise ValueError("duplicate prediction key")
    evidence = await load_evidence(
        session, owner_id, generation, decision_version=state.decision_version
    )
    by_source = {row.source_id: row for row in evidence if row.posted_date <= as_of}
    for prediction in predictions:
        if (
            not prediction.evidence_ids
            or not set(prediction.evidence_ids) <= by_source.keys()
        ):
            raise ValueError("prediction refers to unavailable owner evidence")
    assigned_sources = [source for p in predictions for source in p.evidence_ids]
    if len(set(assigned_sources)) != len(assigned_sources):
        raise ValueError("one source belongs to multiple predictions")
    streams = list(
        (
            await session.scalars(
                select(Stream)
                .where(Stream.owner_id == owner_id)
                .order_by(Stream.id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    stream_by_id = {stream.id: stream for stream in streams}
    all_memberships = list(
        (
            await session.scalars(
                select(Membership)
                .where(Membership.owner_id == owner_id)
                .order_by(Membership.valid_from, Membership.id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    prior_generation = state.processed_generation
    memberships = [row for row in all_memberships if row.valid_to is None]
    membership_by_source = {row.source_id: row for row in memberships}
    history_members: dict[str, set[str]] = {stream.id: set() for stream in streams}
    for row in all_memberships:
        history_members[row.stream_id].add(row.source_id)
    prior_sources: dict[str, set[str]] = {stream.id: set() for stream in streams}
    for row in all_memberships:
        if row.valid_from <= prior_generation and (
            row.valid_to is None or prior_generation < row.valid_to
        ):
            prior_sources[row.stream_id].add(row.source_id)
    for stream in streams:
        if prior_sources[stream.id]:
            continue
        old = [
            row
            for row in all_memberships
            if row.stream_id == stream.id and row.valid_from <= prior_generation
        ]
        if old:
            latest_start = max(row.valid_from for row in old)
            prior_sources[stream.id] = {
                row.source_id
                for row in old
                if row.valid_from == latest_start
                and row.source_id not in membership_by_source
            }
    # Use the versions visible at the last completed generation. A correction
    # in this generation must not overwrite the prior merchant/card identity.
    # load_evidence also excludes disconnected banks but includes retired cards
    # of active banks.
    prior_evidence = await load_evidence(
        session, owner_id, prior_generation, decision_version=state.decision_version
    )
    prior_day = state.processed_date or as_of
    history_by_source = {
        row.source_id: row for row in prior_evidence if row.posted_date <= prior_day
    }
    (
        pins,
        excluded,
        merge_excluded,
        manually_assigned,
        released,
        renewed_excluded,
    ) = await _pins(session, owner_id)
    released_baselines: dict[int, dict[str, EvidenceRow]] = {}
    # A release keeps the old Membership interval for audit. It no longer
    # claims the merge survivor's identity; a new review stream may own it.
    for source_id, old_survivor in released.items():
        if old_survivor in prior_sources:
            prior_sources[old_survivor].discard(source_id)
        # The immediately preceding generation may contain no source at all.
        # Bind the released choice to the last reviewed Membership instead;
        # the pre-merge retired stream is not a reviewed release baseline.
        reviewed = [
            row
            for row in all_memberships
            if row.source_id == source_id
            and row.stream_id != old_survivor
            and row.valid_from <= generation
            and (review_stream := stream_by_id.get(row.stream_id)) is not None
            and review_stream.status != "merged"
        ]
        if not reviewed or source_id not in by_source:
            continue
        baseline_generation = max(row.valid_from for row in reviewed)
        if baseline_generation not in released_baselines:
            released_baselines[baseline_generation] = {
                row.source_id: row
                for row in await load_evidence(
                    session,
                    owner_id,
                    baseline_generation,
                    decision_version=state.decision_version,
                )
            }
        baseline = released_baselines[baseline_generation].get(source_id)
        if baseline is None or not _same_versioned_facts(
            baseline, by_source[source_id]
        ):
            # A later correction, including one after disappearance, needs an
            # exact owner choice before old review consent can count its money.
            raise Conflict("released source evidence changed")
        pins[source_id] = max(reviewed, key=lambda row: row.valid_from).stream_id
    prior_expected = _prior_detected_expected(
        prior_evidence, prior_day, state.config_version or "1"
    )
    priors = [
        Prior(
            stream.id,
            stream.prediction_key,
            frozenset(prior_sources[stream.id]),
            StreamKind(stream.kind) if stream.kind else None,
            Frequency(stream.frequency) if stream.frequency else None,
            prior_expected.get(frozenset(prior_sources[stream.id])),
            max(
                (
                    history_by_source[source].posted_date
                    for source in prior_sources[stream.id]
                    if source in history_by_source
                ),
                default=None,
            ),
            stream.anchor,
            max(
                (
                    history_by_source[source]
                    for source in prior_sources[stream.id]
                    if source in history_by_source
                ),
                key=lambda row: (row.posted_date, row.source_id),
                default=None,
            ).card_id
            if any(source in history_by_source for source in prior_sources[stream.id])
            else None,
            _merchant_key(
                [
                    history_by_source[source]
                    for source in prior_sources[stream.id]
                    if source in history_by_source
                ]
            ),
        )
        for stream in streams
        if stream.status != "merged"
    ]
    await _guard_corrected_merge_exclusions(
        session,
        owner_id,
        state,
        merge_excluded,
        renewed_excluded,
        set(assigned_sources),
        by_source,
    )
    pins.update(
        await _currency_review_pins(
            session,
            owner_id,
            state,
            streams,
            all_memberships,
            by_source,
            predictions,
            pins,
            excluded,
            as_of,
        )
    )
    split_edges = (
        await session.execute(
            select(Lineage.parent_id, Lineage.child_id, Lineage.decision_version)
            .join(
                Decision,
                and_(
                    Decision.owner_id == Lineage.owner_id,
                    Decision.version == Lineage.decision_version,
                    Decision.stream_id == Lineage.parent_id,
                    Decision.action == "split",
                ),
            )
            .where(Lineage.owner_id == owner_id)
        )
    ).all()
    families: dict[tuple[str, int], set[str]] = {}
    for parent_id, child_id, decision_version in split_edges:
        families.setdefault((parent_id, decision_version), {parent_id}).add(child_id)
    active_split_ids = (
        set().union(*families.values())
        & {stream.id for stream in streams if stream.status != "merged"}
        if families
        else set()
    )
    await _guard_changed_split_returns(
        session,
        owner_id,
        prior_generation,
        state.decision_version,
        active_split_ids,
        excluded,
        all_memberships,
        set(assigned_sources),
        history_by_source,
        by_source,
    )
    for source_id, membership in membership_by_source.items():
        if (
            source_id not in manually_assigned
            and source_id in by_source
            and membership.stream_id in active_split_ids
            and membership.valid_from <= prior_generation
        ):
            # A prior successful automatic continuation is a local identity
            # hint, not a manual Assignment. Keep its child on a correction.
            pins[source_id] = membership.stream_id
    historical_split_sources = {
        row.source_id
        for row in all_memberships
        if row.stream_id in active_split_ids and row.valid_from <= prior_generation
    }
    explicit_new_pins = {
        source_id
        for source_id in manually_assigned
        if source_id in pins
        and source_id not in historical_split_sources
        and pins[source_id] in active_split_ids
    }
    split_members = historical_split_sources
    excluded_prior_targets = {
        source_id: membership.stream_id
        for source_id, membership in membership_by_source.items()
        if source_id in excluded and membership.stream_id in active_split_ids
    }
    split_inputs = _refit_after_split_exclusions(
        predictions,
        evidence,
        excluded,
        pins,
        split_members,
        active_split_ids,
        as_of,
    )
    effective_predictions = _combine_owner_merges(
        _partition_owner_splits(
            split_inputs,
            pins,
            excluded,
            explicit_new_pins,
            excluded_prior_targets,
            by_source,
            as_of,
            tuple(frozenset(ids) for ids in families.values()),
        ),
        pins,
        excluded,
        by_source,
        as_of,
    )
    for prediction in effective_predictions:
        sources = set(prediction.evidence_ids)
        released_sources = sources.intersection(released)
        if not released_sources:
            continue
        survivors = {released[source] for source in released_sources}
        if len(survivors) != 1 or any(
            source in pins or source in excluded
            for source in sources - released_sources
        ):
            raise Conflict("released duplicate rejoined another plan")
        survivor_id = next(iter(survivors))
        canonical = [
            by_source[source]
            for source, target in pins.items()
            if target == survivor_id and source in by_source
        ]
        chosen = [identify(_evidence(by_source[source])) for source in sources]
        original = [identify(_evidence(row)) for row in canonical]
        # Kept charges can disappear or lose their bank after a release. Only
        # visible ones can be counted twice, so compare against those alone.
        if (
            any(merchant is None for merchant in (*chosen, *original))
            or len({merchant.key for merchant in chosen if merchant}) != 1
            or len({merchant.key for merchant in original if merchant}) > 1
            or any(
                current.key == prior.key
                or (current.entity_id and current.entity_id == prior.entity_id)
                or (current.name and current.name == prior.name)
                for current in chosen
                for prior in original
                if current and prior
            )
        ):
            raise Conflict("released duplicate rejoined canonical merchant")
    effective_by_key = {
        prediction.key: prediction for prediction in effective_predictions
    }
    merchant_keys = {
        prediction.key: key
        for prediction in effective_predictions
        if (
            key := _merchant_key(
                [by_source[source] for source in prediction.evidence_ids]
            )
        )
        is not None
    }
    mixed_merchants = {
        prediction.key
        for prediction in effective_predictions
        if _mixed_merchants([by_source[source] for source in prediction.evidence_ids])
    }
    matches = match_streams(
        effective_predictions,
        priors,
        pins=pins,
        predecessors={
            row.source_id: row.predecessor_id for row in evidence if row.predecessor_id
        },
        first_posted={
            p.key: min(by_source[source_id].posted_date for source_id in p.evidence_ids)
            for p in effective_predictions
        },
        first_card={
            p.key: min(
                (by_source[source_id] for source_id in p.evidence_ids),
                key=lambda row: (row.posted_date, row.source_id),
            ).card_id
            for p in effective_predictions
        },
        merchant_keys=merchant_keys,
    )
    banks = {
        row.id: row
        for row in (
            await session.scalars(
                select(BankConnection)
                .where(BankConnection.owner_id == owner_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    decisions = await _latest_decisions(session, owner_id, as_of)
    desired: dict[str, str] = {}
    affected: set[str] = set()
    baseline_cache: dict[int, dict[str, EvidenceRow]] = {}
    for match in matches:
        prediction = effective_by_key[match.prediction_key]
        stream = stream_by_id.get(match.stream_id) if match.stream_id else None
        had_conflict, baseline_marker = _prior_identity_conflict(
            stream.reasons if stream else None
        )
        baseline_generation = baseline_marker[0] if baseline_marker else None
        sources = set(prediction.evidence_ids)
        released_review = bool(sources.intersection(released))
        if (
            released_review
            and stream is not None
            and stream.id in set(released.values())
        ):
            raise Conflict("released duplicate still claims merge survivor")
        release_confirmed = bool(
            released_review
            and stream is not None
            and (choice := decisions.get(stream.id)) is not None
            and choice.confirmed
            and choice.confirmed_frequency is not None
            and is_supported_currency(choice.confirmed_currency)
            and type(choice.confirmed_anchor) is date
        )
        # An exact choice over every source replaces the prior identity. The
        # review marker below already withholds money until confirmation.
        awaiting_review = (
            released_review and not release_confirmed and sources <= released.keys()
        )
        restored = False
        if (
            stream is not None
            and had_conflict
            and baseline_generation is not None
            and baseline_generation < generation
            and baseline_marker[1] == prediction.algorithm_version == ALGORITHM_VERSION
            and baseline_marker[2] == prediction.config_version
            and match.prediction_key not in mixed_merchants
            and not excluded.intersection(sources)
            and _members_at(all_memberships, stream.id, baseline_generation) == sources
        ):
            if baseline_generation not in baseline_cache:
                baseline_cache[baseline_generation] = {
                    row.source_id: row
                    for row in await load_evidence(
                        session,
                        owner_id,
                        baseline_generation,
                        decision_version=state.decision_version,
                    )
                }
            baseline_rows = baseline_cache[baseline_generation]
            restored = all(
                source_id in baseline_rows
                and _same_versioned_facts(
                    by_source[source_id], baseline_rows[source_id]
                )
                for source_id in sources
            )
            if restored:
                # The caller's prediction must still be reproducible from the
                # exact clean bank facts. A model/config change or a forged
                # candidate cannot inherit an older stream's eligibility.
                prior_rows = tuple(
                    _evidence(baseline_rows[source_id]) for source_id in sorted(sources)
                )
                restored = prediction in detect(
                    group(prior_rows, as_of),
                    as_of,
                    DetectionConfig(version=prediction.config_version),
                )
        identity_conflict = (
            bool(
                (match.conflicts or match.prediction_key in mixed_merchants)
                or (
                    had_conflict and not all(source_id in pins for source_id in sources)
                )
            )
            and not restored
            and not awaiting_review
        )
        if identity_conflict or excluded.intersection(prediction.evidence_ids):
            code = "identity_conflict" if identity_conflict else "manual_exclusion"
            marker = baseline_marker if had_conflict else None
            if (
                marker is None
                and stream is not None
                and not had_conflict
                and identity_conflict
                and state.algorithm_version
                == prediction.algorithm_version
                == ALGORITHM_VERSION
                and state.config_version == prediction.config_version
                and _members_at(all_memberships, stream.id, prior_generation) == sources
                and sources <= history_by_source.keys()
            ):
                # The stream was clean at this committed generation. Preserve
                # only its generation, never source text, for a strict rollback
                # proof if the bank later restores every original fact.
                marker = (
                    prior_generation,
                    state.algorithm_version,
                    state.config_version,
                )
            reason = (
                Reason(
                    code,
                    (
                        ("baseline_generation", marker[0]),
                        ("baseline_algorithm_version", marker[1]),
                        ("baseline_config_version", marker[2]),
                    ),
                )
                if code == "identity_conflict" and marker is not None
                else Reason(code)
            )
            prediction = replace(
                prediction,
                confidence=Confidence.POSSIBLE,
                expected=None,
                next_date=None,
                reasons=prediction.reasons + (reason,),
            )
        if released_review and not release_confirmed:
            # Release is a request to review corrected evidence, not consent
            # to count a second recurring plan. Confirmation is separate.
            prediction = replace(
                prediction,
                confidence=Confidence.POSSIBLE,
                expected=None,
                next_date=None,
                reasons=prediction.reasons + (Reason("release_review"),),
            )
        if stream is None:
            stream = Stream(owner_id=owner_id, id=new_id())
            session.add(stream)
            streams.append(stream)
            stream_by_id[stream.id] = stream
        source_rows = [by_source[source_id] for source_id in prediction.evidence_ids]
        bank_rows = [banks.get(row.connection_id) for row in source_rows]
        ready = all(
            bank is not None
            and bank.lifecycle_status == "active"
            and not bank.last_error_code
            for bank in bank_rows
        )
        coverage = [
            bank.last_successful_sync_at.astimezone(ZoneInfo("America/New_York")).date()
            for bank in bank_rows
            if bank and bank.last_successful_sync_at
        ]
        covered_through = min(coverage) if len(coverage) == len(bank_rows) else None
        link = Link(
            stream.id,
            prediction.key,
            prediction.evidence_ids,
            max(row.posted_date for row in source_rows),
            covered_through,
            ready,
        )
        resolved = resolve(
            (prediction,),
            (_settings(decisions.get(stream.id), stream.id),),
            (link,),
            as_of,
        )[0]
        status = resolved.lifecycle.value
        if status == "dismissed":
            status = lifecycle(
                LifecycleEvidence(
                    prediction.anchor,
                    prediction.frequency,
                    link.last_posted,
                    link.covered_through,
                    ready,
                ),
                as_of,
            ).value
        data = {
            "status": status,
            "prediction_key": prediction.key,
            "kind": prediction.kind.value,
            "confidence": prediction.confidence.value,
            "frequency": prediction.frequency.value if prediction.frequency else None,
            "anchor": prediction.anchor,
            # A forward estimate is usable only with a non-null safe date,
            # active status, and supported amount. Downstream readers must
            # also fence this projection to State.processed_date/generation.
            "next_date": resolved.next_date if resolved.included else None,
            "expected_cents": resolved.expected.cents if resolved.expected else None,
            "expected_currency": resolved.expected.currency
            if resolved.expected
            else None,
            "reasons": _reason_json(resolved.reasons),
            "duplicate_keys": list(prediction.duplicate_keys),
        }
        if any(getattr(stream, key) != value for key, value in data.items()):
            for key, value in data.items():
                setattr(stream, key, value)
            stream.version = (stream.version or 0) + 1
        affected.add(stream.id)
        for source_id in prediction.evidence_ids:
            if source_id in desired:
                raise ValueError("one source belongs to multiple predictions")
            desired[source_id] = stream.id
    for stream in streams:
        if stream.id in affected:
            continue
        has_history = any(
            source in history_by_source for source in history_members[stream.id]
        )
        if stream.status == "merged":
            if not has_history and _erase_prediction(stream):
                stream.version += 1
            continue
        choice = _settings(decisions.get(stream.id), stream.id)
        canceled = choice.canceled_on is not None and choice.canceled_on <= as_of
        if canceled:
            changed = stream.status != "canceled" or stream.next_date is not None
            stream.status = "canceled"
            stream.next_date = None
            if not has_history and _erase_prediction(stream):
                changed = True
            if changed:
                stream.version += 1
            continue
        changed = stream.status != "unsupported" or stream.next_date is not None
        stream.status = "unsupported"
        stream.next_date = None
        if not has_history:
            changed = _erase_prediction(stream) or changed
        if changed:
            stream.version += 1
    # A manually suppressed duplicate remains linked for review and audit,
    # while its charge cannot produce another forecast or active stream.
    for source_id in excluded:
        membership = membership_by_source.get(source_id)
        if (
            source_id in by_source
            and membership
            and membership.stream_id in stream_by_id
        ):
            desired[source_id] = membership.stream_id
    for source_id, membership in membership_by_source.items():
        if desired.get(source_id) != membership.stream_id:
            if membership.valid_from >= generation:
                raise Conflict("membership changed within one generation")
            membership.valid_to = generation
    await session.flush()
    for source_id, stream_id in desired.items():
        existing = membership_by_source.get(source_id)
        if existing is None or existing.stream_id != stream_id:
            session.add(
                Membership(
                    owner_id=owner_id,
                    source_id=source_id,
                    stream_id=stream_id,
                    valid_from=generation,
                )
            )
    state.processed_generation = generation
    state.processed_date = as_of
    state.algorithm_version = next(iter(versions))[0] if versions else ALGORITHM_VERSION
    state.config_version = next(iter(versions))[1] if versions else state.config_version
    await session.flush()
    return tuple(
        StreamVersion(
            row.id, row.version, row.status, row.prediction_key, state.decision_version
        )
        for row in sorted(streams, key=lambda item: item.id)
    )


async def apply_decision(
    session: AsyncSession, owner_id: str, command: DecisionCommand
) -> tuple[StreamVersion, ...]:
    """Append a fenced owner choice through the evidence-bound decision writer."""
    try:
        return await _apply_decision(session, owner_id, command)
    except DecisionConflict as exc:
        raise Conflict(str(exc)) from exc
    except DecisionNotFound as exc:
        raise NotFound(str(exc)) from exc


async def apply_split_source_resolution(
    session: AsyncSession,
    owner_id: str,
    command: SplitSourceResolutionCommand,
) -> StreamVersion:
    """Record one exact owner pin or exclusion while a split awaits a drain."""
    try:
        return await _apply_split_source_resolution(session, owner_id, command)
    except DecisionConflict as exc:
        raise Conflict(str(exc)) from exc
    except DecisionNotFound as exc:
        raise NotFound(str(exc)) from exc


async def apply_merge_exclusion_release(
    session: AsyncSession, owner_id: str, command: ResolveMergeExclusionCommand
) -> StreamVersion:
    """Release corrected duplicate versions for a separate money-null review."""
    try:
        return await _apply_merge_exclusion_release(session, owner_id, command)
    except DecisionConflict as exc:
        raise Conflict(str(exc)) from exc
    except DecisionNotFound as exc:
        raise NotFound(str(exc)) from exc


async def apply_released_correction(
    session: AsyncSession, owner_id: str, command: ResolveReleasedCorrectionCommand
) -> tuple[StreamVersion, StreamVersion]:
    """Rereview changed release evidence or restore an exact old duplicate."""
    try:
        return await _apply_released_correction(session, owner_id, command)
    except DecisionConflict as exc:
        raise Conflict(str(exc)) from exc
    except DecisionNotFound as exc:
        raise NotFound(str(exc)) from exc
