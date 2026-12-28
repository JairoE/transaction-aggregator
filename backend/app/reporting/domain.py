"""Portable reporting inputs and frozen snapshots."""

from __future__ import annotations

import re
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Protocol
from unicodedata import normalize as normalize_unicode

from app.card_masks import normalize_card_mask

from .money import MAX_SAFE_JSON_INTEGER, validate_cents, validate_currency
from .money import Equivalents as Equivalents
from .money import Frequency as Frequency
from .money import Money as Money
from .money import normalize as normalize

SNAPSHOT_SCHEMA_VERSION = 1
_CARD_NUMBER_IN_LABEL = re.compile(r"\d(?:[\W_]*\d){12}")


def _safe_bank_label(label: str | None) -> str | None:
    """Drop labels containing at least 13 digits grouped with optional separators."""
    if label is not None and _CARD_NUMBER_IN_LABEL.search(
        normalize_unicode("NFKC", label)
    ):
        return None
    return label


def utc_datetime(value: datetime) -> datetime:
    """Normalize an aware instant to UTC."""
    if not isinstance(value, datetime):
        raise TypeError("expected a datetime")
    if value.utcoffset() is None:
        raise ValueError("expected a timezone-aware datetime")
    return value.astimezone(UTC)


def _validate_civil_date(value: date) -> None:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise TypeError("expected a civil date")


