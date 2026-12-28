"""Push records. SQLite guards for immutable delivery history live in 0012."""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, UtcDateTime, new_id


class _Owned:
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("owners.id", ondelete="CASCADE"), primary_key=True, sort_order=-2
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, sort_order=-1
    )


def _positive(table: str, column: str) -> CheckConstraint:
    return CheckConstraint(
        f"typeof({column}) = 'integer' AND {column} > 0",
        name=f"ck_si_{table}_{column}",
    )


class Device(_Owned, Base):
    __tablename__ = "si_devices"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="ux_si_devices_endpoint"),
        _positive("devices", "registration_version"),
        _positive("devices", "vapid_version"),
        CheckConstraint(
            "status IN ('active','disabled','revoked','expired','reregister')",
            name="ck_si_devices_status",
        ),
        CheckConstraint(
            "enabled IN (0,1) AND enabled = (status = 'active') "
            "AND enabled = (consent_since IS NOT NULL) AND "
            "(consent_since IS NULL OR consent_since >= registered_at)",
            name="ck_si_devices_consent",
        ),
        CheckConstraint(
            "(status = 'revoked' AND ciphertext IS NULL AND nonce IS NULL "
            "AND fingerprint IS NULL AND key_version IS NULL AND key_id IS NULL) OR "
            "(status != 'revoked' AND ciphertext IS NOT NULL AND nonce IS NOT NULL "
            "AND typeof(fingerprint) = 'blob' AND length(fingerprint) = 32 "
            "AND typeof(key_id) = 'blob' AND length(key_id) = 32 "
            "AND typeof(key_version) = 'integer' AND key_version > 0)",
            name="ck_si_devices_credentials",
        ),
        {"sqlite_with_rowid": False},
    )

    label: Mapped[str]
    enabled: Mapped[bool]
    registration_version: Mapped[int]
    vapid_version: Mapped[int]
    ciphertext: Mapped[str | None]
    nonce: Mapped[str | None]
    key_version: Mapped[int | None]
    key_id: Mapped[bytes | None]
    fingerprint: Mapped[bytes | None]
    status: Mapped[str]
    registered_at: Mapped[datetime] = mapped_column(UtcDateTime)
    consent_since: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_accepted_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_failed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class Outbox(_Owned, Base):
    __tablename__ = "si_outbox"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_id", "device_id"],
            ["si_devices.owner_id", "si_devices.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "owner_id", "event_id", "device_id", name="ux_si_outbox_event"
        ),
        Index("ix_si_outbox_ready", "owner_id", "state", "next_at"),
        # Retained test rows double as the rate ledger, even after a failed send.
        Index(
            "ix_si_outbox_tests",
            "owner_id",
            "due_at",
            "device_id",
            sqlite_where=text("event_id GLOB 'test/*'"),
        ),
        Index(
            "ux_si_outbox_test_request",
            "owner_id",
            "event_id",
            unique=True,
            sqlite_where=text("event_id GLOB 'test/*'"),
        ),
        _positive("outbox", "device_version"),
        CheckConstraint(
            "(event_id GLOB 'report/*' AND test_fingerprint IS NULL AND test_key_id IS NULL) OR "
            "(event_id GLOB 'test/*' AND test_fingerprint IS NOT NULL AND test_key_id IS NOT NULL)",
            name="ck_si_outbox_event",
        ),
        CheckConstraint("expires_at > due_at", name="ck_si_outbox_interval"),
        CheckConstraint(
            "state IN ('queued','running','retry','accepted','failed','expired',"
            "'suppressed','unknown')",
            name="ck_si_outbox_state",
        ),
        CheckConstraint(
            "typeof(attempts) = 'integer' AND attempts BETWEEN 0 AND 5",
            name="ck_si_outbox_attempts",
        ),
        CheckConstraint(
            "(state = 'running') = (claim_token IS NOT NULL) AND "
            "(state = 'running') = (lease_until IS NOT NULL) AND "
            "(sending_at IS NULL OR state = 'running')",
            name="ck_si_outbox_lease",
        ),
        {"sqlite_with_rowid": False},
    )

    event_id: Mapped[str]
    device_id: Mapped[str] = mapped_column(String(36))
    device_version: Mapped[int]
    test_fingerprint: Mapped[bytes | None]
    test_key_id: Mapped[bytes | None]
    due_at: Mapped[datetime] = mapped_column(UtcDateTime)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)
    state: Mapped[str] = mapped_column(server_default="queued")
    next_at: Mapped[datetime] = mapped_column(UtcDateTime)
    attempts: Mapped[int] = mapped_column(server_default="0")
    claim_token: Mapped[str | None]
    lease_until: Mapped[datetime | None] = mapped_column(UtcDateTime)
    sending_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class Attempt(_Owned, Base):
    __tablename__ = "si_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_id", "outbox_id"],
            ["si_outbox.owner_id", "si_outbox.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "owner_id", "outbox_id", "number", name="ux_si_attempt_number"
        ),
        UniqueConstraint("owner_id", "claim_token", name="ux_si_attempt_claim"),
        CheckConstraint(
            "typeof(number) = 'integer' AND number BETWEEN 1 AND 5",
            name="ck_si_attempt_number",
        ),
        CheckConstraint(
            "outcome IN ('accepted','expired','transient','permanent','unknown',"
            "'suppressed','abandoned','configuration')",
            name="ck_si_attempt_outcome",
        ),
        CheckConstraint(
            "(ended_at IS NULL) = (outcome IS NULL) AND "
            "(ended_at IS NULL OR ended_at >= started_at)",
            name="ck_si_attempt_interval",
        ),
        CheckConstraint(
            "status IS NULL OR (ended_at IS NOT NULL AND typeof(status) = 'integer' "
            "AND status BETWEEN 100 AND 599)",
            name="ck_si_attempt_status",
        ),
        {"sqlite_with_rowid": False},
    )

    outbox_id: Mapped[str] = mapped_column(String(36))
    number: Mapped[int]
    claim_token: Mapped[str]
    started_at: Mapped[datetime] = mapped_column(UtcDateTime)
    ended_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    outcome: Mapped[str | None]
    status: Mapped[int | None]
