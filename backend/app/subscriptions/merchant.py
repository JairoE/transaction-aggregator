"""Normalize payee identity locally. Never persist these hints as stream IDs."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.reporting.domain import Evidence

# Do not remove bare numbers, including product names and plan numbers.
_SUFFIX = re.compile(
    r"(?:\s+(?:pos|terminal|term|order|ord|txn|transaction|ref)"
    r"(?:\s+(?:id|no|number))?\s*[:#-]?\s*(?=[\w-]*\d)[\w-]+"
    r"|\s*/\s*\d{4,}|(?<!plan)(?<!tier)(?<!package)\s+#\d{5,})\s*$"
)
_PROCESSOR = re.compile(
    r"^(?:pay\s*pal|pp|stripe|sq|square|tst|toast|shopify|shop pay|"
    r"amazon pay|apple pay|apple\.com/bill|google pay|google|venmo|"
    r"cash app|[\w-]+ pay)"
    r"(?:\s+holdings?)?"
    r"(?:,?\s+(?:inc|incorporated|corp|corporation|llc|ltd|limited)\.?)?"
    r"(?:\s*[*:/#-]+\s*|$)"
)
_PLAN = re.compile(r"\b(?:plan|tier|package)\s*\d+\b")


def _fold(value: str | None) -> str:
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def normalize(value: str | None) -> str:
    """Preserve letters, marks and numbers, including non-Latin service names."""
    text = _SUFFIX.sub("", _fold(value))
    words = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in text)
    return " ".join(words.split())


def _payee(value: str | None) -> tuple[bool, str]:
    text = _SUFFIX.sub("", _fold(value))
    prefix = _PROCESSOR.match(text)
    name = normalize(text[prefix.end() :] if prefix else text)
    if not any(c.isalpha() for c in name):
        name = ""
    return bool(prefix), name


@dataclass(frozen=True, slots=True)
class Merchant:
    # entity_id takes precedence over name except for processor submerchants.
    entity_id: str | None
    name: str
    submerchant: str
    plan: str
    basis: str

    @property
    def key(self) -> tuple[str | None, str, str]:
        return (
            self.entity_id,
            self.submerchant if self.entity_id else self.name,
            self.plan,
        )


def identify(row: Evidence) -> Merchant | None:
    """Return None for an anonymous processor, even when it has an entity ID."""
    merchant_processor, merchant = _payee(row.merchant)
    descriptor_processor, descriptor = _payee(row.descriptor)
    if merchant_processor and descriptor_processor and merchant and descriptor:
        if merchant != descriptor:
            return None  # conflicting explicit submerchants
    entity = row.merchant_id or None
    # An explicit processor payee outranks an alias, even one we don't
    # recognize as a processor. A prefix echoing an ordinary merchant
    # adds no identity information and must not break entity-based renames.
    explicit_payee = descriptor if descriptor_processor else ""
    name = explicit_payee or merchant or descriptor
    submerchant = ""
    if merchant_processor or (
        descriptor_processor and (not merchant or name != merchant)
    ):
        if name in {"", "payment", "purchase", "online payment", "recurring payment"}:
            return None
        submerchant = name
        basis = "processor_payee"
    elif entity:
        basis = "merchant_id"
    elif name:
        basis = "merchant" if merchant else "descriptor"
    else:
        return None
    plan = _PLAN.search(merchant) or _PLAN.search(descriptor)
    return Merchant(entity, name, submerchant, plan[0] if plan else "", basis)
