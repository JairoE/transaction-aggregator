"""Offline, synthetic-only Subscription Intelligence evaluation."""

from .adapter import Observation, evaluate_case
from .metrics import score

__all__ = ("Observation", "evaluate_case", "score")
