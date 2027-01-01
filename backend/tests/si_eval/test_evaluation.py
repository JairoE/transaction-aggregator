"""Metric arithmetic and cutoff invariance on synthetic observations."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from fractions import Fraction

from app.reporting.domain import Confidence, Frequency, Money, StreamKind
from app.subscriptions.detection import DetectionConfig, Prediction
from tests.si_data import Cutoff, CutoffTruth, StreamTruth, generate
from tests.si_data.model import event_order

from .__main__ import _gates
from .adapter import Observation, evaluate_cutoff
from .matching import align, intersection_over_union
from .metrics import score, score_subset


NOW = datetime(2026, 7, 1, 12, tzinfo=UTC)
CUTOFF = Cutoff(NOW, date(2026, 7, 1))


def truth(
    identifier: str,
    evidence: tuple[str, ...],
    *,
    kind: str = "subscription",
    frequency: str = "monthly",
    eligible: bool = True,
    currency: str | None = "USD",
    canonical: str | None = None,
    monthly: int | None = 1200,
    annual: int | None = 14400,
    renewal: str = "observable",
    next_date: date | None = date(2026, 7, 30),
    family: str = "family-a",
) -> StreamTruth:
    return StreamTruth(
        stream_id=identifier,
        merchant_family=family,
        kind=kind,
        frequency=frequency,
        start=date(2026, 1, 1),
        end=None,
        evidence_ids=evidence,
        observed_slots=len(evidence),
        eligible=eligible,
        currency=currency,
        expected_price_cents=1200 if kind == "subscription" else None,
        monthly_cents=monthly if kind == "subscription" else None,
        annual_cents=annual if kind == "subscription" else None,
        renewal_status=renewal,
        next_posted_renewal=next_date if renewal == "observable" else None,
        posted_net=(),
        canonical_stream_id=canonical or identifier,
    )


def prediction(
    key: str,
    evidence: tuple[str, ...],
    *,
    kind: StreamKind = StreamKind.SUBSCRIPTION,
    confidence: Confidence = Confidence.HIGH,
    frequency: Frequency | None = Frequency.MONTHLY,
    currency: str | None = "USD",
    cents: int | None = 1200,
    next_date: date | None = date(2026, 7, 31),
    duplicates: tuple[str, ...] = (),
) -> Prediction:
    return Prediction(
        key=key,
        evidence_ids=evidence,
        kind=kind,
        frequency=frequency,
        anchor=date(2026, 1, 31),
        confidence=confidence,
        expected=Money(currency, cents)
        if currency is not None and cents is not None
        else None,
        next_date=next_date,
        reasons=(),
        duplicate_keys=duplicates,
        algorithm_version="test",
        config_version="test",
    )


def observation(
    truths: tuple[StreamTruth, ...],
    predictions: tuple[Prediction, ...],
    *,
    case_id: str = "opaque-case",
    currencies: tuple[tuple[str, str | None], ...] | None = None,
    duplicates: tuple[tuple[str, str], ...] = (),
    primary: bool = True,
    primary_stream_id: str | None = None,
) -> Observation:
    return Observation(
        case_id,
        "opaque-owner",
        primary_stream_id or truths[0].stream_id,
        ("synthetic",),
        "monthly",
        primary,
        CutoffTruth(CUTOFF, (), truths, duplicates),
        predictions,
        currencies
        or tuple(
            (item.key, item.expected.currency if item.expected else "USD")
            for item in predictions
        ),
    )


def test_alignment_uses_strongest_iou_before_labels_and_stable_keys():
    first = truth("a", ("a1", "a2"))
    second = truth("b", ("b1", "b2"), kind="habitual")
    mixed = prediction("mixed", ("a1", "a2", "b1"), kind=StreamKind.HABITUAL)
    other = prediction("other", ("b1", "b2"))
    result = align(observation((first, second), (mixed, other)))
    assert result.pairs == ((0, 0), (1, 1))
    assert intersection_over_union(("a1", "a2"), ("a1", "a2", "b1")) == Fraction(2, 3)
    tied = observation(
        (truth("t", ("a",)),), (prediction("z", ("a",)), prediction("a", ("a",)))
    )
    assert align(tied).pairs == ((0, 1),)


def test_alignment_rejects_cross_currency_and_cannot_match_a_merged_output_twice():
    a = truth("a", ("a1", "a2"))
    b = truth("b", ("b1", "b2"))
    merged = prediction("merged", ("a1", "a2", "b1", "b2"))
    aligned = align(observation((a, b), (merged,)))
    assert len(aligned.pairs) == 1
    assert len(aligned.unmatched_truth) == 1
    wrong_currency = observation((a,), (merged,), currencies=(("merged", "CAD"),))
    assert align(wrong_currency).pairs == ()


def test_included_fragments_and_negative_tracks_lower_precision_and_portfolio_accuracy():
    positive = truth("positive", ("a", "b", "c"))
    negative = truth(
        "negative", ("n1", "n2", "n3"), kind="habitual", monthly=None, annual=None
    )
    rows = observation(
        (positive, negative),
        (
            prediction("p", ("a", "b", "c")),
            prediction("n", ("n1", "n2", "n3")),
            prediction("fragment", ("extra",)),
        ),
    )
    metrics = score_subset((rows,))
    assert metrics["automatic"]["precision"]["rate"] == 1 / 2
    assert metrics["automatic"]["eligible_recall"]["rate"] == 1
    assert metrics["automatic"]["negative_track_false_positive_rate"]["rate"] is None
    assert metrics["samples"]["related_truth_tracks"] == 1
    assert metrics["automatic"]["extra_unmatched_inclusions"] == 1
    assert metrics["portfolio"]["monthly"]["USD"]["absolute_error_cents"] == 2400
    assert metrics["miss_case_ids"]["extra_unmatched_inclusions"] == ["opaque-case"]
    negative_primary = score_subset(
        (observation((negative,), (prediction("n", ("n1", "n2", "n3")),)),)
    )
    assert (
        negative_primary["automatic"]["negative_track_false_positive_rate"]["rate"] == 1
    )


def test_missing_eligible_truth_counts_as_false_negative_and_zero_denominator_is_unavailable():
    metrics = score_subset((observation((truth("miss", ("a", "b", "c")),), ()),))
    assert metrics["automatic"]["precision"]["rate"] is None
    assert metrics["automatic"]["eligible_recall"]["rate"] == 0
    assert metrics["automatic"]["false_negative_rate"]["rate"] == 1
    assert metrics["portfolio"]["monthly"]["USD"]["relative_error"] == 1
    assert metrics["miss_case_ids"]["eligible_misses"] == ["opaque-case"]
    empty = score_subset(())
    assert empty["automatic"]["eligible_recall"]["rate"] is None
    assert empty["automatic"]["f1"] is None


def test_sparse_annual_candidate_is_a_queue_success_without_eligible_recall_credit():
    annual = truth("annual", ("a", "b"), frequency="annual", eligible=False)
    possible = prediction(
        "candidate",
        ("a", "b"),
        confidence=Confidence.POSSIBLE,
        frequency=Frequency.ANNUAL,
        cents=None,
    )
    metrics = score_subset((observation((annual,), (possible,)),))
    assert metrics["candidate_queue"]["two_charge_annual"] == {
        "truths": 1,
        "candidates": 1,
        "included": 0,
    }
    assert metrics["candidate_queue"]["detection_coverage"]["rate"] == 1
    assert metrics["automatic"]["eligible_recall"]["rate"] is None


def test_forecast_reports_error_missing_and_censoring_separately():
    visible = truth("visible", ("a", "b", "c"), next_date=date(2026, 7, 30))
    missing = truth("missing", ("d", "e", "f"))
    censored = truth("censored", ("g", "h"), renewal="censored", eligible=False)
    nonrenewing = truth("ended", ("i", "j"), renewal="nonrenewing", eligible=False)
    metrics = score_subset(
        (
            observation(
                (visible,),
                (prediction("p", ("a", "b", "c"), next_date=date(2026, 8, 2)),),
                case_id="visible",
            ),
            observation((missing,), (), case_id="missing"),
            observation((censored,), (), case_id="censored"),
            observation((nonrenewing,), (), case_id="nonrenewing"),
        )
    )
    forecast = metrics["renewals"]["by_cadence"]["monthly"]
    assert (
        forecast["predicted"],
        forecast["missing"],
        forecast["censored"],
        forecast["nonrenewing"],
    ) == (1, 1, 1, 1)
    assert forecast["median_days"] == forecast["p90_days"] == 3
    assert forecast["coverage"] == 0.5


def test_duplicate_pair_missed_when_two_truths_are_merged_into_one_prediction():
    a = truth("a", ("a1", "a2"))
    b = truth("b", ("b1", "b2"), canonical="a", monthly=None, annual=None)
    merged = prediction("merged", ("a1", "a2", "b1", "b2"))
    metrics = score_subset((observation((a, b), (merged,), duplicates=(("a", "b"),)),))
    assert metrics["duplicate_pairs"]["fn"] == 1
    assert metrics["duplicate_pairs"]["tp"] == 0
    assert metrics["automatic"]["precision"]["rate"] == 1
    assert metrics["samples"]["related_truth_tracks"] == 1


def test_duplicate_pairs_count_true_and_false_links_once():
    a = truth("a", ("a1", "a2"))
    b = truth("b", ("b1", "b2"), canonical="a", monthly=None, annual=None)
    c = truth("c", ("c1", "c2"))
    rows = observation(
        (a, b, c),
        (
            prediction("pa", ("a1", "a2"), duplicates=("pb", "pc")),
            prediction("pb", ("b1", "b2"), duplicates=("pa",)),
            prediction("pc", ("c1", "c2")),
        ),
        duplicates=(("a", "b"),),
    )
    pairs = score_subset((rows,))["duplicate_pairs"]
    assert (pairs["tp"], pairs["fp"], pairs["fn"], pairs["tn"]) == (1, 1, 0, 1)
    assert pairs["precision"] == 0.5


def test_zero_truth_currency_reports_absolute_cents_without_cross_currency_cancellation():
    cad = truth("cad", ("a", "b", "c"), currency="CAD", monthly=500, annual=6000)
    usd_false = prediction("usd", ("x",), currency="USD", cents=800)
    metrics = score_subset(
        (observation((cad,), (usd_false,), currencies=(("usd", "USD"),)),)
    )
    assert metrics["portfolio"]["monthly"]["CAD"]["absolute_error_cents"] == 500
    assert metrics["portfolio"]["monthly"]["USD"]["relative_error"] is None
    assert metrics["portfolio"]["monthly"]["USD"]["absolute_error_cents"] == 800


def test_scenario_slices_exclude_temporal_cutoffs_from_primary_rates():
    item = observation(
        (truth("a", ("a", "b", "c")),), (prediction("p", ("a", "b", "c")),)
    )
    later = replace(item, primary=False)
    metrics = score((item, later))
    assert metrics["primary"]["samples"]["cutoffs"] == 1
    assert metrics["temporal"]["samples"]["cutoffs"] == 1
    assert metrics["scenarios"]["synthetic"]["samples"]["cutoffs"] == 1


def test_missing_gate_metric_cannot_pass():
    metrics = score_subset(())
    assert not _gates(metrics)["passed"]
    assert not any(_gates(metrics)["results"].values())


def test_future_event_mutation_cannot_change_earlier_predictions():
    cases = generate("development", 1103)
    checked = 0
    for case in cases[:96]:
        primary = next(
            item for item in case.truth if item.cutoff == case.primary_cutoff
        )
        future_index = next(
            (
                index
                for index, event in enumerate(case.events)
                if event.observed_at > primary.cutoff.knowledge_at
                and event.evidence is not None
            ),
            None,
        )
        if future_index is None:
            continue
        before = evaluate_cutoff(case, primary, DetectionConfig())
        changed = list(case.events)
        event = changed[future_index]
        assert event.evidence is not None
        changed[future_index] = replace(
            event,
            evidence=replace(
                event.evidence,
                descriptor="future changed",
                amount_cents=event.evidence.amount_cents + 10000,
            ),
        )
        mutated = replace(case, events=tuple(sorted(changed, key=event_order)))
        after = evaluate_cutoff(mutated, primary, DetectionConfig())
        assert before.predictions == after.predictions
        assert before.prediction_currencies == after.prediction_currencies
        checked += 1
    assert checked >= 24