class Clock(Protocol):
    def now(self) -> datetime:
        """Return the current aware UTC instant."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class Period:
    start: date
    end_exclusive: date

    def __post_init__(self) -> None:
        _validate_civil_date(self.start)
        _validate_civil_date(self.end_exclusive)
        if self.start >= self.end_exclusive:
            raise ValueError("period start must precede its exclusive end")

    def __contains__(self, day: date) -> bool:
        _validate_civil_date(day)
        return self.start <= day < self.end_exclusive


class CurrencySource(StrEnum):
    EXPLICIT = "explicit"
    MISSING = "missing"
    LEGACY_UNKNOWN = "legacy_unknown"
    UNSUPPORTED = "unsupported"
    OWNER_CONFIRMED = "owner_confirmed"


@dataclass(frozen=True, slots=True)
class Evidence:
    """One posted version identified by its stable local source ID."""

    id: str
    card_id: str
    institution_id: str
    posted_date: date | None
    amount_cents: int
    currency: str | None
    currency_source: CurrencySource
    merchant_id: str | None
    merchant: str | None
    descriptor: str
    category: str | None
    predecessor_id: str | None
    observed_at: datetime

    def __post_init__(self) -> None:
        if self.posted_date is not None:
            _validate_civil_date(self.posted_date)
        validate_cents(self.amount_cents)
        object.__setattr__(
            self, "currency_source", CurrencySource(self.currency_source)
        )
        object.__setattr__(self, "observed_at", utc_datetime(self.observed_at))

    def is_visible(self, as_of: date, knowledge_at: datetime) -> bool:
        """Test inclusive date and time cutoffs for a selected evidence version."""
        _validate_civil_date(as_of)
        return self.observed_at <= utc_datetime(knowledge_at) and (
            self.posted_date is not None and self.posted_date <= as_of
        )


class StreamKind(StrEnum):
    SUBSCRIPTION = "subscription"
    BILL = "bill"
    INSTALLMENT = "installment"
    HABITUAL = "habitual"
    TRANSFER = "transfer"
    CARD_PAYMENT = "card_payment"
    UNCLASSIFIED = "unclassified"


class Confidence(StrEnum):
    HIGH = "high"
    PROBABLE = "probable"
    POSSIBLE = "possible"


class Lifecycle(StrEnum):
    ACTIVE = "active"
    LATE = "late"
    POSSIBLY_CANCELED = "possibly_canceled"
    CANCELED = "canceled"
    DISMISSED = "dismissed"
    UNSUPPORTED = "unsupported"
    MERGED = "merged"


class ChargeRole(StrEnum):
    PURCHASE = "purchase"
    REFUND = "refund"


class SourceState(StrEnum):
    READY = "ready"
    SYNCING = "syncing"
    STALE = "stale"
    NEEDS_RECONNECT = "needs_reconnect"
    CONSENT_EXPIRED = "consent_expired"
    PROVIDER_DEGRADED = "provider_degraded"
    DISCONNECTED = "disconnected"


class SourceAction(StrEnum):
    NONE = "none"
    SYNC = "sync"
    RECONNECT = "reconnect"
    RENEW_CONSENT = "renew_consent"


type ReportValue = Money | date | str | int | bool | None
type FactValue = ReportValue | tuple[ReportValue, ...]
type JsonValue = None | bool | int | str | list[JsonValue] | dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class Totals:
    currency: str
    actual_cents: int | None = None
    prior_actual_cents: int | None = None
    delta_cents: int | None = None
    monthly_cents: int | None = None
    annual_cents: int | None = None
    upcoming_cents: int | None = None

    def __post_init__(self) -> None:
        validate_currency(self.currency)
        for cents in (
            self.actual_cents,
            self.prior_actual_cents,
            self.delta_cents,
        ):
            if cents is not None:
                validate_cents(cents)
        for cents in (self.monthly_cents, self.annual_cents, self.upcoming_cents):
            if cents is not None:
                validate_cents(cents)
                if cents < 0:
                    raise ValueError("forecast totals must be nonnegative")


@dataclass(frozen=True, slots=True)
class Renewal:
    stream_id: str
    date: date
    amount: Money

    def __post_init__(self) -> None:
        _validate_civil_date(self.date)
        if self.amount.cents <= 0:
            raise ValueError("renewal amount must be positive")


@dataclass(frozen=True, slots=True)
class Change:
    kind: str
    stream_id: str
    related_id: str | None = None
    before: ReportValue = None
    after: ReportValue = None


@dataclass(frozen=True, slots=True)
class Charge:
    date: date
    amount: Money

    def __post_init__(self) -> None:
        _validate_civil_date(self.date)


@dataclass(frozen=True, slots=True)
class HistoryCharge(Charge):
    role: ChargeRole
    institution: str | None = None
    card: str | None = None
    mask: str | None = None

    def __post_init__(self) -> None:
        Charge.__post_init__(self)
        role = ChargeRole(self.role)
        if role is ChargeRole.PURCHASE and self.amount.cents <= 0:
            raise ValueError("purchase amount must be positive")
        if role is ChargeRole.REFUND and self.amount.cents >= 0:
            raise ValueError("refund amount must be negative")
        object.__setattr__(self, "role", role)
        object.__setattr__(self, "institution", _safe_bank_label(self.institution))
        object.__setattr__(self, "card", _safe_bank_label(self.card))
        object.__setattr__(self, "mask", normalize_card_mask(self.mask))


@dataclass(frozen=True, slots=True)
class Reason:
    code: str
    facts: tuple[tuple[str, FactValue], ...] = ()

    def __post_init__(self) -> None:
        keys = {key for key, _ in self.facts}
        if any(type(key) is not str for key in keys):
            raise TypeError("reason fact keys must be strings")
        if len(keys) != len(self.facts):
            raise ValueError("reason fact keys must be unique")


@dataclass(frozen=True, slots=True)
class Item:
    stream_id: str
    version: int
    name: str
    merchant: str | None
    institution: str | None
    mask: str | None
    kind: StreamKind
    frequency: Frequency | None
    confidence: Confidence
    decision: str
    lifecycle: Lifecycle
    included: bool
    last: Charge | None
    previous: Charge | None
    expected: Money | None
    next_date: date | None
    monthly: Money | None
    annual: Money | None
    reasons: tuple[Reason, ...]
    history: tuple[HistoryCharge, ...]
    duplicate_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.expected is not None and self.expected.cents <= 0:
            raise ValueError("expected amount must be positive")
        equivalents = (self.monthly, self.annual)
        if any(amount is not None and amount.cents < 0 for amount in equivalents):
            raise ValueError("equivalent amounts must be nonnegative")
        currencies = {
            amount.currency
            for amount in (self.expected, *equivalents)
            if amount is not None
        }
        if len(currencies) > 1:
            raise ValueError("forecast amounts must use the same currency")
        if self.next_date is not None:
            _validate_civil_date(self.next_date)
        object.__setattr__(self, "institution", _safe_bank_label(self.institution))
        object.__setattr__(self, "mask", normalize_card_mask(self.mask))
        for field_name in ("last", "previous"):
            charge = getattr(self, field_name)
            if isinstance(charge, HistoryCharge):
                object.__setattr__(self, field_name, Charge(charge.date, charge.amount))


@dataclass(frozen=True, slots=True)
class SourceHealth:
    connection_id: str
    institution: str
    cache_as_of: datetime | None
    state: SourceState
    action: SourceAction
    warnings: tuple[str, ...] = ()
    earliest_posted_date: date | None = None
    latest_posted_date: date | None = None

    def __post_init__(self) -> None:
        institution = _safe_bank_label(self.institution)
        if institution is None:
            object.__setattr__(self, "institution", "Unknown institution")
        if self.earliest_posted_date is not None:
            _validate_civil_date(self.earliest_posted_date)
        if self.latest_posted_date is not None:
            _validate_civil_date(self.latest_posted_date)
        if self.cache_as_of is not None:
            object.__setattr__(self, "cache_as_of", utc_datetime(self.cache_as_of))
        object.__setattr__(self, "state", SourceState(self.state))
        object.__setattr__(self, "action", SourceAction(self.action))


@dataclass(frozen=True, slots=True)
class Snapshot:
    schema_version: int
    algorithm_version: str
    config_version: str
    as_of: date
    knowledge_at: datetime
    generation: int
    decision_version: int
    period: Period
    comparison: Period
    previous_report_id: str | None
    active_count: int
    confirmed_count: int
    candidate_count: int
    totals: tuple[Totals, ...]
    renewals: tuple[Renewal, ...]
    changes: tuple[Change, ...]
    items: tuple[Item, ...]
    sources: tuple[SourceHealth, ...]
    warnings: tuple[str, ...]
    partial: bool

    def __post_init__(self) -> None:
        _validate_civil_date(self.as_of)
        object.__setattr__(self, "knowledge_at", utc_datetime(self.knowledge_at))
        for name in (
            "schema_version",
            "generation",
            "decision_version",
            "active_count",
            "confirmed_count",
            "candidate_count",
        ):
            number = getattr(self, name)
            if type(number) is not int:
                raise TypeError(f"{name} must be an integer")
            if number < 0:
                raise ValueError(f"{name} must be nonnegative")
            if number > MAX_SAFE_JSON_INTEGER:
                raise OverflowError(f"{name} exceeds the safe JSON integer range")
        if len({total.currency for total in self.totals}) != len(self.totals):
            raise ValueError("snapshot totals must have unique currencies")

    @property
    def upcoming_count(self) -> int:
        return len(self.renewals)

    def to_json_dict(self) -> dict[str, JsonValue]:
        """Return fresh JSON primitives for persistence or the API."""
        payload = {
            field.name: _json_value(getattr(self, field.name)) for field in fields(self)
        }
        payload["upcoming_count"] = self.upcoming_count
        return payload


_SNAPSHOT_RECORDS = (Period, Totals, Renewal, Item, Charge, HistoryCharge, SourceHealth)


def _json_value(value: object) -> JsonValue:
    if isinstance(value, tuple):
        return [_json_value(entry) for entry in value]
    if type(value) is Change:
        return {
            "kind": _json_atom(value.kind),
            "stream_id": _json_atom(value.stream_id),
            "related_id": _json_atom(value.related_id),
            "before": _json_atom(value.before),
            "after": _json_atom(value.after),
        }
    if type(value) is Reason:
        return {
            "code": _json_atom(value.code),
            "facts": {
                key: [_json_atom(entry) for entry in fact]
                if isinstance(fact, tuple)
                else _json_atom(fact)
                for key, fact in value.facts
            },
        }
    if is_dataclass(value) and type(value) in _SNAPSHOT_RECORDS:
        return {
            field.name: _json_value(getattr(value, field.name))
            for field in fields(value)
        }
    return _json_atom(value)


def _json_atom(value: object) -> JsonValue:
    if type(value) is Money:
        return {"currency": value.currency, "cents": value.cents}
    if isinstance(value, StrEnum):
        return value.value
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        if not -MAX_SAFE_JSON_INTEGER <= value <= MAX_SAFE_JSON_INTEGER:
            raise OverflowError("report value exceeds the safe JSON integer range")
        return value
    if isinstance(value, datetime):
        return utc_datetime(value).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("report value has no JSON representation")
