"""Normalize payee identity locally. Never persist these hints as stream IDs."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.reporting.domain import Evidence

# Do not remove bare numbers, including product names and plan numbers.
_SUFFIX = re.compile(
    r"(?:(?<!\S)(?:pos|terminal|term|order|ord|txn|transaction|ref|reference)"
    r"(?=[\s:#\d-])(?:\s+(?:id|no\.?|number))?\s*(?::\s*)?[#-]?\s*"
    r"(?=[\w-]*\d)[\w-]+"
    r"|\s*/\s*\d{4,}|(?<!\S)#\d{5,})\s*$"
)
_PROCESSOR = re.compile(
    r"^(?:pay\s*pal|pp|stripe|sq|square|tst|toast|shopify|shop pay|"
    r"amazon pay|apple pay|apple\.com/bill|google pay|google|venmo|"
    r"cash app|[\w-]+ pay)"
    r"(?:\s+holdings?)?"
    r"(?:,?\s+(?:inc|incorporated|corp|corporation|llc|ltd|limited)\.?)?"
    r"(?:\s*[*:/#-]+\s*|$)"
)
# A bare marker binds a digit-led token. Number qualifiers need a digit,
# preserving names like "Plan Number Nine". ID, identifier and code also
# permit alphabetic IDs. Read one token with alphanumeric endpoints, bounded
# by whitespace, list separators or brackets. Retain all internal punctuation
# verbatim rather than guessing whether an unfamiliar component is disposable.
_BOUNDARIES = ",;|()[]{}"
_TOKEN_CHAR = rf"[^\s{re.escape(_BOUNDARIES)}]"
_FIELD_BREAKS = str.maketrans(dict.fromkeys(_BOUNDARIES, " "))
_PLAN = re.compile(
    r"(?:\b|(?<=_))(plan|tier|package)[\W_]*"
    r"(?:(?:identifier|id|code)(?=[\W_]|\d)[\W_]*"
    rf"|(?:number|no|num|nbr)(?=[\W_]|\d)[\W_]*(?={_TOKEN_CHAR}*\d)"
    r"|(?=\d))"
    rf"([^\W_](?:{_TOKEN_CHAR}*[^\W_])?)"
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


def _fold(value: str | None) -> str:
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def _words(text: str) -> str:
    """Preserve letters, marks and numbers, including non-Latin service names."""
    words = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in text)
    return " ".join(words.split())


def _strip_suffixes(text: str) -> tuple[str, bool]:
    # After plan extraction, empty brackets and list separators are ordinary
    # boundaries. Only complete, trailing administrative fields are removable.
    text = text.translate(_FIELD_BREAKS).strip()
    original = text
    while suffix := _SUFFIX.search(text):
        text = text[: suffix.start()].rstrip()
    return text, text != original


def normalize(value: str | None) -> str:
    # Classification still needs the full description, including plan text.
    text = _PLAN.sub(r"\1 \2", _fold(value))
    remainder, _ = _strip_suffixes(text)
    return _words(remainder)


def _payee(value: str | None, plans: set[str]) -> tuple[bool, str, bool]:
    """Return processor presence, payee and whether metadata was removed."""

    def collect(match: re.Match[str]) -> str:
        plans.add(f"{match[1]} {match[2]}")
        return " "

    text = _PLAN.sub(collect, _fold(value)).strip(" " + _BOUNDARIES)
    prefix = _PROCESSOR.match(text)
    remainder, metadata = _strip_suffixes(text[prefix.end() :] if prefix else text)
    # A bare processor followed only by metadata has no payee delimiter.
    if not prefix and _PROCESSOR.fullmatch(remainder):
        return True, "", metadata
    name = _words(remainder)
    if not any(c.isalpha() for c in name):
        name = ""
    return bool(prefix), name, metadata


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


def identify(row: Evidence) -> Merchant | None:
    """Return None for an anonymous processor, even when it has an entity ID."""
    # Repeated labels across fields are echoes. Keep every distinct value.
    plans: set[str] = set()
    merchant_processor, merchant, merchant_metadata = _payee(row.merchant, plans)
    descriptor_processor, descriptor, descriptor_metadata = _payee(
        row.descriptor, plans
    )
    processor = merchant_processor or descriptor_processor
    metadata = merchant_metadata or descriptor_metadata
    if processor or metadata:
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
    if not name and (processor or plans or metadata):
        return None
    if processor:
        submerchant = name
        basis = "processor_payee"
    elif entity:
        basis = "merchant_id"
    elif name:
        basis = "merchant" if merchant else "descriptor"
    else:
        return None
    return Merchant(entity, name, submerchant, " ".join(sorted(plans)), basis)
