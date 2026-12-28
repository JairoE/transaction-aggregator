"""Delivery retry policy. A claimed attempt counts even if its worker crashes."""

from collections.abc import Callable
from datetime import datetime, timedelta

MAX_ATTEMPTS = 5
Jitter = Callable[[float, float], float]


def retry_at(
    number: int,
    now: datetime,
    expires_at: datetime,
    retry_after_seconds: int | None,
    jitter: Jitter,
) -> datetime | None:
    """Full jitter with a 30s floor. A longer provider minimum takes precedence."""
    if number >= MAX_ATTEMPTS:
        return None
    delay = max(jitter(30, min(1800, 30 * 2**number)), retry_after_seconds or 0)
    # Web Push requires at least one whole second of remaining lifetime.
    if delay + 1 > (expires_at - now).total_seconds():
        return None
    return now + timedelta(seconds=delay)
