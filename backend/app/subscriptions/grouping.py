"""Deterministic candidate hints for one owner's cutoff-limited posted evidence.

The detector still has to fit slots, validate card changes and classify tracks.
Grouping neither assigns durable IDs nor authorizes inclusion in totals.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from itertools import chain, pairwise
from statistics import median_low

from app.reporting.domain import Evidence, Reason

from .eligibility import Excluded, currency_bucket, eligible, non_spend_kind
from .merchant import Merchant, identify

GROUPING_VERSION = "10"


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
    as_of: date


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
    paired = [month for month in months.values() if len(month) == 2]
    if len(paired) < 2:
        return [rows]
    if any(_gap(*month) < 3 for month in paired):
        return [rows]

    phases = [list(phase) for phase in zip(*paired, strict=True)]
    # Judge every unpaired posting against the same established phases.
    # A previous assignment must not resolve a later ambiguity.
    bounds = [
        (min(r.posted_date.day for r in phase), max(r.posted_date.day for r in phase))
        for phase in phases
    ]
    extra = []
    for month in months.values():
        if len(month) == 2:
            continue
        assigned = set()
        for row in month:
            candidates = [
                i
                for i, (low, high) in enumerate(bounds)
                if high - 4 <= row.posted_date.day <= low + 4
            ]
            # Permit one visit outside both windows only in a month where
            # both regular postings are independently identifiable.
            if not candidates and len(month) == 3 and not extra:
                extra.append(row)
                continue
            if len(candidates) != 1 or candidates[0] in assigned:
                return [rows]
            assigned.add(candidates[0])
            phases[candidates[0]].append(row)

    spreads = []
    for phase in phases:
        phase.sort(key=lambda r: r.posted_date)
        days = [row.posted_date.day for row in phase]
        spreads.append(max(days) - min(days))
    if max(spreads) > 4:
        return [rows]
    # Fixed calendar days favor two phases. Otherwise a plausible fortnightly
    # run (including a skipped posting) stays together for the detector.
    regular = (r for r in rows if r not in extra)
    if any(spreads) and all(
        10 <= gap <= 18 or 24 <= gap <= 32
        for gap in (_gap(a, b) for a, b in pairwise(regular))
    ):
        return [rows]
    if extra:
        phases.append(extra)
    return phases


def _co_billed(rows: list[Evidence]) -> bool:
    """Require two disjoint pairs within the posting drift window."""
    previous = None
    pairs = 0
    for row in rows:
        if (
            previous is not None
            and previous.amount_cents != row.amount_cents
            and _gap(previous, row) <= 4
        ):
            pairs += 1
            if pairs == 2:
                return True
            previous = None
        else:
            previous = row
    return False


def _price_levels(rows: list[Evidence]) -> list[list[Evidence]]:
    """Small price differences alone cannot establish concurrent plans."""
    # Use the high end of each band as its fixed reference, so the result
    # is independent of same-day posting order and cannot drift by chaining.
    anchors = {}
    anchor = None
    for amount in sorted({row.amount_cents for row in rows}, reverse=True):
        if anchor is None or not compatible_price(anchor, amount):
            anchor = amount
        anchors[amount] = anchor

    bands = defaultdict(list)
    for row in rows:
        bands[anchors[row.amount_cents]].append(row)
    levels = []
    for band in bands.values():
        if _co_billed(band):
            exact = defaultdict(list)
            for row in band:
                exact[row.amount_cents].append(row)
            levels.extend(exact.values())
        else:
            levels.append(band)
    return sorted(levels, key=lambda level: level[0].posted_date)


def _tracks(rows: list[Evidence]) -> tuple[list[list[Evidence]], str | None]:
    # An exact fortnightly sequence with varying amounts can mimic two
    # monthly plans. Keep it intact, including a possible missed posting.
    if len(rows) >= 4:
        gaps = {_gap(a, b) for a, b in pairwise(rows)}
        if 14 in gaps and gaps <= {14, 28}:
            return [rows], None

    # Repeated *interleaved* price levels are evidence of separate plans.
    # Non-overlapping levels (including introductory prices) remain one track.
    prices = _price_levels(rows)
    repeated = [level for level in prices if len(level) >= 2]
    # Co-billing can turn slight price jitter into several exact levels.
    # Favor two established calendar phases within one stable price band.
    if len(repeated) > 2:
        amounts = [r.amount_cents for r in rows]
        if compatible_price(max(amounts), min(amounts)):
            phases = _phase_tracks(rows)
            if len(phases) > 1:
                return phases, "concurrent_phases"
    # One incidental price must not erase two recurring plans. Keep frequent
    # visits or multiple unexplained prices together as contradictory evidence.
    if (
        len(repeated) >= 2
        and len(prices) - len(repeated) <= 1
        and all((_typical_gap(level) or 0) >= 3 for level in repeated)
        and any(a[-1].posted_date >= b[0].posted_date for a, b in pairwise(repeated))
    ):
        return prices, "concurrent_amounts"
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


def _nearby_pairs(
    tracks: list[list[Evidence]],
    partitions: list[str],
    names: dict[str, Merchant],
    review_only: set[str],
):
    """Compare within exact partitions, plus labeled vs unlabeled postings."""
    indexed = sorted(
        ((i, row) for i, track in enumerate(tracks) for row in track),
        key=lambda pair: (pair[1].posted_date, pair[1].id),
    )
    # A processor entity alone cannot establish that two payees are related.
    processor = any(
        names[row.id].submerchant for _, row in indexed if row.id not in review_only
    )
    exact = defaultdict(list)
    by_label = defaultdict(list)
    for j, second in indexed:
        merchant = names[second.id]
        labeled = bool(merchant.plan)
        service = merchant.name if processor else ""
        day = second.posted_date.toordinal()
        for delta in range(8):
            same = exact.get((day - delta, partitions[j]), ())
            other = by_label.get((day - delta, not labeled, service), ())
            for i, first in chain(same, other):
                # A name-only cross-plan match cannot establish a rename.
                if names[first.id].name != merchant.name and (
                    first.id in review_only or second.id in review_only
                ):
                    continue
                yield i, first, j, second, delta
        exact[day, partitions[j]].append((j, second))
        by_label[day, labeled, service].append((j, second))


def _duplicates(
    tracks: list[list[Evidence]],
    partitions: list[str],
    names: dict[str, Merchant],
    review_only: set[str],
) -> tuple[dict[int, set[int]], set[str]]:
    """Collect both sides of a possible same-slot payment, without choosing a winner."""
    peers = defaultdict(set)
    disputed = set()
    drift = [_drift(_typical_gap(track) or 30) for track in tracks]
    for i, first, j, second, delta in _nearby_pairs(
        tracks, partitions, names, review_only
    ):
        if first.card_id == second.card_id:
            if delta or first.amount_cents != second.amount_cents:
                continue
        else:
            # Same-day postings have no established order.
            a, b = first.amount_cents, second.amount_cents
            if delta > max(drift[i], drift[j]) or not (
                compatible_price(a, b) or (delta == 0 and compatible_price(b, a))
            ):
                continue
        disputed.update((first.id, second.id))
        if i != j:
            peers[i].add(j)
            peers[j].add(i)
    return peers, disputed


def _candidates(
    rows: list[Evidence],
    names: dict[str, Merchant],
    common: list[Reason],
    review_only: set[str],
) -> tuple[list[Candidate], set[str]]:
    tracks = []
    splits = []
    partitions = []
    # Only duplicate review can compare plans. Resolve processor aliases
    # and card changes independently inside each exact plan.
    plans = defaultdict(list)
    for row in rows:
        merchant = names[row.id]
        fallback = merchant.name if row.id in review_only else ""
        plans[merchant.plan, fallback].append(row)
    for plan in plans.values():
        for payee in _payee_tracks(plan, names):
            for card_track in _card_tracks(payee):
                parts, split = _tracks(card_track)
                tracks.extend(parts)
                splits.extend([split] * len(parts))
                partitions.extend([payee[0].id] * len(parts))
    peers, disputed = _duplicates(tracks, partitions, names, review_only)
    # The first stable source ID is unique across the partition and carries
    # no raw provider text. A different cutoff can change this grouping hint.
    keys = [track[0].id for track in tracks]
    candidates = []
    for i, track in enumerate(tracks):
        reasons = [Reason(code) for code in sorted({names[r.id].basis for r in track})]
        reasons.extend(common)
        reasons.append(Reason("observations", (("count", len(track)),)))
        if splits[i] == "concurrent_amounts" and len(track) == 1:
            reasons.append(Reason("unmatched_amount"))
        elif splits[i] == "concurrent_phases" and len(track) == 1:
            reasons.append(Reason("unmatched_phase"))
        elif splits[i]:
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


def _payee_tracks(
    rows: list[Evidence], names: dict[str, Merchant]
) -> list[list[Evidence]]:
    """Resolve processor evidence within one entity or fallback name."""
    payees = {names[r.id].submerchant for r in rows if names[r.id].submerchant}
    if not payees:
        return [rows]
    # Preserve ordinary entity renames if a direct posting independently
    # identifies the sole processor payee. Never bridge two explicit payees.
    if len(payees) == 1 and any(
        m.entity_id and not m.submerchant and m.name in payees
        for m in (names[r.id] for r in rows)
    ):
        return [rows]
    tracks = defaultdict(list)
    for row in rows:
        name = names[row.id].name
        tracks[name if name in payees else None].append(row)
    return list(tracks.values())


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
    families = defaultdict(set)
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
            family = currency_bucket(row), kinds.get(row.id), merchant.name
            entities[family, merchant.plan].add(merchant.entity_id)
            families[family].add(merchant.entity_id)

    buckets = defaultdict(list)
    review_only = set()
    for row in observations:
        if row.id not in names:
            continue
        merchant = names[row.id]
        bucket = currency_bucket(row)
        kind = kinds.get(row.id)
        family = bucket, kind, merchant.name
        options = entities[family, merchant.plan]
        entity = merchant.entity_id
        ambiguous = not entity and len(options) > 1
        if not entity and len(options) == 1:
            entity = next(iter(options))
        elif not entity and not options and len(families[family]) == 1:
            # Broaden duplicate review only. Keep this name in its original,
            # separate track even if the entity also has same-plan aliases.
            entity = next(iter(families[family]))
            review_only.add(row.id)
        key = entity, "" if entity else merchant.name
        buckets[bucket, key, kind, ambiguous].append(row)

    groups = []
    for (bucket, _, kind, ambiguous), entries in buckets.items():
        reasons = []
        if ambiguous:
            reasons.append(Reason("ambiguous_merchant"))
        if kind:
            reasons.append(Reason(kind.value))
        if bucket == "legacy_unknown":
            reasons.append(Reason("legacy_unknown"))
        candidates, conflicts = _candidates(entries, names, reasons, review_only)
        groups.extend(candidates)
        disputed.update(conflicts)

    return Grouping(
        tuple(sorted(groups, key=lambda g: g.key)),
        selected.credits,
        tuple(sorted(excluded)),
        tuple(sorted(disputed)),
        as_of,
    )
