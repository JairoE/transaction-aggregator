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
    r"|\s*/\s*\d{4,}|\s+#\d{5,})\s*$"
)
_PROCESSOR = re.compile(
    r"^(?:pay\s*pal|pp|stripe|sq|square|tst|toast|shopify|shop pay|"
    r"amazon pay|apple pay|apple\.com/bill|google pay|google|venmo|"
    r"cash app|[\w-]+ pay)"
    r"(?:\s+holdings?)?"
    r"(?:,?\s+(?:inc|incorporated|corp|corporation|llc|ltd|limited)\.?)?"
    r"(?:\s*[*:/#-]+\s*|$)"
)
_PLAN = re.compile(
    r"(?:\b|(?<=_))(plan|tier|package)[\W_]*"
    r"(?:(?:id|identifier|number|no|num|nbr|code)[\W_]*)?(\d+)(?=\b|_)"
)
# ACH entry classes and bank reference fields can follow either instruction.
# Require a numeric component in the reference and consume only complete suffixes.
_BANK_METADATA = re.compile(
    r"(?: (?:auto ?(?:pay|pmt)|(?:web|ppd|ccd|tel|trace|company|ref|reference)"
    r"(?: (?:id|no|number))? [a-z]*\d[a-z0-9]*))+$"
)
# Only an entire label composed of transaction metadata is anonymous.
# A network or payment word inside a real service name stays intact.
_PLACEHOLDER = re.compile(
    r"\b(?:online|recurring|automatic|mobile|wallet|card|credit|debit|"
    r"payment|purchase|pmt|transaction|point of sale|pos|ach|transfer|"
    r"visa|master ?card|mc|amex|american express|discover|check ?card|"
    r"ending(?: in)? \d+|x*\d+)\b"
)


def without_bank_metadata(text: str) -> str:
    """Trim administrative fields from normalized payment instructions."""
    return _BANK_METADATA.sub("", text)


def _specific_payee(name: str) -> str:
    if not _PLACEHOLDER.sub("", without_bank_metadata(name)).strip():
        return ""
    return name


def _clean(value: str | None) -> str:
    text = " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())
    # Canonicalize marked numbers first. A slash or hash may introduce either
    # a plan number or an unrelated order reference.
    return _SUFFIX.sub("", _PLAN.sub(r"\1 \2", text))


def _words(text: str) -> str:
    """Preserve letters, marks and numbers, including non-Latin service names."""
    words = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in text)
    return " ".join(words.split())


def normalize(value: str | None) -> str:
    return _words(_clean(value))


def _payee(value: str | None) -> tuple[bool, str]:
    text = _clean(value)
    prefix = _PROCESSOR.match(text)
    name = _words(text[prefix.end() :] if prefix else text)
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
        if self.entity_id and not self.submerchant:
            return self.entity_id, "", self.plan
        return self.named_key

    @property
    def named_key(self) -> tuple[str | None, str, str]:
        return self.entity_id, self.name, self.plan

    @property
    def service(self) -> str:
        """Compare payees across missing plan labels for duplicate review only."""
        return " ".join(_PLAN.sub(" ", self.name).split()) or self.name


def identify(row: Evidence) -> Merchant | None:
    """Return None for an anonymous processor, even when it has an entity ID."""
    merchant_processor, merchant = _payee(row.merchant)
    descriptor_processor, descriptor = _payee(row.descriptor)
    processor = merchant_processor or descriptor_processor
    if processor:
        # Either field can supply the payee, even when the other is only a
        # processor prefix. Generic transaction labels supply no identity.
        merchant = _specific_payee(merchant)
        descriptor = _specific_payee(descriptor)
    if merchant_processor and descriptor_processor and merchant and descriptor:
        if merchant != descriptor:
            return None  # conflicting explicit submerchants
    entity = row.merchant_id or None
    # A provider can echo the payee in merchant while the entity identifies
    # the processor. Keep the payee even when the two names agree.
    explicit_payee = descriptor if descriptor_processor else ""
    name = explicit_payee or merchant or descriptor
    submerchant = ""
    if processor:
        if not name:
            return None
        submerchant = name
        basis = "processor_payee"
    elif entity:
        basis = "merchant_id"
    elif name:
        basis = "merchant" if merchant else "descriptor"
    else:
        return None
    # A shared tier or an echoed plan must not mask a second, distinct ID.
    plans = {m[0] for text in (merchant, descriptor) for m in _PLAN.finditer(text)}
    return Merchant(entity, name, submerchant, " ".join(sorted(plans)), basis)
