"""Fixture data and the historical evidence boundary."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Iterable, Literal
from zoneinfo import ZoneInfo


Split = Literal["development", "heldout"]
Frequency = Literal[
    "weekly", "biweekly", "monthly", "quarterly", "semiannual", "annual"
]
Kind = Literal[
    "subscription",
    "bill",
    "installment",
    "habitual",
    "transfer",
    "card_payment",
    "unclassified",
]
FREQUENCIES: tuple[Frequency, ...] = (
    "weekly",
    "biweekly",
    "monthly",
    "quarterly",
    "semiannual",
    "annual",
)
ANNUAL_COUNTS = dict(zip(FREQUENCIES, (52, 26, 12, 4, 2, 1), strict=True))
SEEDS: dict[Split, int] = {"development": 1103, "heldout": 7919}
VERSION = "v1"
LOCAL_ZONE = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class Evidence:
    id: str
    card_id: str
    institution_id: str
    posted_date: date | None
    amount_cents: int
    currency: str | None
    currency_source: str
    merchant_id: str | None
    merchant: str | None
    descriptor: str
    category: str | None
    predecessor_id: str | None
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class SourceHealth:
    connection_id: str
    card_ids: tuple[str, ...]
    state: Literal["ready", "failed", "disconnected"]
    last_sync_at: datetime | None
    coverage_start: date | None
    covered_through: date | None


@dataclass(frozen=True, slots=True)
class Event:
    observed_at: datetime
    sequence: int
    action: Literal["add", "replace", "remove", "health"]
    source_id: str
    connection_id: str
    evidence: Evidence | None = None
    pending: bool | None = None
    replaces_source_id: str | None = None
    health: SourceHealth | None = None
    provider_id: str | None = None


@dataclass(frozen=True, slots=True)
class Cutoff:
    """Independent knowledge time and inclusive New York posted date."""

    knowledge_at: datetime
    as_of: date

    def __post_init__(self) -> None:
        if self.knowledge_at.utcoffset() != timedelta(0):
            raise ValueError("cutoff knowledge time must be UTC")
        if self.as_of > self.knowledge_at.astimezone(LOCAL_ZONE).date():
            raise ValueError("posted cutoff cannot follow the local knowledge date")


@dataclass(frozen=True, slots=True)
class Replay:
    """The complete cutoff-limited view that can be passed to a detector."""

    evidence: tuple[Evidence, ...]
    sources: tuple[SourceHealth, ...]


@dataclass(frozen=True, slots=True)
class Window:
    name: str
    start: date
    end_exclusive: date


@dataclass(frozen=True, slots=True)
class WindowNet:
    window: str
    currency: str
    cents: int


@dataclass(frozen=True, slots=True)
class StreamTruth:
    stream_id: str
    merchant_family: str
    kind: Kind
    frequency: Frequency | None
    start: date
    end: date | None
    evidence_ids: tuple[str, ...]
    observed_slots: int
    eligible: bool
    currency: str | None
    expected_price_cents: int | None
    monthly_cents: int | None
    annual_cents: int | None
    renewal_status: Literal["observable", "nonrenewing", "censored", "not_applicable"]
    next_posted_renewal: date | None
    posted_net: tuple[WindowNet, ...]
    canonical_stream_id: str


@dataclass(frozen=True, slots=True)
class CutoffTruth:
    cutoff: Cutoff
    windows: tuple[Window, ...]
    streams: tuple[StreamTruth, ...]
    duplicate_pairs: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    scenarios: tuple[str, ...]
    owner_id: str
    source_ids: tuple[str, ...]
    primary_frequency: Frequency
    primary_stream_id: str
    primary_cutoff: Cutoff
    events: tuple[Event, ...]
    truth: tuple[CutoffTruth, ...]


def event_order(event: Event) -> tuple[datetime, int, str]:
    return event.observed_at, event.sequence, event.source_id


def replay(case: Case, cutoff: Cutoff) -> Replay:
    """Resolve committed versions before filtering dates and projecting evidence."""
    current: dict[tuple[str, str], Event] = {}
    sources: dict[str, SourceHealth] = {}
    for event in case.events:
        if event.observed_at > cutoff.knowledge_at:
            break
        key = (event.connection_id, event.source_id)
        if event.health is not None:
            health = event.health
            if (
                health.coverage_start is not None
                and health.coverage_start > cutoff.as_of
            ):
                health = replace(health, coverage_start=None, covered_through=None)
            elif (
                health.covered_through is not None
                and health.covered_through > cutoff.as_of
            ):
                health = replace(health, covered_through=cutoff.as_of)
            sources[event.connection_id] = health
        elif event.action == "remove":
            current.pop(key, None)
        else:
            predecessor = event.replaces_source_id
            if predecessor is not None:
                current.pop((event.connection_id, predecessor), None)
            current[key] = event

    visible = []
    for event in current.values():
        row = event.evidence
        health = sources.get(event.connection_id)
        if (
            row is not None
            and not event.pending
            and row.posted_date is not None
            and row.posted_date <= cutoff.as_of
            and (health is None or health.state != "disconnected")
        ):
            visible.append(event)
    return Replay(
        tuple(event.evidence for event in sorted(visible, key=event_order)),
        tuple(sources[key] for key in sorted(sources)),
    )


def content_bytes(value: object) -> bytes:
    """Canonical JSON for content digests and byte-for-byte replay checks."""

    def encode(obj: object) -> object:
        if isinstance(obj, (date, datetime)):
            return obj.isoformat()
        if is_dataclass(obj) and not isinstance(obj, type):
            return asdict(obj)
        raise TypeError(f"Cannot encode {type(obj).__name__}")

    return json.dumps(
        value,
        default=encode,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")


def content_digest(values: Iterable[object]) -> str:
    digest = sha256()
    for value in values:
        digest.update(content_bytes(value))
        digest.update(b"\n")
    return digest.hexdigest()
