"""Validated owner decisions, separate from detector confidence."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from enum import Enum
from typing import Literal

from app.reporting.domain import Frequency, Money

from .detection import Prediction


class _Unset(Enum):
    VALUE = "unset"


UNSET = _Unset.VALUE
_ACTIONS = frozenset(
    {
        "confirm",
        "dismiss",
        "restore",
        "cancel",
        "edit",
        "merge",
        "split",
        "confirm_currency",
    }
)


@dataclass(frozen=True, slots=True)
class SplitPart:
    # These are immutable EvidenceVersion IDs. Reconciliation pins their
    # stable Source IDs only after the writer proves the current versions.
    evidence_ids: tuple[str, ...]
    retain_id: bool = False
    confirmed: bool | None = None
    dismissed: bool | None = None
    name: str | None | _Unset = UNSET
    frequency: Frequency | None | _Unset = UNSET
    expected: Money | None | _Unset = UNSET


@dataclass(frozen=True, slots=True)
class SplitSourceResolutionCommand:
    """Choose one exact current source within an already committed split."""

    generation: int
    decision_version: int
    split_parent_id: str
    split_parent_version: int
    evidence_version_id: str
    effective_date: date
    disposition: Literal["pin", "exclude"]
    target_stream_id: str | None = None
    target_version: int | None = None

    def __post_init__(self) -> None:
        if (
            any(
                type(value) is not int or value < 0
                for value in (
                    self.generation,
                    self.decision_version,
                    self.split_parent_version,
                )
            )
            or any(
                type(value) is not str or not value or len(value) > 36
                for value in (self.split_parent_id, self.evidence_version_id)
            )
            or type(self.effective_date) is not date
            or self.disposition not in ("pin", "exclude")
        ):
            raise ValueError("invalid split source resolution")
        if self.disposition == "pin":
            if (
                type(self.target_stream_id) is not str
                or not self.target_stream_id
                or len(self.target_stream_id) > 36
                or type(self.target_version) is not int
                or self.target_version < 0
            ):
                raise ValueError("pin needs an exact split child version")
        elif self.target_stream_id is not None or self.target_version is not None:
            raise ValueError("exclude cannot name a child")


@dataclass(frozen=True, slots=True)
class DecisionCommand:
    stream_id: str
    version: int
    decision_version: int
    generation: int
    action: str
    effective_date: date
    name: str | None | _Unset = UNSET
    frequency: Frequency | None | _Unset = UNSET
    expected: Money | None | _Unset = UNSET
    related_id: str | None = None
    related_version: int | None = None
    canonical_ids: tuple[str, ...] = ()
    parts: tuple[SplitPart, ...] = ()
    evidence_version_ids: tuple[str, ...] = ()
    currency: str | None = None

    def __post_init__(self) -> None:
        if self.action not in _ACTIONS:
            raise ValueError("unknown decision action")
        if not self.stream_id or any(
            type(value) is not int or value < 0
            for value in (self.version, self.decision_version, self.generation)
        ):
            raise ValueError("invalid decision fence")
        if type(self.effective_date) is not date:
            raise TypeError("effective_date must be a civil date")
        if (
            self.name is not UNSET
            and self.name is not None
            and type(self.name) is not str
        ):
            raise TypeError("name must be text or null")
        if self.frequency is not UNSET and self.frequency is not None:
            Frequency(self.frequency)
        if (
            self.expected is not UNSET
            and self.expected is not None
            and not isinstance(self.expected, Money)
        ):
            raise TypeError("expected must be Money or null")


@dataclass(frozen=True, slots=True)
class ResolveMergeExclusionCommand:
    """Release exact corrected bank versions from one former duplicate choice."""

    generation: int
    decision_version: int
    survivor_id: str
    survivor_version: int
    retired_id: str
    retired_version: int
    evidence_version_ids: tuple[str, ...]
    effective_date: date
    disposition: str = "release_for_review"

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value < 0
            for value in (
                self.generation,
                self.decision_version,
                self.survivor_version,
                self.retired_version,
            )
        ):
            raise ValueError("invalid merge release fence")
        if (
            any(
                type(value) is not str or not value
                for value in (self.survivor_id, self.retired_id)
            )
            or self.survivor_id == self.retired_id
            or type(self.evidence_version_ids) is not tuple
            or not 1 <= len(self.evidence_version_ids) <= 64
            or any(
                type(value) is not str or not value
                for value in self.evidence_version_ids
            )
            or len(set(self.evidence_version_ids)) != len(self.evidence_version_ids)
            or self.disposition != "release_for_review"
        ):
            raise ValueError("invalid merge release shape")
        if type(self.effective_date) is not date:
            raise TypeError("effective_date must be a civil date")


@dataclass(frozen=True, slots=True)
class ResolveReleasedCorrectionCommand:
    """Choose exact corrected versions after a released review becomes stale."""

    generation: int
    decision_version: int
    survivor_id: str
    survivor_version: int
    review_id: str
    review_version: int
    evidence_version_ids: tuple[str, ...]
    effective_date: date
    disposition: str

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value < 0
            for value in (
                self.generation,
                self.decision_version,
                self.survivor_version,
                self.review_version,
            )
        ):
            raise ValueError("invalid released correction fence")
        if (
            any(
                type(value) is not str or not value
                for value in (self.survivor_id, self.review_id)
            )
            or self.survivor_id == self.review_id
            or type(self.evidence_version_ids) is not tuple
            or not 1 <= len(self.evidence_version_ids) <= 64
            or any(
                type(value) is not str or not value
                for value in self.evidence_version_ids
            )
            or len(set(self.evidence_version_ids)) != len(self.evidence_version_ids)
            or self.disposition not in ("rereview", "keep_duplicate")
        ):
            raise ValueError("invalid released correction shape")
        if type(self.effective_date) is not date:
            raise TypeError("effective_date must be a civil date")


@dataclass(frozen=True, slots=True)
class DecisionSettings:
    stream_id: str
    version: int = 0
    effective_date: date | None = None
    name: str | None = None
    frequency: Frequency | None = None
    expected: Money | None = None
    confirmed: bool = False
    dismissed: bool = False
    canceled_on: date | None = None
    # Keep classification confirmation for posted history while a conflicting
    # cadence edit waits for its own explicit forecast confirmation.
    cadence_confirmation_pending: bool = False
    # A bare confirmed flag recognizes posted history but cannot authorize a
    # forecast without cadence provenance. The last explicit confirm binds
    # the cadence that was projectable at that time.
    confirmed_frequency: Frequency | None = None
    confirmed_currency: str | None = None
    confirmed_anchor: date | None = None


def next_settings(
    current: DecisionSettings, command: DecisionCommand, prediction: Prediction | None
) -> DecisionSettings:
    """Return the full resulting settings to append in one immutable row."""
    if command.stream_id != current.stream_id:
        raise ValueError("decision belongs to another stream")
    # The command carries an owner-wide decision fence. This stream may not
    # have changed at every owner decision version.
    if command.decision_version < current.version:
        raise ValueError("stale decision version")
    if command.action == "confirm":
        frequency = current.frequency or (prediction.frequency if prediction else None)
        expected = current.expected or (prediction.expected if prediction else None)
        anchor = prediction.anchor if prediction else None
        if frequency is None or expected is None or anchor is None:
            raise ValueError("confirmation needs usable cadence, anchor and amount")
        if prediction is not None and prediction.expected is None:
            # A manual amount cannot prove the currency of posted evidence.
            raise ValueError("confirmation needs verified evidence currency")
        if (
            prediction is not None
            and prediction.expected is not None
            and expected.currency != prediction.expected.currency
        ):
            raise ValueError("confirmation currency conflicts with posted evidence")
        if prediction and prediction.kind.value in ("transfer", "card_payment"):
            raise ValueError("non-spend evidence cannot be confirmed as spend")
        result = replace(
            current,
            confirmed=True,
            dismissed=False,
            cadence_confirmation_pending=False,
            confirmed_frequency=frequency,
            confirmed_currency=expected.currency,
            confirmed_anchor=anchor,
        )
    elif command.action == "dismiss":
        result = replace(current, dismissed=True)
    elif command.action == "restore":
        result = replace(current, dismissed=False, canceled_on=None)
    elif command.action == "cancel":
        result = replace(current, canceled_on=command.effective_date)
    elif command.action == "edit":
        previous_frequency = current.frequency or (
            prediction.frequency if prediction else None
        )
        name = current.name
        if command.name is not UNSET:
            if command.name is not None:
                name = command.name.strip()
                if not name or len(name) > 120:
                    raise ValueError("invalid display name")
            else:
                name = None
        frequency = current.frequency
        if command.frequency is not UNSET:
            frequency = Frequency(command.frequency) if command.frequency else None
        chosen_frequency = frequency or (prediction.frequency if prediction else None)
        cadence_confirmation_pending = current.cadence_confirmation_pending or bool(
            chosen_frequency != previous_frequency
        )
        expected = current.expected
        if command.expected is not UNSET:
            expected = command.expected
            if expected is not None and expected.cents <= 0:
                raise ValueError("expected amount must be positive")
            if (
                expected is not None
                and prediction is not None
                and prediction.expected is not None
                and expected.currency != prediction.expected.currency
            ):
                raise ValueError("amount override currency mismatch")
        result = replace(
            current,
            name=name,
            frequency=frequency,
            expected=expected,
            cadence_confirmation_pending=cadence_confirmation_pending,
        )
    else:
        # Merge, split and currency review update persistence separately, but
        # still append the full settings at the same decision version.
        result = current
    return replace(
        result,
        version=command.decision_version + 1,
        effective_date=command.effective_date,
    )
