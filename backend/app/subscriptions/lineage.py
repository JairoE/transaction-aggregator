"""Stable stream matching and explicit lineage guards."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Mapping, Sequence

from app.reporting.domain import Confidence, Frequency, Money, StreamKind

from .detection import Prediction
from .cadence import slot_at
from .grouping import compatible_price


type MerchantKey = tuple[str | None, str, str]


@dataclass(frozen=True, slots=True)
class Prior:
    stream_id: str
    prediction_key: str | None
    evidence_ids: frozenset[str]
    kind: StreamKind | None = None
    frequency: Frequency | None = None
    expected: Money | None = None
    last_posted: date | None = None
    anchor: date | None = None
    card_id: str | None = None
    merchant_key: MerchantKey | None = None


@dataclass(frozen=True, slots=True)
class Match:
    prediction_key: str
    stream_id: str | None
    conflicts: tuple[str, ...] = ()


def _compatible(prediction: Prediction, prior: Prior) -> bool:
    if prediction.kind != prior.kind or prediction.frequency != prior.frequency:
        return False
    if prediction.expected is None or prior.expected is None:
        return False
    if prediction.expected.currency != prior.expected.currency:
        return False
    return compatible_price(prior.expected.cents, prediction.expected.cents)


def _card_continuation(
    prediction: Prediction,
    prior: Prior,
    first_posted: date | None,
    card_id: str | None,
    merchant_key: MerchantKey | None,
) -> bool:
    if (
        first_posted is None
        or card_id is None
        or prior.card_id is None
        or card_id == prior.card_id
        or prior.last_posted is None
        or prior.anchor is None
        or prior.frequency is None
        or first_posted <= prior.last_posted
        or merchant_key is None
        or prior.merchant_key is None
        or merchant_key != prior.merchant_key
        or not _compatible(prediction, prior)
    ):
        return False
    drift = (
        2
        if prior.frequency in (Frequency.WEEKLY, Frequency.BIWEEKLY)
        else 7
        if prior.frequency is Frequency.ANNUAL
        else 4
    )
    last_index = None
    first_index = None
    for index in range(10_000):
        try:
            slot = slot_at(prior.anchor, prior.frequency, index)
        except (OverflowError, ValueError):
            break
        if abs((slot - prior.last_posted).days) <= drift:
            last_index = index
        if abs((slot - first_posted).days) <= drift:
            first_index = index
        if slot > first_posted + timedelta(days=drift):
            break
    return (
        last_index is not None
        and first_index is not None
        and first_index - last_index in (1, 2)
    )


def _contradictory(
    prediction: Prediction, prior: Prior, merchant_key: MerchantKey | None
) -> bool:
    """Keep a proven ID while reviewing unsupported identity or money changes."""
    retained = bool(prior.evidence_ids.intersection(prediction.evidence_ids))
    settled_price_step = (
        retained
        and bool(set(prediction.evidence_ids).difference(prior.evidence_ids))
        and prediction.confidence is Confidence.HIGH
        and any(reason.code == "price_step_sustained" for reason in prediction.reasons)
    )
    if not retained and prior.kind is not None and prediction.kind != prior.kind:
        return True
    if (
        prior.frequency is not None
        and prediction.frequency is not None
        and prior.frequency != prediction.frequency
    ):
        return True
    if prior.expected is not None and prediction.expected is not None:
        if prior.expected.currency != prediction.expected.currency or (
            not settled_price_step
            and not compatible_price(prior.expected.cents, prediction.expected.cents)
        ):
            return True
    return (
        prior.merchant_key is not None
        and merchant_key is not None
        and prior.merchant_key != merchant_key
    )


def match_streams(
    predictions: Sequence[Prediction],
    priors: Sequence[Prior],
    *,
    pins: Mapping[str, str] | None = None,
    predecessors: Mapping[str, str] | None = None,
    first_posted: Mapping[str, date] | None = None,
    first_card: Mapping[str, str] | None = None,
    merchant_keys: Mapping[str, MerchantKey] | None = None,
) -> tuple[Match, ...]:
    """Reuse only a mutually unique source or explicit replacement match.

    A hint key alone never gives a stream its durable identity. Ambiguous
    many-to-one or one-to-many overlaps mint fresh IDs and leave old decisions.
    """
    pins = pins or {}
    predecessors = predecessors or {}
    first_posted = first_posted or {}
    first_card = first_card or {}
    merchant_keys = merchant_keys or {}
    prior_by_id = {item.stream_id: item for item in priors}
    if len(prior_by_id) != len(priors):
        raise ValueError("duplicate prior stream")
    if len({item.key for item in predictions}) != len(predictions):
        raise ValueError("duplicate prediction key")
    source_claims: dict[str, set[str]] = {}
    for prior in priors:
        for evidence_id in prior.evidence_ids:
            source_claims.setdefault(evidence_id, set()).add(prior.stream_id)
    candidates: dict[str, set[str]] = {}
    contradictions: dict[str, bool] = {}
    for prediction in predictions:
        direct: set[str] = set()
        for evidence_id in prediction.evidence_ids:
            pin = pins.get(evidence_id)
            if pin in prior_by_id:
                direct.add(pin)
                continue
            direct.update(source_claims.get(evidence_id, ()))
            predecessor = predecessors.get(evidence_id)
            if predecessor is not None:
                direct.update(source_claims.get(predecessor, ()))
        if direct:
            candidates[prediction.key] = direct
            if len(direct) == 1:
                prior = prior_by_id[next(iter(direct))]
                contradictions[prediction.key] = _contradictory(
                    prediction, prior, merchant_keys.get(prediction.key)
                )
        else:
            candidates[prediction.key] = {
                prior.stream_id
                for prior in priors
                if _card_continuation(
                    prediction,
                    prior,
                    first_posted.get(prediction.key),
                    first_card.get(prediction.key),
                    merchant_keys.get(prediction.key),
                )
            }
    claimant_count: dict[str, int] = {}
    for ids in candidates.values():
        for stream_id in ids:
            claimant_count[stream_id] = claimant_count.get(stream_id, 0) + 1
    matches = []
    for prediction in sorted(predictions, key=lambda item: item.key):
        ids = candidates[prediction.key]
        unique = len(ids) == 1 and claimant_count[next(iter(ids))] == 1
        stream_id = next(iter(ids)) if unique else None
        conflicts = (
            tuple(sorted(ids))
            if ids and (not unique or contradictions.get(prediction.key, False))
            else ()
        )
        matches.append(Match(prediction.key, stream_id, conflicts))
    return tuple(matches)


def validate_lineage(
    edges: Sequence[tuple[str, str]], proposed: tuple[str, str]
) -> None:
    """Reject cycles even when the database contains an older valid chain."""
    parent, child = proposed
    if parent == child:
        raise ValueError("self lineage")
    graph: dict[str, set[str]] = {}
    for first, second in (*edges, proposed):
        graph.setdefault(first, set()).add(second)
    pending = [child]
    visited = set()
    while pending:
        current = pending.pop()
        if current == parent:
            raise ValueError("lineage cycle")
        if current in visited:
            continue
        visited.add(current)
        pending.extend(graph.get(current, ()))
