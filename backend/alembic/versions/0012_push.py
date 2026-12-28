"""push

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-27 22:50:44.439102
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import app.models

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "si_devices",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("registration_version", sa.Integer(), nullable=False),
        sa.Column("vapid_version", sa.Integer(), nullable=False),
        sa.Column("ciphertext", sa.String(), nullable=True),
        sa.Column("nonce", sa.String(), nullable=True),
        sa.Column("key_version", sa.Integer(), nullable=True),
        sa.Column("key_id", sa.LargeBinary(), nullable=True),
        sa.Column("fingerprint", sa.LargeBinary(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("registered_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("consent_since", app.models.UtcDateTime(length=32), nullable=True),
        sa.Column("last_accepted_at", app.models.UtcDateTime(length=32), nullable=True),
        sa.Column("last_failed_at", app.models.UtcDateTime(length=32), nullable=True),
        sa.CheckConstraint(
            "(status = 'revoked' AND ciphertext IS NULL AND nonce IS NULL AND fingerprint IS NULL AND key_version IS NULL AND key_id IS NULL) OR (status != 'revoked' AND ciphertext IS NOT NULL AND nonce IS NOT NULL AND typeof(fingerprint) = 'blob' AND length(fingerprint) = 32 AND typeof(key_id) = 'blob' AND length(key_id) = 32 AND typeof(key_version) = 'integer' AND key_version > 0)",
            name="ck_si_devices_credentials",
        ),
        sa.CheckConstraint(
            "enabled IN (0,1) AND enabled = (status = 'active') AND enabled = (consent_since IS NOT NULL) AND (consent_since IS NULL OR consent_since >= registered_at)",
            name="ck_si_devices_consent",
        ),
        sa.CheckConstraint(
            "status IN ('active','disabled','revoked','expired','reregister')",
            name="ck_si_devices_status",
        ),
        sa.CheckConstraint(
            "typeof(registration_version) = 'integer' AND registration_version > 0",
            name="ck_si_devices_registration_version",
        ),
        sa.CheckConstraint(
            "typeof(vapid_version) = 'integer' AND vapid_version > 0",
            name="ck_si_devices_vapid_version",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint("fingerprint", name="ux_si_devices_endpoint"),
        sqlite_with_rowid=False,
    )
    op.create_table(
        "si_outbox",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("device_id", sa.String(length=36), nullable=False),
        sa.Column("device_version", sa.Integer(), nullable=False),
        sa.Column("test_fingerprint", sa.LargeBinary(), nullable=True),
        sa.Column("test_key_id", sa.LargeBinary(), nullable=True),
        sa.Column("due_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("expires_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("state", sa.String(), server_default="queued", nullable=False),
        sa.Column("next_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claim_token", sa.String(), nullable=True),
        sa.Column("lease_until", app.models.UtcDateTime(length=32), nullable=True),
        sa.Column("sending_at", app.models.UtcDateTime(length=32), nullable=True),
        sa.CheckConstraint(
            "(event_id GLOB 'report/*' AND test_fingerprint IS NULL AND test_key_id IS NULL) OR (event_id GLOB 'test/*' AND test_fingerprint IS NOT NULL AND test_key_id IS NOT NULL)",
            name="ck_si_outbox_event",
        ),
        sa.CheckConstraint(
            "(state = 'running') = (claim_token IS NOT NULL) AND (state = 'running') = (lease_until IS NOT NULL) AND (sending_at IS NULL OR state = 'running')",
            name="ck_si_outbox_lease",
        ),
        sa.CheckConstraint(
            "state IN ('queued','running','retry','accepted','failed','expired','suppressed','unknown')",
            name="ck_si_outbox_state",
        ),
        sa.CheckConstraint(
            "typeof(attempts) = 'integer' AND attempts BETWEEN 0 AND 5",
            name="ck_si_outbox_attempts",
        ),
        sa.CheckConstraint(
            "typeof(device_version) = 'integer' AND device_version > 0",
            name="ck_si_outbox_device_version",
        ),
        sa.CheckConstraint("expires_at > due_at", name="ck_si_outbox_interval"),
        sa.ForeignKeyConstraint(
            ["owner_id", "device_id"],
            ["si_devices.owner_id", "si_devices.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint(
            "owner_id", "event_id", "device_id", name="ux_si_outbox_event"
        ),
        sqlite_with_rowid=False,
    )
    with op.batch_alter_table("si_outbox", schema=None) as batch_op:
        batch_op.create_index(
            "ix_si_outbox_ready", ["owner_id", "state", "next_at"], unique=False
        )
        batch_op.create_index(
            "ix_si_outbox_tests",
            ["owner_id", "due_at", "device_id"],
            unique=False,
            sqlite_where=sa.text("event_id GLOB 'test/*'"),
        )
        batch_op.create_index(
            "ux_si_outbox_test_request",
            ["owner_id", "event_id"],
            unique=True,
            sqlite_where=sa.text("event_id GLOB 'test/*'"),
        )

    op.create_table(
        "si_attempts",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("outbox_id", sa.String(length=36), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("claim_token", sa.String(), nullable=False),
        sa.Column("started_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("ended_at", app.models.UtcDateTime(length=32), nullable=True),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("status", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "outcome IN ('accepted','expired','transient','permanent','unknown','suppressed','abandoned','configuration')",
            name="ck_si_attempt_outcome",
        ),
        sa.CheckConstraint(
            "status IS NULL OR (ended_at IS NOT NULL AND typeof(status) = 'integer' AND status BETWEEN 100 AND 599)",
            name="ck_si_attempt_status",
        ),
        sa.CheckConstraint(
            "typeof(number) = 'integer' AND number BETWEEN 1 AND 5",
            name="ck_si_attempt_number",
        ),
        sa.CheckConstraint(
            "(ended_at IS NULL) = (outcome IS NULL) AND (ended_at IS NULL OR ended_at >= started_at)",
            name="ck_si_attempt_interval",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "outbox_id"],
            ["si_outbox.owner_id", "si_outbox.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint("owner_id", "claim_token", name="ux_si_attempt_claim"),
        sa.UniqueConstraint(
            "owner_id", "outbox_id", "number", name="ux_si_attempt_number"
        ),
        sqlite_with_rowid=False,
    )
    _protect_history()


def _reject(name: str, event: str, condition: str) -> None:
    op.execute(f"""
        CREATE TRIGGER si_{name} BEFORE {event}
        WHEN {condition}
        BEGIN SELECT RAISE(ABORT, 'si_{name}'); END
    """)


def _protect_history() -> None:
    # SQLite REPLACE can bypass DELETE triggers. Cover every alternate key
    # and the legacy owner rowid. All three new tables are WITHOUT ROWID.
    for event in ("INSERT", "UPDATE"):
        skip = "AND p.rowid != OLD.rowid" if event == "UPDATE" else ""
        _reject(
            f"push_owner_{event}",
            f"{event} ON owners",
            f"""EXISTS (SELECT 1 FROM owners p WHERE
                (p.rowid = NEW.rowid OR p.id = NEW.id OR p.email = NEW.email)
                {skip} AND EXISTS (SELECT 1 FROM si_devices WHERE owner_id = p.id))""",
        )
    for table, alternate in (
        ("devices", "fingerprint = NEW.fingerprint"),
        (
            "outbox",
            """owner_id = NEW.owner_id AND event_id = NEW.event_id AND
                     (device_id = NEW.device_id OR event_id GLOB 'test/*')""",
        ),
        (
            "attempts",
            """owner_id = NEW.owner_id AND (claim_token = NEW.claim_token OR
                       (outbox_id = NEW.outbox_id AND number = NEW.number))""",
        ),
    ):
        _reject(
            f"{table}_insert",
            f"INSERT ON si_{table}",
            f"""EXISTS (SELECT 1 FROM si_{table} WHERE
                (owner_id = NEW.owner_id AND id = NEW.id) OR ({alternate}))""",
        )
        _reject(
            f"{table}_retain",
            f"DELETE ON si_{table}",
            "EXISTS (SELECT 1 FROM owners WHERE id = OLD.owner_id)",
        )
    _reject("devices_identity", "UPDATE OF owner_id,id ON si_devices", "1")
    _reject(
        "devices_fingerprint",
        "UPDATE OF fingerprint ON si_devices",
        """EXISTS (SELECT 1 FROM si_devices WHERE fingerprint = NEW.fingerprint
            AND (owner_id != OLD.owner_id OR id != OLD.id))""",
    )
    _reject(
        "devices_revoked",
        "UPDATE ON si_devices",
        "OLD.status = 'revoked'",
    )
    _reject(
        "outbox_consent",
        "INSERT ON si_outbox",
        """NOT EXISTS (SELECT 1 FROM si_devices WHERE owner_id = NEW.owner_id
            AND id = NEW.device_id AND registration_version = NEW.device_version
            AND enabled = 1 AND consent_since <= NEW.due_at)""",
    )
    _reject(
        "outbox_identity",
        """UPDATE OF owner_id,id,event_id,device_id,device_version,due_at,expires_at,
           test_fingerprint,test_key_id ON si_outbox""",
        "1",
    )
    _reject(
        "attempts_identity",
        """UPDATE OF owner_id,id,outbox_id,number,claim_token,started_at ON si_attempts""",
        "1",
    )
    _reject(
        "attempts_close",
        "UPDATE ON si_attempts",
        "OLD.ended_at IS NOT NULL OR NEW.ended_at IS NULL",
    )


def downgrade() -> None:
    # SQLite drops triggers and indexes on their own tables automatically.
    op.execute("DROP TRIGGER si_push_owner_UPDATE")
    op.execute("DROP TRIGGER si_push_owner_INSERT")
    op.drop_table("si_attempts")
    op.drop_table("si_outbox")
    op.drop_table("si_devices")
