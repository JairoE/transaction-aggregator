"""Persistence records. SQLite guards for the legacy cache live in revision 0011."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, UtcDateTime, new_id, utcnow


class _Owned:
    # A composite PK makes even session.get require the owner.
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("owners.id", ondelete="CASCADE"), primary_key=True, sort_order=-2
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, sort_order=-1
    )


def _parent(column: str, table: str, key: str = "id") -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["owner_id", column],
        [f"{table}.owner_id", f"{table}.{key}"],
        ondelete="CASCADE",
    )


def _count(column: str, name: str) -> CheckConstraint:
    return CheckConstraint(
        f"typeof({column}) = 'integer' AND {column} >= 0", name=f"ck_si_{name}_{column}"
    )


def _currency_source(name: str) -> CheckConstraint:
    # owner_confirmed is an overlay. Never store it on the bank observation.
    return CheckConstraint(
        "currency_source IN ('explicit','missing','legacy_unknown','unsupported')",
        name=f"ck_si_{name}_currency_source",
    )


def _interval(table: str) -> tuple:
    return (
        _count("valid_from", table),
        CheckConstraint(
            "valid_to IS NULL OR (typeof(valid_to) = 'integer' AND valid_to > valid_from)",
            name=f"ck_si_{table}_bounds",
        ),
        UniqueConstraint(
            "owner_id", "source_id", "valid_from", name=f"ux_si_{table}_start"
        ),
        Index(
            f"ux_si_{table}_open",
            "owner_id",
            "source_id",
            unique=True,
            sqlite_where=text("valid_to IS NULL"),
        ),
        _parent("source_id", "si_sources"),
    )


def _estimate(table: str) -> tuple:
    return (
        CheckConstraint(
            "frequency IN ('weekly','biweekly','monthly','quarterly','semiannual','annual')",
            name=f"ck_si_{table}_frequency",
        ),
        CheckConstraint(
            "(expected_cents IS NULL AND expected_currency IS NULL) OR "
            "(typeof(expected_cents) = 'integer' AND expected_cents BETWEEN 1 AND "
            "9007199254740991 AND expected_currency IS NOT NULL "
            "AND expected_currency GLOB '[A-Z][A-Z][A-Z]')",
            name=f"ck_si_{table}_estimate",
        ),
    )


class State(_Owned, Base):
    __tablename__ = "si_state"
    __table_args__ = (
        UniqueConstraint("owner_id", name="ux_si_state_owner"),
        *(
            _count(field, "state")
            for field in (
                "generation",
                "processed_generation",
                "decision_version",
                "attempts",
            )
        ),
        CheckConstraint(
            "processed_generation <= generation", name="ck_si_state_progress"
        ),
        CheckConstraint(
            "(run_token IS NULL) = (lease_until IS NULL)", name="ck_si_state_lease"
        ),
    )

    generation: Mapped[int] = mapped_column(server_default="0")
    processed_generation: Mapped[int] = mapped_column(server_default="0")
    decision_version: Mapped[int] = mapped_column(server_default="0")
    processed_date: Mapped[date | None]
    run_token: Mapped[str | None]
    lease_until: Mapped[datetime | None] = mapped_column(UtcDateTime)
    retry_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    attempts: Mapped[int] = mapped_column(server_default="0")
    algorithm_version: Mapped[str | None]
    config_version: Mapped[str | None]


class Provenance(Base):
    """One ephemeral sidecar per cache row, including pending transactions."""

    __tablename__ = "si_provenance"
    __table_args__ = (
        UniqueConstraint("owner_id", "id", name="ux_si_provenance_owner_id"),
        _currency_source("provenance"),
    )

    owner_id: Mapped[str] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"))
    # The primary key is also the legacy transaction FK.
    transaction_id: Mapped[str] = mapped_column(
        "id", ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    merchant_entity_id: Mapped[str | None]
    pending_transaction_id: Mapped[str | None]
    currency_source: Mapped[str]


class Source(_Owned, Base):
    """Provider identity survives cache removal until the card is purged."""

    __tablename__ = "si_sources"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "connection_id", "provider_id", name="ux_si_sources_provider"
        ),
        Index("ix_si_sources_card", "owner_id", "card_id"),
        {"sqlite_with_rowid": False},
    )

    connection_id: Mapped[str] = mapped_column(
        ForeignKey("bank_connections.id", ondelete="CASCADE")
    )
    card_id: Mapped[str] = mapped_column(
        ForeignKey("card_accounts.id", ondelete="CASCADE")
    )
    provider_id: Mapped[str] = mapped_column(String(128))


class EvidenceVersion(_Owned, Base):
    """Bank facts are immutable. Only an open interval can be closed."""

    __tablename__ = "si_evidence"
    __table_args__ = (
        *_interval("evidence"),
        _parent("predecessor_id", "si_sources"),
        CheckConstraint(
            "predecessor_id IS NOT source_id", name="ck_si_evidence_predecessor"
        ),
        _currency_source("evidence"),
        CheckConstraint(
            "typeof(amount_cents) = 'integer' AND amount_cents BETWEEN "
            "-9007199254740991 AND 9007199254740991",
            name="ck_si_evidence_amount",
        ),
        CheckConstraint(
            "currency_source != 'explicit' OR "
            "(currency IS NOT NULL AND currency GLOB '[A-Z][A-Z][A-Z]')",
            name="ck_si_evidence_currency",
        ),
        Index("ix_si_evidence_predecessor", "owner_id", "predecessor_id"),
        Index("ix_si_evidence_card_date", "owner_id", "card_id", "posted_date"),
        {"sqlite_with_rowid": False},
    )

    source_id: Mapped[str] = mapped_column(String(36))
    valid_from: Mapped[int]
    valid_to: Mapped[int | None]
    connection_id: Mapped[str] = mapped_column(
        ForeignKey("bank_connections.id", ondelete="CASCADE")
    )
    card_id: Mapped[str] = mapped_column(
        ForeignKey("card_accounts.id", ondelete="CASCADE")
    )
    institution_id: Mapped[str]
    posted_date: Mapped[date]
    amount_cents: Mapped[int]
    currency: Mapped[str | None]
    currency_source: Mapped[str]
    merchant_id: Mapped[str | None]
    merchant: Mapped[str | None]
    descriptor: Mapped[str]
    category: Mapped[str | None]
    predecessor_id: Mapped[str | None] = mapped_column(String(36))
    observed_at: Mapped[datetime] = mapped_column(UtcDateTime)


class Stream(_Owned, Base):
    """Mutable projection. Predictions may be cleared on an unsupported tombstone."""

    __tablename__ = "si_streams"
    __table_args__ = (
        _count("version", "streams"),
        *_estimate("streams"),
        CheckConstraint(
            "kind IN ('subscription','bill','installment','habitual','transfer',"
            "'card_payment','unclassified')",
            name="ck_si_streams_kind",
        ),
        CheckConstraint(
            "confidence IN ('high','probable','possible')",
            name="ck_si_streams_confidence",
        ),
        CheckConstraint(
            "status IN ('active','late','possibly_canceled','canceled','unsupported','merged')",
            name="ck_si_streams_status",
        ),
        CheckConstraint(
            "(status = 'merged') = (survivor_id IS NOT NULL) AND survivor_id IS NOT id",
            name="ck_si_streams_survivor",
        ),
        _parent("survivor_id", "si_streams"),
        Index("ix_si_streams_status", "owner_id", "status"),
        {"sqlite_with_rowid": False},
    )

    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    version: Mapped[int] = mapped_column(server_default="0")
    status: Mapped[str] = mapped_column(server_default="unsupported")
    survivor_id: Mapped[str | None] = mapped_column(String(36))
    prediction_key: Mapped[str | None]
    kind: Mapped[str | None]
    confidence: Mapped[str | None]
    frequency: Mapped[str | None]
    anchor: Mapped[date | None]
    next_date: Mapped[date | None]
    expected_cents: Mapped[int | None]
    expected_currency: Mapped[str | None]
    reasons: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    duplicate_keys: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))


class Membership(_Owned, Base):
    __tablename__ = "si_memberships"
    __table_args__ = (
        *_interval("memberships"),
        _parent("stream_id", "si_streams"),
        Index("ix_si_memberships_stream", "owner_id", "stream_id", "valid_from"),
        {"sqlite_with_rowid": False},
    )

    stream_id: Mapped[str] = mapped_column(String(36))
    source_id: Mapped[str] = mapped_column(String(36))
    valid_from: Mapped[int]
    valid_to: Mapped[int | None]


class Decision(_Owned, Base):
    """Append the full resulting manual settings so null clears an override."""

    __tablename__ = "si_decisions"
    __table_args__ = (
        _parent("stream_id", "si_streams"),
        _count("version", "decisions"),
        CheckConstraint(
            "confirmed IN (0,1) AND dismissed IN (0,1)", name="ck_si_decisions_flags"
        ),
        UniqueConstraint("owner_id", "version", name="ux_si_decisions_version"),
        Index("ix_si_decisions_stream", "owner_id", "stream_id", "version"),
        *_estimate("decisions"),
        CheckConstraint(
            "action IN ('confirm','dismiss','restore','cancel','edit','merge','split',"
            "'confirm_currency')",
            name="ck_si_decisions_action",
        ),
        {"sqlite_with_rowid": False},
    )

    version: Mapped[int]
    stream_id: Mapped[str] = mapped_column(String(36))
    action: Mapped[str]
    effective_date: Mapped[date]
    name: Mapped[str | None]
    frequency: Mapped[str | None]
    expected_cents: Mapped[int | None]
    expected_currency: Mapped[str | None]
    confirmed: Mapped[bool] = mapped_column(server_default="0")
    dismissed: Mapped[bool] = mapped_column(server_default="0")
    canceled_on: Mapped[date | None]
    # Confirmation is an evidence-bound choice. A legacy bare confirmed flag
    # still recognizes posted history, but its null provenance proves no
    # forward cadence, currency or phase.
    cadence_confirmation_pending: Mapped[bool] = mapped_column(server_default="0")
    confirmed_frequency: Mapped[str | None]
    confirmed_currency: Mapped[str | None]
    confirmed_anchor: Mapped[date | None]


class Lineage(_Owned, Base):
    __tablename__ = "si_lineage"
    __table_args__ = (
        _parent("parent_id", "si_streams"),
        _parent("child_id", "si_streams"),
        _parent("decision_version", "si_decisions", "version"),
        CheckConstraint("parent_id != child_id", name="ck_si_lineage_distinct"),
        UniqueConstraint(
            "owner_id", "parent_id", "child_id", name="ux_si_lineage_edge"
        ),
        Index("ix_si_lineage_child", "owner_id", "child_id"),
        {"sqlite_with_rowid": False},
    )

    parent_id: Mapped[str] = mapped_column(String(36))
    child_id: Mapped[str] = mapped_column(String(36))
    decision_version: Mapped[int]


class Assignment(_Owned, Base):
    """Use the latest owner version per source. Release supersedes pin or exclude."""

    __tablename__ = "si_assignments"
    __table_args__ = (
        _parent("source_id", "si_sources"),
        _parent("stream_id", "si_streams"),
        _parent("decision_version", "si_decisions", "version"),
        CheckConstraint(
            "action IN ('pin','exclude','release')", name="ck_si_assignments_action"
        ),
        UniqueConstraint(
            "owner_id",
            "source_id",
            "decision_version",
            name="ux_si_assignments_version",
        ),
        {"sqlite_with_rowid": False},
    )

    source_id: Mapped[str] = mapped_column(String(36))
    stream_id: Mapped[str] = mapped_column(String(36))
    decision_version: Mapped[int]
    action: Mapped[str]


class CurrencyApproval(_Owned, Base):
    __tablename__ = "si_currency_approvals"
    __table_args__ = (
        _parent("evidence_id", "si_evidence"),
        _parent("decision_version", "si_decisions", "version"),
        UniqueConstraint(
            "owner_id", "evidence_id", name="ux_si_currency_approvals_version"
        ),
        CheckConstraint("currency = 'USD'", name="ck_si_currency_approvals_currency"),
        {"sqlite_with_rowid": False},
    )

    evidence_id: Mapped[str] = mapped_column(String(36))
    decision_version: Mapped[int]
    currency: Mapped[str]
