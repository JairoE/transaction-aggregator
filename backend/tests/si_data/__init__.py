"""Synthetic data for offline Subscription Intelligence evaluation."""

from .generator import generate
from .model import (
    FREQUENCIES,
    SEEDS,
    VERSION,
    Case,
    Cutoff,
    CutoffTruth,
    Event,
    Evidence,
    Replay,
    StreamTruth,
    replay,
)

__all__ = (
    "FREQUENCIES",
    "SEEDS",
    "VERSION",
    "Case",
    "Cutoff",
    "CutoffTruth",
    "Event",
    "Evidence",
    "Replay",
    "StreamTruth",
    "generate",
    "replay",
)
