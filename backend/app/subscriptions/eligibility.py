"""Evidence boundaries for a single owner and committed input generation."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from app.reporting.domain import CurrencySource, Evidence, StreamKind
from app.reporting.money import is_supported_currency

from .merchant import identify, normalize

if TYPE_CHECKING:
    from .store import EvidenceRow


def to_evidence(row: EvidenceRow) -> Evidence:
    """Map a row from load_evidence. Pending and removed versions are absent."""
    return Evidence(
        row.source_id,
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


def currency_bucket(row: Evidence) -> str | None:
    """A legacy bucket permits review only. Never pass it to Money."""
    if row.currency_source == CurrencySource.LEGACY_UNKNOWN and row.currency == "USD":
        return "legacy_unknown"
    if row.currency_source in (CurrencySource.EXPLICIT, CurrencySource.OWNER_CONFIRMED):
        if is_supported_currency(row.currency):
            return row.currency
    return None


def non_spend_kind(row: Evidence) -> StreamKind | None:
    """Separate non-spend tracks even when a merchant also has real purchases."""
    category = normalize(row.category)
    descriptor = normalize(row.descriptor)
    # Plaid's primary "Loan Payments" also covers installments. Look for
    # the actual payment instruction, not a service with "card payment" in its name.
    if (
        re.search(r"\bcard payments?$", category)
        or re.search(r"\bpayment thank you\b", descriptor)
        or re.search(r"\bach (?:credit )?card (?:payment|pmt)\b", descriptor)
        or re.search(r"\bcard (?:payment|pmt)(?: online)?(?: \d+)?$", descriptor)
        or (
            category == "loan payments"
            and re.search(
                r"\bcard (?:payment|pmt) (?:to|from|via|received|ending|bank)\b",
                descriptor,
            )
        )
    ):
        return StreamKind.CARD_PAYMENT
    if category.startswith("transfer") or re.match(
        r"^(?:(?:ach|bank|wire) )?transfer(?: |$)", descriptor
    ):
        return StreamKind.TRANSFER
    return None


@dataclass(frozen=True, slots=True, order=True)
class Excluded:
    id: str
    reason: str


@dataclass(frozen=True, slots=True)
class Eligible:
    purchases: tuple[Evidence, ...]
    non_spend: tuple[Evidence, ...]
    credits: tuple[Evidence, ...]
    excluded: tuple[Excluded, ...]
    disputed_ids: tuple[str, ...]


def _current(rows: Sequence[Evidence], as_of: date) -> dict[str, set[Evidence]]:
    # Version selection precedes date filtering. A correction moving a posted date
    # outside the period cannot resurrect an older version inside the period.
    current: dict[str, set[Evidence]] = {}
    for row in rows:
        versions = current.get(row.id)
        if not versions or row.observed_at > next(iter(versions)).observed_at:
            current[row.id] = {row}
        elif row.observed_at == next(iter(versions)).observed_at:
            versions.add(row)
    return {
        key: {r for r in versions if r.posted_date is None or r.posted_date <= as_of}
        for key, versions in current.items()
    }


def _predecessors(
    current: dict[str, set[Evidence]],
) -> tuple[set[str], set[str]]:
    """Quarantine conflicting versions, forks and cycles, including missing roots."""
    adjacent: dict[str, set[str]] = defaultdict(set)
    replaced = set()
    conflicts = set()
    for key, versions in current.items():
        if len(versions) > 1:
            conflicts.add(key)
        for row in versions:
            parent = row.predecessor_id
            if parent is None or row.posted_date is None:
                continue
            if parent in replaced:
                conflicts.add(parent)
            replaced.add(parent)
            adjacent[parent].add(key)
            adjacent[key].add(parent)

    # A valid component is a chain with exactly one unreplaced endpoint.
    seen = set()
    for root in adjacent:
        if root in seen:
            continue
        component = set()
        stack = [root]
        while stack:
            node = stack.pop()
            if node not in component:
                component.add(node)
                stack.extend(adjacent[node])
        seen.update(component)
        if component & conflicts or len(component - replaced) != 1:
            conflicts.update(component)
    return replaced, conflicts


def eligible(rows: Sequence[Evidence], as_of: date) -> Eligible:
    """Resolve posted evidence after caller selects generation and knowledge time."""
    current = _current(rows, as_of)
    replaced, conflicts = _predecessors(current)
    purchases, credits, excluded, disputed = [], [], [], []
    non_spend = []
    for key, versions in current.items():
        if not versions:
            continue
        row = next(iter(versions))
        if key in conflicts:
            disputed.append(key)
            excluded.append(Excluded(key, "conflicting_evidence"))
        elif row.posted_date is None:
            excluded.append(Excluded(key, "missing_date"))
        elif key in replaced:
            excluded.append(Excluded(key, "replaced"))
        elif row.amount_cents == 0:
            excluded.append(Excluded(key, "zero"))
        elif currency_bucket(row) is None:
            excluded.append(Excluded(key, "unknown_currency"))
        elif kind := non_spend_kind(row):
            excluded.append(Excluded(key, kind.value))
            if row.amount_cents > 0:
                non_spend.append(row)
        elif row.amount_cents < 0:
            credits.append(row)
        else:
            purchases.append(row)

    def order(row: Evidence):
        return row.posted_date, row.id

    return Eligible(
        tuple(sorted(purchases, key=order)),
        tuple(sorted(non_spend, key=order)),
        tuple(sorted(credits, key=order)),
        tuple(sorted(excluded)),
        tuple(sorted(disputed)),
    )


def _replacement_keys(row: Evidence) -> tuple[tuple, ...]:
    if (
        row.posted_date is None
        or row.amount_cents <= 0
        or not is_supported_currency(currency_bucket(row))
        or (merchant := identify(row)) is None
    ):
        return ()
    # An ordinary descriptor can match a processor descriptor by exact
    # payee. Only two ordinary descriptors can match by entity alone.
    common = (row.card_id, row.currency, row.amount_cents, non_spend_kind(row))
    return tuple((common, key) for key in {merchant.key, merchant.named_key})


def replacement_pairs(
    removed: Sequence[Evidence], added: Sequence[Evidence]
) -> tuple[tuple[str, str], ...]:
    """Link old to new local IDs within ONE owner reconciliation.

    Inputs are the final removed and added sets, one version each. Unmatched
    removals retain their old decisions for review. Never apply this heuristic
    to two still-present charges.
    """
    old = {row.id: row for row in removed}
    pairs: dict[str, list[str]] = defaultdict(list)
    possible: dict[str, set[str]] = defaultdict(set)
    # Index by the exact fields required for a fuzzy replacement. Look up
    # seven civil dates per addition instead of scanning all removed rows.
    index = defaultdict(list)
    for prior in removed:
        for key in _replacement_keys(prior):
            index[key, prior.posted_date.toordinal()].append(prior.id)
    for row in added:
        if row.id in old:
            pairs[row.id].append(row.id)
        elif row.predecessor_id is not None:
            if row.predecessor_id in old:
                pairs[row.predecessor_id].append(row.id)
        else:
            for key in _replacement_keys(row):
                for delta in range(-3, 4):
                    for prior_id in index.get(
                        (key, row.posted_date.toordinal() + delta), ()
                    ):
                        possible[prior_id].add(row.id)

    # Explicit links win. For all other links require uniqueness on BOTH ends.
    choices = possible | pairs
    claimed: dict[str, int] = defaultdict(int)
    for matches in choices.values():
        for new in matches:
            claimed[new] += 1
    return tuple(
        sorted(
            (prior, new)
            for prior, matches in choices.items()
            if len(matches) == 1
            for new in matches
            if claimed[new] == 1
        )
    )
