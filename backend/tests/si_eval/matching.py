"""Label-independent, one-to-one observed-evidence alignment."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from .adapter import Observation


@dataclass(frozen=True, slots=True)
class Alignment:
    pairs: tuple[tuple[int, int], ...]
    unmatched_truth: tuple[int, ...]
    unmatched_predictions: tuple[int, ...]


def intersection_over_union(left: tuple[str, ...], right: tuple[str, ...]) -> Fraction:
    a, b = set(left), set(right)
    return Fraction(len(a & b), len(a | b)) if a or b else Fraction(0)


def align(observation: Observation) -> Alignment:
    """Take strongest eligible overlap first; labels never influence assignment."""
    candidates = []
    for truth_index, truth in enumerate(observation.truth.streams):
        for prediction_index, prediction in enumerate(observation.predictions):
            if truth.currency != observation.currency_for(prediction.key):
                continue
            overlap = intersection_over_union(
                truth.evidence_ids, prediction.evidence_ids
            )
            if overlap >= Fraction(1, 2):
                candidates.append(
                    (
                        -overlap,
                        truth.stream_id,
                        prediction.key,
                        truth_index,
                        prediction_index,
                    )
                )
    used_truth: set[int] = set()
    used_predictions: set[int] = set()
    pairs = []
    for _, _, _, truth_index, prediction_index in sorted(candidates):
        if truth_index in used_truth or prediction_index in used_predictions:
            continue
        used_truth.add(truth_index)
        used_predictions.add(prediction_index)
        pairs.append((truth_index, prediction_index))
    return Alignment(
        tuple(sorted(pairs)),
        tuple(i for i in range(len(observation.truth.streams)) if i not in used_truth),
        tuple(
            i for i in range(len(observation.predictions)) if i not in used_predictions
        ),
    )
