"""Pure recurrence predictions from cutoff-limited grouping hints."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from app.reporting.domain import Confidence, Frequency, Money, Reason, StreamKind

from .cadence import best_fit
from .confidence import assess
from .grouping import Candidate, Grouping


ALGORITHM_VERSION = "1"


@dataclass(frozen=True, slots=True)
class DetectionConfig:
    version: str = "1"
    min_high_observations: int = 3
    min_high_coverage_percent: int = 80

    def __post_init__(self) -> None:
        if not self.version:
            raise ValueError("config version must be nonempty")
        if self.min_high_observations < 3:
            raise ValueError("high confidence requires at least three matched slots")
        if not 80 <= self.min_high_coverage_percent <= 100:
            raise ValueError("high confidence coverage must be at least 80 percent")


@dataclass(frozen=True, slots=True)
class Prediction:
    key: str
    evidence_ids: tuple[str, ...]
    kind: StreamKind
    frequency: Frequency | None
    anchor: date | None
    confidence: Confidence
    expected: Money | None
    next_date: date | None
    reasons: tuple[Reason, ...]
    duplicate_keys: tuple[str, ...]
    algorithm_version: str
    config_version: str


def _visible_reasons(candidate: Candidate, visible_ids: set[str]) -> tuple[Reason, ...]:
    """Trim facts supplied by a caller that refer to future observations."""
    result = []
    for reason in candidate.reasons:
        if reason.code == "observations":
            result.append(Reason("observations", (("count", len(visible_ids)),)))
        elif reason.code == "possible_duplicate":
            facts = dict(reason.facts)
            ids = tuple(
                identifier
                for identifier in facts.get("ids", ())
                if identifier in visible_ids
            )
            if ids:
                result.append(
                    Reason(
                        "possible_duplicate",
                        (("keys", tuple(facts.get("keys", ()))), ("ids", ids)),
                    )
                )
        else:
            result.append(reason)
    return tuple(result)


def detect(
    grouping: Grouping, as_of: date, config: DetectionConfig
) -> tuple[Prediction, ...]:
    """Fit and classify one committed grouping without reading mutable state."""
    if grouping.as_of != as_of:
        raise ValueError("grouping cutoff does not match detection cutoff")
    predictions = []
    for supplied in sorted(grouping.groups, key=lambda candidate: candidate.key):
        rows = tuple(
            sorted(
                (
                    row
                    for row in supplied.purchases
                    if row.posted_date is not None
                    and row.posted_date <= as_of
                    and row.amount_cents > 0
                ),
                key=lambda row: (row.posted_date, row.id),
            )
        )
        if not rows:
            continue
        visible_ids = {row.id for row in rows}
        candidate = Candidate(
            supplied.key, rows, _visible_reasons(supplied, visible_ids)
        )
        fit = best_fit(rows, as_of)
        judgment = assess(
            candidate,
            fit,
            grouping.disputed_ids,
            as_of,
            min_high_observations=config.min_high_observations,
            min_high_coverage_percent=config.min_high_coverage_percent,
        )
        duplicates = tuple(
            sorted(
                {
                    key
                    for reason in candidate.reasons
                    if reason.code == "possible_duplicate"
                    for fact, value in reason.facts
                    if fact == "keys"
                    for key in value
                }
            )
        )
        reasons = tuple(
            sorted(
                set((*candidate.reasons, *judgment.reasons)),
                key=lambda reason: (reason.code, repr(reason.facts)),
            )
        )
        predictions.append(
            Prediction(
                candidate.key,
                tuple(row.id for row in rows),
                judgment.kind,
                fit.frequency if fit else None,
                fit.anchor if fit else None,
                judgment.confidence,
                judgment.expected,
                judgment.next_date,
                reasons,
                duplicates,
                ALGORITHM_VERSION,
                config.version,
            )
        )
    return tuple(predictions)
