"""Deterministic candidate hints for one owner's cutoff-limited posted evidence.

The detector still has to fit slots, validate card changes and classify tracks.
Grouping neither assigns durable IDs nor authorizes inclusion in totals.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from itertools import pairwise
from statistics import median_low

from app.reporting.domain import Evidence, Reason

from .eligibility import Excluded, currency_bucket, eligible, non_spend_kind
from .merchant import Merchant, identify

GROUPING_VERSION = "1"


@dataclass(frozen=True, slots=True)
class Candidate:
    key: str
    purchases: tuple[Evidence, ...]
    reasons: tuple[Reason, ...]


@dataclass(frozen=True, slots=True)
class Grouping:
    groups: tuple[Candidate, ...]
    credits: tuple[Evidence, ...]
    excluded: tuple[Excluded, ...]
    disputed_ids: tuple[str, ...]


def compatible_price(previous: int, current: int) -> bool:
    """Within 50 cents or 5% of the established price, inclusive."""
    return abs(current - previous) * 100 <= max(5000, previous * 5)


def _gap(first: Evidence, second: Evidence) -> int:
    assert first.posted_date is not None and second.posted_date is not None
    return (second.posted_date - first.posted_date).days


def _phase_tracks(rows: list[Evidence]) -> list[list[Evidence]]:
    """Look for two repeated calendar phases obscured by a shared price.

    Keep plausible single 14-day runs together. Ambiguous extra visits stay
    with the track so detection sees the contradictory evidence.
    """
    months = defaultdict(list)
    for row in rows:
        day = row.posted_date
        assert day is not None
        months[day.year, day.month].append(row)
    if len(months) < 2 or any(len(month) != 2 for month in months.values()):
        return [rows]
    phases = [list(phase) for phase in zip(*months.values(), strict=True)]
    # Exact repeated calendar days support two phases, even when some
    # intervals happen to be 14 days apart.
    fixed = all(len({r.posted_date.day for r in phase}) == 1 for phase in phases)
    if not fixed and all(10 <= _gap(a, b) <= 18 for a, b in pairwise(rows)):
        return [rows]
    for phase in phases:
        days = [row.posted_date.day for row in phase]
        if max(days) - min(days) > 4:
            return [rows]
    if min(_gap(*month) for month in months.values()) < 3:
        return [rows]
    return phases


def _tracks(rows: list[Evidence]) -> tuple[list[list[Evidence]], str | None]:
    # Repeated *interleaved* price levels are evidence of separate plans.
    # Non-overlapping levels (including introductory prices) remain one track.
    prices = defaultdict(list)
    for row in rows:
        prices[row.amount_cents].append(row)
    if len(prices) >= 2 and all(len(level) >= 2 for level in prices.values()):
        latest = None
        for level in prices.values():
            if latest and level[0].posted_date <= latest:
                return list(prices.values()), "concurrent_amounts"
            latest = level[-1].posted_date
    phases = _phase_tracks(rows)
    return phases, "concurrent_phases" if len(phases) > 1 else None


def _typical_gap(track: list[Evidence]) -> int | None:
    intervals = [_gap(a, b) for a, b in pairwise(track)]
    return median_low(intervals) if intervals else None


def _drift(interval: int) -> int:
    return 2 if interval < 20 else 4 if interval < 300 else 7


def _continuation(first: list[Evidence], second: list[Evidence]) -> bool:
    """A provisional bridge only. SI-02D must validate it against fitted slots."""
    gap = _gap(first[-1], second[0])
    if gap <= 0 or not compatible_price(first[-1].amount_cents, second[0].amount_cents):
        return False
    intervals = [n for t in (first, second) if (n := _typical_gap(t))]
    if not intervals:
        return False
    step = min(intervals)
    tolerance = 2 * _drift(step)
    return (
        max(intervals) - step <= tolerance
        and gap > _drift(step)
        and min(abs(gap - step), abs(gap - 2 * step)) <= tolerance
    )


def _card_tracks(rows: list[Evidence]) -> list[list[Evidence]]:
    cards = defaultdict(list)
    for row in rows:
        cards[row.card_id].append(row)
    ordered = list(cards.values())
    # Each card appears once. An overlap or alternative assignment prevents
    # automatic bridging. Retain every row for separate duplicate review.
    if len(ordered) > 1 and all(_continuation(a, b) for a, b in pairwise(ordered)):
        return [rows]
    return ordered


def _duplicates(
    tracks: list[list[Evidence]],
) -> tuple[dict[int, set[int]], set[str]]:
    """Collect both sides of a possible same-slot payment, without choosing a winner."""
    peers = defaultdict(set)
    disputed = set()
    indexed = sorted(
        ((i, row) for i, track in enumerate(tracks) for row in track),
        key=lambda pair: (pair[1].posted_date, pair[1].id),
    )
    drift = [_drift(_typical_gap(track) or 30) for track in tracks]
    for position, (i, first) in enumerate(indexed):
        for other in range(position + 1, len(indexed)):
            j, second = indexed[other]
            delta = _gap(first, second)
            if delta > 7:
                break
            if first.card_id == second.card_id:
                if delta or first.amount_cents != second.amount_cents:
                    continue
            elif delta > max(drift[i], drift[j]) or not compatible_price(
                first.amount_cents, second.amount_cents
            ):
                continue
            disputed.update((first.id, second.id))
            if i != j:
                peers[i].add(j)
                peers[j].add(i)
    return peers, disputed


def _candidates(
    rows: list[Evidence], common: list[Reason]
) -> tuple[list[Candidate], set[str]]:
    # Partition overlapping cards first. Otherwise jitter can swap the
    # apparent order of duplicate postings, creating two false migrations.
    tracks = []
    splits = []
    for card_track in _card_tracks(rows):
        parts, split = _tracks(card_track)
        tracks.extend(parts)
        splits.extend([split] * len(parts))
    peers, disputed = _duplicates(tracks)
    # The first stable source ID is unique across the partition and carries
    # no raw provider text. A different cutoff can change this grouping hint.
    keys = [track[0].id for track in tracks]
    candidates = []
    for i, track in enumerate(tracks):
        reasons = [*common, Reason("observations", (("count", len(track)),))]
        if splits[i]:
            reasons.append(Reason(splits[i]))
        if len({row.card_id for row in track}) > 1:
            reasons.append(Reason("possible_card_change"))
        ids = tuple(row.id for row in track if row.id in disputed)
        if ids:
            related = tuple(sorted(keys[j] for j in peers[i]))
            reasons.append(
                Reason("possible_duplicate", (("keys", related), ("ids", ids)))
            )
        candidates.append(Candidate(keys[i], tuple(track), tuple(reasons)))
    return candidates, disputed


def group(rows: Sequence[Evidence], as_of: date) -> Grouping:
    """Group one owner's posted generation. Reasons and exclusions use safe codes.

    Positive transfers and payments get isolated classification candidates and
    explicit spend exclusions. Disputed observations remain visible for review.
    """
    selected = eligible(rows, as_of)
    excluded = list(selected.excluded)
    disputed = set(selected.disputed_ids)
    names: dict[str, Merchant] = {}
    entities = defaultdict(set)
    observations = selected.purchases + selected.non_spend
    kinds = {row.id: non_spend_kind(row) for row in selected.non_spend}
    for row in observations:
        merchant = identify(row)
        if merchant is None:
            if row.id not in kinds:
                excluded.append(Excluded(row.id, "unspecific_merchant"))
            continue
        names[row.id] = merchant
        if merchant.entity_id and merchant.name:
            entities[
                currency_bucket(row), kinds.get(row.id), merchant.name, merchant.plan
            ].add(merchant.key)

    buckets = defaultdict(list)
    for row in observations:
        if row.id not in names:
            continue
        merchant = names[row.id]
        bucket = currency_bucket(row)
        kind = kinds.get(row.id)
        options = entities[bucket, kind, merchant.name, merchant.plan]
        key = merchant.key
        ambiguous = False
        if not merchant.entity_id and options:
            if len(options) == 1:
                key = next(iter(options))
            else:
                ambiguous = True
        buckets[bucket, key, kind, ambiguous].append(row)

    groups = []
    for (bucket, _, kind, ambiguous), purchases in buckets.items():
        reasons = [
            Reason(code) for code in sorted({names[r.id].basis for r in purchases})
        ]
        if ambiguous:
            reasons.append(Reason("ambiguous_merchant"))
        if kind:
            reasons.append(Reason(kind.value))
        if bucket == "legacy_unknown":
            reasons.append(Reason("legacy_unknown"))
        candidates, conflicts = _candidates(purchases, reasons)
        groups.extend(candidates)
        disputed.update(conflicts)

    return Grouping(
        tuple(sorted(groups, key=lambda g: g.key)),
        selected.credits,
        tuple(sorted(excluded)),
        tuple(sorted(disputed)),
    )
