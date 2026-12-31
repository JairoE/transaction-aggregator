"""Offline scoring with explicit denominators and no classifier-side labels."""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations
from math import ceil, sqrt
from statistics import median
from typing import Iterable

from app.reporting.domain import Confidence, StreamKind
from app.reporting.money import normalize
from app.subscriptions.detection import Prediction
from tests.si_data.model import StreamTruth

from .adapter import Observation
from .matching import align


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _wilson(successes: int, total: int) -> tuple[float, float] | None:
    """Two-sided 95% Wilson score interval for a primary proportion."""
    if not total:
        return None
    z = 1.959963984540054
    p = successes / total
    scale = 1 + z * z / total
    center = (p + z * z / (2 * total)) / scale
    radius = z * sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / scale
    return max(0.0, center - radius), min(1.0, center + radius)


def _proportion(successes: int, total: int) -> dict:
    interval = _wilson(successes, total)
    return {
        "numerator": successes,
        "denominator": total,
        "rate": _rate(successes, total),
        "wilson_95": list(interval) if interval is not None else None,
    }


def _quantiles(values: list[int]) -> dict:
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "median_days": median(ordered) if ordered else None,
        "p90_days": ordered[ceil(0.9 * len(ordered)) - 1] if ordered else None,
    }


def _economic_subscription(truth: StreamTruth) -> bool:
    return truth.kind == "subscription" and truth.stream_id == truth.canonical_stream_id


def _included(prediction: Prediction) -> bool:
    return (
        prediction.kind is StreamKind.SUBSCRIPTION
        and prediction.confidence is Confidence.HIGH
        and prediction.expected is not None
        and prediction.frequency is not None
    )


def _candidate(prediction: Prediction) -> bool:
    return prediction.kind is StreamKind.SUBSCRIPTION


def _nested(counter: Counter[tuple[str, str]]) -> dict[str, dict[str, int]]:
    output: dict[str, dict[str, int]] = {}
    for (left, right), count in sorted(counter.items()):
        output.setdefault(left, {})[right] = count
    return output


def _portfolio(true: dict[tuple, int], predicted: dict[tuple, int]) -> dict[str, dict]:
    currencies = sorted({key[-1] for key in true.keys() | predicted.keys()})
    output = {}
    for currency in currencies:
        keys = {key for key in true.keys() | predicted.keys() if key[-1] == currency}
        truth_cents = sum(abs(true.get(key, 0)) for key in keys)
        error_cents = sum(abs(predicted.get(key, 0) - true.get(key, 0)) for key in keys)
        output[currency] = {
            "absolute_error_cents": error_cents,
            "absolute_truth_cents": truth_cents,
            "relative_error": _rate(error_cents, truth_cents),
        }
    return output


def _duplicate_counts(
    observation: Observation, pairs: tuple[tuple[int, int], ...]
) -> Counter:
    truths = observation.truth.streams
    universe = {
        tuple(sorted((a.stream_id, b.stream_id)))
        for a, b in combinations(truths, 2)
        if a.merchant_family == b.merchant_family and a.evidence_ids and b.evidence_ids
    }
    actual = {tuple(sorted(pair)) for pair in observation.truth.duplicate_pairs}
    by_key = {observation.predictions[j].key: truths[i].stream_id for i, j in pairs}
    predicted: set[tuple[str, str]] = set()
    unmatched: set[tuple[str, str]] = set()
    for prediction in observation.predictions:
        for other_key in prediction.duplicate_keys:
            if other_key == prediction.key:
                continue
            keys = tuple(sorted((prediction.key, other_key)))
            if keys[0] in by_key and keys[1] in by_key:
                predicted.add(tuple(sorted((by_key[keys[0]], by_key[keys[1]]))))
            else:
                unmatched.add(keys)
    tp = len(predicted & actual)
    fp = len(predicted - actual) + len(unmatched)
    fn = len(actual - predicted)
    tn = len(universe - actual - predicted)
    return Counter(tp=tp, fp=fp, fn=fn, tn=tn, unmatched_predicted_pairs=len(unmatched))


