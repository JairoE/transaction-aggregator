"""Project a fixture cutoff into the public grouping and detection contracts."""

from __future__ import annotations

from dataclasses import dataclass

from app.reporting.domain import CurrencySource, Evidence
from app.reporting.money import is_supported_currency
from app.subscriptions.detection import DetectionConfig, Prediction, detect
from app.subscriptions.eligibility import currency_bucket
from app.subscriptions.grouping import group
from tests.si_data import Case, CutoffTruth, replay
from tests.si_data.model import Evidence as FixtureEvidence


@dataclass(frozen=True, slots=True)
class Observation:
    """One owner and one cutoff, with truth held outside detector inputs."""

    case_id: str
    owner_id: str
    primary_stream_id: str
    scenarios: tuple[str, ...]
    primary_frequency: str
    primary: bool
    truth: CutoffTruth
    predictions: tuple[Prediction, ...]
    prediction_currencies: tuple[tuple[str, str | None], ...]

    def currency_for(self, key: str) -> str | None:
        return dict(self.prediction_currencies)[key]


def _evidence(row: FixtureEvidence) -> Evidence:
    return Evidence(
        row.id,
        row.card_id,
        row.institution_id,
        row.posted_date,
        row.amount_cents,
        row.currency,
        CurrencySource(row.currency_source),
        row.merchant_id,
        row.merchant,
        row.descriptor,
        row.category,
        row.predecessor_id,
        row.observed_at,
    )


def evaluate_cutoff(
    case: Case, truth: CutoffTruth, config: DetectionConfig
) -> Observation:
    """Pass only replayed, posted evidence through grouping and detection."""
    view = replay(case, truth.cutoff)
    rows = tuple(_evidence(row) for row in view.evidence)
    by_id = {row.id: row for row in rows}
    grouped = group(rows, truth.cutoff.as_of)
    predictions = detect(grouped, truth.cutoff.as_of, config)
    currencies = []
    for prediction in predictions:
        buckets = {
            currency_bucket(by_id[identifier]) for identifier in prediction.evidence_ids
        }
        currency = next(iter(buckets)) if len(buckets) == 1 else None
        currencies.append(
            (prediction.key, currency if is_supported_currency(currency) else None)
        )
    return Observation(
        case.id,
        case.owner_id,
        case.primary_stream_id,
        case.scenarios,
        case.primary_frequency,
        truth.cutoff == case.primary_cutoff,
        truth,
        predictions,
        tuple(currencies),
    )


def evaluate_case(case: Case, config: DetectionConfig) -> tuple[Observation, ...]:
    observations = tuple(evaluate_cutoff(case, truth, config) for truth in case.truth)
    if sum(observation.primary for observation in observations) != 1:
        raise ValueError("each case must have one designated primary cutoff")
    return observations