def score_subset(observations: Iterable[Observation]) -> dict:
    """Score a collection of cutoffs; each observation stays its own portfolio."""
    observations = tuple(observations)
    kinds: Counter[tuple[str, str]] = Counter()
    cadences: Counter[tuple[str, str]] = Counter()
    primary_frequency: Counter[str] = Counter()
    forecast_errors: dict[str, list[int]] = defaultdict(list)
    forecast_counts: Counter[tuple[str, str]] = Counter()
    duplicates: Counter[str] = Counter()
    truth_monthly: dict[tuple, int] = defaultdict(int)
    truth_annual: dict[tuple, int] = defaultdict(int)
    predicted_monthly: dict[tuple, int] = defaultdict(int)
    predicted_annual: dict[tuple, int] = defaultdict(int)
    counters: Counter[str] = Counter()
    miss_cases: dict[str, set[str]] = defaultdict(set)

    for observation in observations:
        primary_frequency[observation.primary_frequency] += 1
        truths = observation.truth.streams
        predictions = observation.predictions
        alignment = align(observation)
        paired_truth = {i: j for i, j in alignment.pairs}
        paired_prediction = {j: i for i, j in alignment.pairs}
        duplicates.update(_duplicate_counts(observation, alignment.pairs))
        for truth_index, truth in enumerate(truths):
            if _economic_subscription(truth) and truth.currency is not None:
                portfolio_key = (
                    observation.owner_id,
                    observation.truth.cutoff.knowledge_at,
                    observation.truth.cutoff.as_of,
                    truth.currency,
                )
                if truth.monthly_cents is not None:
                    truth_monthly[portfolio_key] += truth.monthly_cents
                if truth.annual_cents is not None:
                    truth_annual[portfolio_key] += truth.annual_cents
            if truth.stream_id != observation.primary_stream_id:
                counters["related_truth_tracks"] += 1
                continue
            prediction_index = paired_truth.get(truth_index)
            prediction = (
                predictions[prediction_index] if prediction_index is not None else None
            )
            positive = _economic_subscription(truth)
            included = prediction is not None and _included(prediction)
            candidate = prediction is not None and _candidate(prediction)
            counters["truth_tracks"] += 1
            if positive:
                counters["subscription_truths"] += 1
                counters["detected_subscription_truths"] += prediction is not None
                counters["candidate_subscription_truths"] += candidate
                counters["included_subscription_truths"] += included
                if truth.eligible:
                    counters["eligible_truths"] += 1
                    counters["included_eligible_truths"] += included
                    if not included:
                        miss_cases["eligible_misses"].add(observation.case_id)
                if truth.frequency == "annual" and truth.observed_slots == 2:
                    counters["two_charge_annual_truths"] += 1
                    counters["two_charge_annual_candidates"] += candidate
                    counters["two_charge_annual_included"] += included
            else:
                counters["negative_truths"] += 1
                counters["negative_tracks_included"] += included
                if included:
                    miss_cases["negative_inclusions"].add(observation.case_id)

            kinds[truth.kind, prediction.kind.value if prediction else "missing"] += 1
            if truth.frequency is not None:
                cadences[
                    truth.frequency,
                    prediction.frequency.value
                    if prediction and prediction.frequency
                    else "missing",
                ] += 1
                if (
                    prediction is not None
                    and prediction.frequency is not None
                    and prediction.frequency.value != truth.frequency
                ):
                    counters["wrong_cadence_matches"] += 1

            if positive:
                if truth.renewal_status == "observable":
                    counters["observable_renewals"] += 1
                    cadence = truth.frequency or "unknown"
                    if prediction is None or prediction.next_date is None:
                        forecast_counts[cadence, "missing"] += 1
                        miss_cases["forecast_missing"].add(observation.case_id)
                    else:
                        assert truth.next_posted_renewal is not None
                        error = abs(
                            (prediction.next_date - truth.next_posted_renewal).days
                        )
                        forecast_errors[cadence].append(error)
                        forecast_counts[cadence, "predicted"] += 1
                else:
                    forecast_counts[
                        truth.frequency or "unknown", truth.renewal_status
                    ] += 1

        for prediction_index, prediction in enumerate(predictions):
            truth_index = paired_prediction.get(prediction_index)
            if _included(prediction):
                assert (
                    prediction.expected is not None and prediction.frequency is not None
                )
                equivalents = normalize(prediction.expected, prediction.frequency)
                portfolio_key = (
                    observation.owner_id,
                    observation.truth.cutoff.knowledge_at,
                    observation.truth.cutoff.as_of,
                    prediction.expected.currency,
                )
                predicted_monthly[portfolio_key] += equivalents.monthly.cents
                predicted_annual[portfolio_key] += equivalents.annual.cents
            if (
                truth_index is not None
                and truths[truth_index].stream_id != observation.primary_stream_id
            ):
                counters["related_predictions"] += 1
                if _included(prediction):
                    counters["related_included_predictions"] += 1
                    counters[
                        "related_noncanonical_inclusions"
                    ] += not _economic_subscription(truths[truth_index])
                continue
            positive_match = truth_index is not None and _economic_subscription(
                truths[truth_index]
            )
            counters["predictions"] += 1
            if _candidate(prediction):
                counters["candidate_predictions"] += 1
                counters["candidate_true_positives"] += positive_match
            if not _included(prediction):
                continue
            counters["included_predictions"] += 1
            counters["included_true_positives"] += positive_match
            if not positive_match:
                miss_cases["false_positive_inclusions"].add(observation.case_id)
            if truth_index is None:
                counters["extra_unmatched_inclusions"] += 1
                miss_cases["extra_unmatched_inclusions"].add(observation.case_id)

    included = counters["included_predictions"]
    eligible = counters["eligible_truths"]
    precision = _rate(counters["included_true_positives"], included)
    recall = _rate(counters["included_eligible_truths"], eligible)
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision is not None and recall is not None and precision + recall
        else 0.0
        if precision is not None and recall is not None
        else None
    )
    forecast = {
        cadence: {
            **_quantiles(forecast_errors[cadence]),
            **{
                status: forecast_counts[cadence, status]
                for status in ("predicted", "missing", "nonrenewing", "censored")
            },
            "coverage": _rate(
                forecast_counts[cadence, "predicted"],
                forecast_counts[cadence, "predicted"]
                + forecast_counts[cadence, "missing"],
            ),
        }
        for cadence in sorted(
            {key[0] for key in forecast_counts} | set(forecast_errors)
        )
    }
    duplicate_total = sum(duplicates[key] for key in ("tp", "fp", "fn", "tn"))
    return {
        "samples": {
            "cutoffs": len(observations),
            "cases": len({observation.case_id for observation in observations}),
            "primary_frequency": dict(sorted(primary_frequency.items())),
            **{
                key: counters[key]
                for key in (
                    "truth_tracks",
                    "related_truth_tracks",
                    "subscription_truths",
                    "eligible_truths",
                    "negative_truths",
                    "predictions",
                    "related_predictions",
                    "related_included_predictions",
                    "related_noncanonical_inclusions",
                    "included_predictions",
                    "candidate_predictions",
                )
            },
        },
        "automatic": {
            "precision": _proportion(counters["included_true_positives"], included),
            "eligible_recall": _proportion(
                counters["included_eligible_truths"], eligible
            ),
            "f1": f1,
            "false_negative_rate": _proportion(
                eligible - counters["included_eligible_truths"], eligible
            ),
            "negative_track_false_positive_rate": _proportion(
                counters["negative_tracks_included"], counters["negative_truths"]
            ),
            "all_subscription_recall": _proportion(
                counters["included_subscription_truths"],
                counters["subscription_truths"],
            ),
            "extra_unmatched_inclusions": counters["extra_unmatched_inclusions"],
        },
        "candidate_queue": {
            "precision": _proportion(
                counters["candidate_true_positives"], counters["candidate_predictions"]
            ),
            "all_subscription_recall": _proportion(
                counters["candidate_subscription_truths"],
                counters["subscription_truths"],
            ),
            "detection_coverage": _proportion(
                counters["detected_subscription_truths"],
                counters["subscription_truths"],
            ),
            "two_charge_annual": {
                "truths": counters["two_charge_annual_truths"],
                "candidates": counters["two_charge_annual_candidates"],
                "included": counters["two_charge_annual_included"],
            },
        },
        "confusion": {
            "kind": _nested(kinds),
            "cadence": _nested(cadences),
            "wrong_cadence_matches": counters["wrong_cadence_matches"],
        },
        "renewals": {
            "observable": counters["observable_renewals"],
            "by_cadence": forecast,
        },
        "duplicate_pairs": {
            **{
                key: duplicates[key]
                for key in ("tp", "fp", "fn", "tn", "unmatched_predicted_pairs")
            },
            "accuracy": _rate(duplicates["tp"] + duplicates["tn"], duplicate_total),
            "precision": _rate(duplicates["tp"], duplicates["tp"] + duplicates["fp"]),
            "recall": _rate(duplicates["tp"], duplicates["tp"] + duplicates["fn"]),
        },
        "portfolio": {
            "monthly": _portfolio(truth_monthly, predicted_monthly),
            "annual": _portfolio(truth_annual, predicted_annual),
        },
        "miss_case_ids": {
            name: sorted(case_ids) for name, case_ids in sorted(miss_cases.items())
        },
    }


def score(observations: Iterable[Observation]) -> dict:
    """Keep designated primary rates separate from later temporal snapshots."""
    observations = tuple(observations)
    primary = tuple(observation for observation in observations if observation.primary)
    temporal = tuple(
        observation for observation in observations if not observation.primary
    )
    tags = sorted({tag for observation in primary for tag in observation.scenarios})
    return {
        "primary": score_subset(primary),
        "temporal": score_subset(temporal),
        "scenarios": {
            tag: score_subset(
                observation for observation in primary if tag in observation.scenarios
            )
            for tag in tags
        },
    }
