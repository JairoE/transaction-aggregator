"""subscriptions

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-27 22:09:52.359844
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import app.models

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "si_state",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("generation", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "processed_generation", sa.Integer(), server_default="0", nullable=False
        ),
        sa.Column("decision_version", sa.Integer(), server_default="0", nullable=False),
        sa.Column("processed_date", sa.Date(), nullable=True),
        sa.Column("run_token", sa.String(), nullable=True),
        sa.Column("lease_until", app.models.UtcDateTime(length=32), nullable=True),
        sa.Column("retry_at", app.models.UtcDateTime(length=32), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("algorithm_version", sa.String(), nullable=True),
        sa.Column("config_version", sa.String(), nullable=True),
        sa.CheckConstraint(
            "typeof(attempts) = 'integer' AND attempts >= 0",
            name="ck_si_state_attempts",
        ),
        sa.CheckConstraint(
            "typeof(decision_version) = 'integer' AND decision_version >= 0",
            name="ck_si_state_decision_version",
        ),
        sa.CheckConstraint(
            "typeof(generation) = 'integer' AND generation >= 0",
            name="ck_si_state_generation",
        ),
        sa.CheckConstraint(
            "typeof(processed_generation) = 'integer' AND processed_generation >= 0",
            name="ck_si_state_processed_generation",
        ),
        sa.CheckConstraint(
            "(run_token IS NULL) = (lease_until IS NULL)", name="ck_si_state_lease"
        ),
        sa.CheckConstraint(
            "processed_generation <= generation", name="ck_si_state_progress"
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint("owner_id", name="ux_si_state_owner"),
    )
    op.create_table(
        "si_streams",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("created_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("version", sa.Integer(), server_default="0", nullable=False),
        sa.Column("status", sa.String(), server_default="unsupported", nullable=False),
        sa.Column("survivor_id", sa.String(length=36), nullable=True),
        sa.Column("prediction_key", sa.String(), nullable=True),
        sa.Column("kind", sa.String(), nullable=True),
        sa.Column("confidence", sa.String(), nullable=True),
        sa.Column("frequency", sa.String(), nullable=True),
        sa.Column("anchor", sa.Date(), nullable=True),
        sa.Column("next_date", sa.Date(), nullable=True),
        sa.Column("expected_cents", sa.Integer(), nullable=True),
        sa.Column("expected_currency", sa.String(), nullable=True),
        sa.Column("reasons", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("duplicate_keys", sa.JSON(none_as_null=True), nullable=True),
        sa.CheckConstraint(
            "(expected_cents IS NULL AND expected_currency IS NULL) OR (typeof(expected_cents) = 'integer' AND expected_cents BETWEEN 1 AND 9007199254740991 AND expected_currency IS NOT NULL AND expected_currency GLOB '[A-Z][A-Z][A-Z]')",
            name="ck_si_streams_estimate",
        ),
        sa.CheckConstraint(
            "(status = 'merged') = (survivor_id IS NOT NULL) AND survivor_id IS NOT id",
            name="ck_si_streams_survivor",
        ),
        sa.CheckConstraint(
            "confidence IN ('high','probable','possible')",
            name="ck_si_streams_confidence",
        ),
        sa.CheckConstraint(
            "frequency IN ('weekly','biweekly','monthly','quarterly','semiannual','annual')",
            name="ck_si_streams_frequency",
        ),
        sa.CheckConstraint(
            "kind IN ('subscription','bill','installment','habitual','transfer','card_payment','unclassified')",
            name="ck_si_streams_kind",
        ),
        sa.CheckConstraint(
            "status IN ('active','late','possibly_canceled','canceled','unsupported','merged')",
            name="ck_si_streams_status",
        ),
        sa.CheckConstraint(
            "typeof(version) = 'integer' AND version >= 0", name="ck_si_streams_version"
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "survivor_id"],
            ["si_streams.owner_id", "si_streams.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sqlite_with_rowid=False,
    )
    op.create_index(
        "ix_si_streams_status", "si_streams", ["owner_id", "status"], unique=False
    )

    op.create_table(
        "si_decisions",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("stream_id", sa.String(length=36), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("frequency", sa.String(), nullable=True),
        sa.Column("expected_cents", sa.Integer(), nullable=True),
        sa.Column("expected_currency", sa.String(), nullable=True),
        sa.Column("confirmed", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("dismissed", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("canceled_on", sa.Date(), nullable=True),
        sa.CheckConstraint(
            "(expected_cents IS NULL AND expected_currency IS NULL) OR (typeof(expected_cents) = 'integer' AND expected_cents BETWEEN 1 AND 9007199254740991 AND expected_currency IS NOT NULL AND expected_currency GLOB '[A-Z][A-Z][A-Z]')",
            name="ck_si_decisions_estimate",
        ),
        sa.CheckConstraint(
            "action IN ('confirm','dismiss','restore','cancel','edit','merge','split','confirm_currency')",
            name="ck_si_decisions_action",
        ),
        sa.CheckConstraint(
            "frequency IN ('weekly','biweekly','monthly','quarterly','semiannual','annual')",
            name="ck_si_decisions_frequency",
        ),
        sa.CheckConstraint(
            "typeof(version) = 'integer' AND version >= 0",
            name="ck_si_decisions_version",
        ),
        sa.CheckConstraint(
            "confirmed IN (0,1) AND dismissed IN (0,1)", name="ck_si_decisions_flags"
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "stream_id"],
            ["si_streams.owner_id", "si_streams.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint("owner_id", "version", name="ux_si_decisions_version"),
        sqlite_with_rowid=False,
    )
    op.create_index(
        "ix_si_decisions_stream",
        "si_decisions",
        ["owner_id", "stream_id", "version"],
        unique=False,
    )

    op.create_table(
        "si_lineage",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("parent_id", sa.String(length=36), nullable=False),
        sa.Column("child_id", sa.String(length=36), nullable=False),
        sa.Column("decision_version", sa.Integer(), nullable=False),
        sa.CheckConstraint("parent_id != child_id", name="ck_si_lineage_distinct"),
        sa.ForeignKeyConstraint(
            ["owner_id", "child_id"],
            ["si_streams.owner_id", "si_streams.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "decision_version"],
            ["si_decisions.owner_id", "si_decisions.version"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "parent_id"],
            ["si_streams.owner_id", "si_streams.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint(
            "owner_id", "parent_id", "child_id", name="ux_si_lineage_edge"
        ),
        sqlite_with_rowid=False,
    )
    op.create_index(
        "ix_si_lineage_child", "si_lineage", ["owner_id", "child_id"], unique=False
    )

    op.create_table(
        "si_sources",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("connection_id", sa.String(length=36), nullable=False),
        sa.Column("card_id", sa.String(length=36), nullable=False),
        sa.Column("provider_id", sa.String(length=128), nullable=False),
        sa.ForeignKeyConstraint(["card_id"], ["card_accounts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["connection_id"], ["bank_connections.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint(
            "owner_id", "connection_id", "provider_id", name="ux_si_sources_provider"
        ),
        sqlite_with_rowid=False,
    )
    op.create_index(
        "ix_si_sources_card", "si_sources", ["owner_id", "card_id"], unique=False
    )

    op.create_table(
        "si_assignments",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("source_id", sa.String(length=36), nullable=False),
        sa.Column("stream_id", sa.String(length=36), nullable=False),
        sa.Column("decision_version", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.CheckConstraint(
            "action IN ('pin','exclude','release')", name="ck_si_assignments_action"
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "decision_version"],
            ["si_decisions.owner_id", "si_decisions.version"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "source_id"],
            ["si_sources.owner_id", "si_sources.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "stream_id"],
            ["si_streams.owner_id", "si_streams.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint(
            "owner_id",
            "source_id",
            "decision_version",
            name="ux_si_assignments_version",
        ),
        sqlite_with_rowid=False,
    )
    op.create_table(
        "si_evidence",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("source_id", sa.String(length=36), nullable=False),
        sa.Column("valid_from", sa.Integer(), nullable=False),
        sa.Column("valid_to", sa.Integer(), nullable=True),
        sa.Column("connection_id", sa.String(length=36), nullable=False),
        sa.Column("card_id", sa.String(length=36), nullable=False),
        sa.Column("institution_id", sa.String(), nullable=False),
        sa.Column("posted_date", sa.Date(), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(), nullable=True),
        sa.Column("currency_source", sa.String(), nullable=False),
        sa.Column("merchant_id", sa.String(), nullable=True),
        sa.Column("merchant", sa.String(), nullable=True),
        sa.Column("descriptor", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=True),
        sa.Column("predecessor_id", sa.String(length=36), nullable=True),
        sa.Column("observed_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.CheckConstraint(
            "currency_source != 'explicit' OR (currency IS NOT NULL AND currency GLOB '[A-Z][A-Z][A-Z]')",
            name="ck_si_evidence_currency",
        ),
        sa.CheckConstraint(
            "currency_source IN ('explicit','missing','legacy_unknown','unsupported')",
            name="ck_si_evidence_currency_source",
        ),
        sa.CheckConstraint(
            "typeof(amount_cents) = 'integer' AND amount_cents BETWEEN -9007199254740991 AND 9007199254740991",
            name="ck_si_evidence_amount",
        ),
        sa.CheckConstraint(
            "typeof(valid_from) = 'integer' AND valid_from >= 0",
            name="ck_si_evidence_valid_from",
        ),
        sa.CheckConstraint(
            "valid_to IS NULL OR (typeof(valid_to) = 'integer' AND valid_to > valid_from)",
            name="ck_si_evidence_bounds",
        ),
        sa.CheckConstraint(
            "predecessor_id IS NOT source_id", name="ck_si_evidence_predecessor"
        ),
        sa.ForeignKeyConstraint(["card_id"], ["card_accounts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["connection_id"], ["bank_connections.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "predecessor_id"],
            ["si_sources.owner_id", "si_sources.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "source_id"],
            ["si_sources.owner_id", "si_sources.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint(
            "owner_id", "source_id", "valid_from", name="ux_si_evidence_start"
        ),
        sqlite_with_rowid=False,
    )
    op.create_index(
        "ix_si_evidence_predecessor", "si_evidence", ["owner_id", "predecessor_id"]
    )
    op.create_index(
        "ix_si_evidence_card_date",
        "si_evidence",
        ["owner_id", "card_id", "posted_date"],
        unique=False,
    )
    op.create_index(
        "ux_si_evidence_open",
        "si_evidence",
        ["owner_id", "source_id"],
        unique=True,
        sqlite_where=sa.text("valid_to IS NULL"),
    )

    op.create_table(
        "si_memberships",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("stream_id", sa.String(length=36), nullable=False),
        sa.Column("source_id", sa.String(length=36), nullable=False),
        sa.Column("valid_from", sa.Integer(), nullable=False),
        sa.Column("valid_to", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "typeof(valid_from) = 'integer' AND valid_from >= 0",
            name="ck_si_memberships_valid_from",
        ),
        sa.CheckConstraint(
            "valid_to IS NULL OR (typeof(valid_to) = 'integer' AND valid_to > valid_from)",
            name="ck_si_memberships_bounds",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "source_id"],
            ["si_sources.owner_id", "si_sources.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "stream_id"],
            ["si_streams.owner_id", "si_streams.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint(
            "owner_id", "source_id", "valid_from", name="ux_si_memberships_start"
        ),
        sqlite_with_rowid=False,
    )
    op.create_index(
        "ix_si_memberships_stream",
        "si_memberships",
        ["owner_id", "stream_id", "valid_from"],
        unique=False,
    )
    op.create_index(
        "ux_si_memberships_open",
        "si_memberships",
        ["owner_id", "source_id"],
        unique=True,
        sqlite_where=sa.text("valid_to IS NULL"),
    )

    op.create_table(
        "si_provenance",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("merchant_entity_id", sa.String(), nullable=True),
        sa.Column("pending_transaction_id", sa.String(), nullable=True),
        sa.Column("currency_source", sa.String(), nullable=False),
        sa.CheckConstraint(
            "currency_source IN ('explicit','missing','legacy_unknown','unsupported')",
            name="ck_si_provenance_currency_source",
        ),
        sa.ForeignKeyConstraint(["id"], ["transactions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("owner_id", "id", name="ux_si_provenance_owner_id"),
    )
    op.create_table(
        "si_currency_approvals",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("evidence_id", sa.String(length=36), nullable=False),
        sa.Column("decision_version", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.CheckConstraint(
            "currency = 'USD'", name="ck_si_currency_approvals_currency"
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "decision_version"],
            ["si_decisions.owner_id", "si_decisions.version"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "evidence_id"],
            ["si_evidence.owner_id", "si_evidence.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint(
            "owner_id", "evidence_id", name="ux_si_currency_approvals_version"
        ),
        sqlite_with_rowid=False,
    )
    _cache_guards()
    _cache_parent_guards()
    _history_guards()
    _graph_guards()


def _reject(name: str, event: str, condition: str) -> None:
    op.execute(f"""
        CREATE TRIGGER si_{name} BEFORE {event}
        WHEN {condition}
        BEGIN SELECT RAISE(ABORT, 'si_{name}'); END
    """)


def _cache_guards() -> None:
    # The existing cache has global keys. Verify the entire path without
    # rebuilding any legacy table or binding durable history to cache row IDs.
    cache = """
        SELECT 1 FROM transactions t
        JOIN card_accounts c ON c.id = t.card_account_id
        JOIN bank_connections b ON b.id = c.connection_id
        WHERE b.owner_id = NEW.owner_id AND b.lifecycle_status = 'active'
    """
    for event in ("INSERT", "UPDATE"):
        _reject(
            f"provenance_{event}",
            f"{event} ON si_provenance",
            f"NOT EXISTS ({cache} AND t.id = NEW.id)",
        )
        _reject(
            f"source_{event}",
            f"{event} ON si_sources",
            f"""NOT EXISTS ({cache} AND b.id = NEW.connection_id
                AND c.id = NEW.card_id AND t.plaid_transaction_id = NEW.provider_id)""",
        )

    _reject(
        "source_identity",
        "UPDATE OF owner_id, id, connection_id, provider_id ON si_sources",
        "1",
    )
    _reject(
        "evidence_source",
        "INSERT ON si_evidence",
        f"""NOT EXISTS ({cache} AND b.id = NEW.connection_id
            AND b.institution_id = NEW.institution_id AND c.id = NEW.card_id
            AND t.pending = 0 AND t.posted_date = NEW.posted_date
            AND t.amount_cents = NEW.amount_cents
            AND (NEW.currency_source NOT IN ('legacy_unknown','explicit')
                 OR NEW.currency IS t.currency_code)
            AND t.plaid_transaction_id = (SELECT s.provider_id FROM si_sources s
                WHERE s.owner_id = NEW.owner_id AND s.id = NEW.source_id
                AND s.connection_id = NEW.connection_id AND s.card_id = NEW.card_id)
            AND (NEW.predecessor_id IS NULL OR EXISTS (SELECT 1 FROM si_sources p
                WHERE p.owner_id = NEW.owner_id AND p.id = NEW.predecessor_id
                AND p.connection_id = b.id)))""",
    )
    _reject(
        "currency_review",
        "INSERT ON si_currency_approvals",
        """NOT EXISTS (SELECT 1 FROM si_evidence e
            JOIN si_memberships m ON m.owner_id = e.owner_id AND m.source_id = e.source_id
            JOIN si_decisions d ON d.owner_id = m.owner_id AND d.stream_id = m.stream_id
            WHERE e.owner_id = NEW.owner_id AND e.id = NEW.evidence_id
            AND e.currency_source = 'legacy_unknown' AND e.currency = NEW.currency
            AND e.valid_to IS NULL AND m.valid_to IS NULL
            AND d.version = NEW.decision_version AND d.action = 'confirm_currency')""",
    )

    # A legacy parent cannot silently transfer an existing sidecar to another owner.
    _reject(
        "transaction_move",
        "UPDATE OF card_account_id ON transactions",
        """NEW.card_account_id != OLD.card_account_id AND EXISTS (
            SELECT 1 FROM card_accounts c JOIN bank_connections b ON b.id = c.connection_id
            WHERE c.id = OLD.card_account_id
            AND c.connection_id != (SELECT connection_id FROM card_accounts
                                    WHERE id = NEW.card_account_id)
            AND (EXISTS (SELECT 1 FROM si_provenance p WHERE p.id = OLD.id)
                OR EXISTS (SELECT 1 FROM si_sources s WHERE s.owner_id = b.owner_id
                    AND s.connection_id = b.id AND s.provider_id = OLD.plaid_transaction_id)))""",
    )
    _reject(
        "card_move",
        "UPDATE OF connection_id ON card_accounts",
        """NEW.connection_id != OLD.connection_id AND (
            EXISTS (SELECT 1 FROM si_sources WHERE card_id = OLD.id)
            OR EXISTS (SELECT 1 FROM si_evidence WHERE card_id = OLD.id)
            OR EXISTS (SELECT 1 FROM transactions t JOIN si_provenance p ON p.id = t.id
                       WHERE t.card_account_id = OLD.id))""",
    )
    _reject(
        "connection_move",
        "UPDATE OF owner_id ON bank_connections",
        """NEW.owner_id != OLD.owner_id AND (
            EXISTS (SELECT 1 FROM si_sources WHERE connection_id = OLD.id)
            OR EXISTS (SELECT 1 FROM card_accounts c
                JOIN transactions t ON c.id = t.card_account_id
                JOIN si_provenance p ON p.id = t.id WHERE c.connection_id = OLD.id))""",
    )


# The legacy parents still have rowids. Protect their unique keys only where
# replacement would cascade into subscription history. Ordinary deletes purge.
_CACHE_PARENTS = {
    "owners": (
        "p.email = NEW.email",
        """EXISTS (SELECT 1 FROM si_streams WHERE owner_id = p.id)
        OR EXISTS (SELECT 1 FROM si_sources WHERE owner_id = p.id)""",
    ),
    "bank_connections": (
        """p.plaid_item_id = NEW.plaid_item_id
        OR (p.owner_id = NEW.owner_id AND p.institution_id = NEW.institution_id
            AND p.lifecycle_status = 'active' AND NEW.lifecycle_status = 'active')""",
        "EXISTS (SELECT 1 FROM si_sources WHERE connection_id = p.id)",
    ),
    "card_accounts": (
        "p.plaid_account_id = NEW.plaid_account_id",
        """EXISTS (SELECT 1 FROM si_sources WHERE card_id = p.id)
        OR EXISTS (SELECT 1 FROM si_evidence WHERE card_id = p.id)""",
    ),
}


def _cache_parent_guards() -> None:
    for table, (alternate, history) in _CACHE_PARENTS.items():
        for event in ("INSERT", "UPDATE"):
            skip = "AND p.rowid != OLD.rowid" if event == "UPDATE" else ""
            _reject(
                f"{table}_protect_{event}",
                f"{event} ON {table}",
                f"""EXISTS (SELECT 1 FROM {table} p
                    WHERE (p.rowid = NEW.rowid OR p.id = NEW.id OR {alternate})
                    {skip} AND ({history}))""",
            )


def _history_guards() -> None:
    for table in ("provenance", "streams", "state", "memberships"):
        _reject(f"{table}_identity", f"UPDATE OF owner_id, id ON si_{table}", "1")
    for table in ("decisions", "assignments", "currency_approvals", "lineage"):
        _reject(f"{table}_immutable", f"UPDATE ON si_{table}", "1")
    # REPLACE can skip DELETE triggers. These tables have no implicit rowid,
    # so guard each primary and alternate key before SQLite removes any row.
    # The interval overlap checks also cover duplicate starts and open versions.
    for table, alternate in (
        ("decisions", ("version",)),
        ("lineage", ("parent_id", "child_id")),
        ("assignments", ("source_id", "decision_version")),
        ("currency_approvals", ("evidence_id",)),
        ("sources", ("connection_id", "provider_id")),
        ("streams", ()),
        ("evidence", ()),
        ("memberships", ()),
    ):
        lookup = f"SELECT 1 FROM si_{table} WHERE owner_id = NEW.owner_id AND "
        conflict = f"EXISTS ({lookup}id = NEW.id)"
        if alternate:
            match = " AND ".join(f"{key} = NEW.{key}" for key in alternate)
            conflict += f" OR EXISTS ({lookup}{match})"
        _reject(f"{table}_append_only", f"INSERT ON si_{table}", conflict)

    for table in ("decisions", "lineage"):
        _reject(
            f"{table}_retain",
            f"DELETE ON si_{table}",
            "EXISTS (SELECT 1 FROM owners WHERE id = OLD.owner_id)",
        )

    _reject(
        "evidence_immutable",
        """UPDATE OF owner_id, id, source_id, valid_from, connection_id, card_id,
            institution_id, posted_date, amount_cents, currency, currency_source,
            merchant_id, merchant, descriptor, category, predecessor_id, observed_at
            ON si_evidence""",
        "1",
    )
    _reject(
        "memberships_version",
        "UPDATE OF source_id, valid_from ON si_memberships",
        "1",
    )
    # The open-version indexes alone cannot detect two overlapping closed intervals.
    for table in ("evidence", "memberships"):
        _reject(
            f"{table}_closed",
            f"UPDATE ON si_{table}",
            "OLD.valid_to IS NOT NULL",
        )
        for event in ("INSERT", "UPDATE"):
            skip = "AND v.id != OLD.id" if event == "UPDATE" else ""
            _reject(
                f"{table}_overlap_{event}",
                f"{event} ON si_{table}",
                f"""EXISTS (SELECT 1 FROM si_{table} v
                    WHERE v.owner_id = NEW.owner_id AND v.source_id = NEW.source_id
                    AND (v.valid_to IS NULL OR NEW.valid_from < v.valid_to)
                    AND (NEW.valid_to IS NULL OR v.valid_from < NEW.valid_to) {skip})""",
            )


def _graph_guards() -> None:
    _reject(
        "lineage_action",
        "INSERT ON si_lineage",
        """NOT EXISTS (SELECT 1 FROM si_decisions d WHERE d.owner_id = NEW.owner_id
            AND d.version = NEW.decision_version AND (
                (d.action = 'merge' AND d.stream_id = NEW.child_id)
                OR (d.action = 'split' AND d.stream_id = NEW.parent_id)))""",
    )
    # Walk both kinds of edge in the same write transaction. UNION deduplicates
    # a merge recorded both as lineage and as a current survivor pointer.
    for event, parent, child in (
        ("INSERT ON si_lineage", "parent_id", "child_id"),
        ("INSERT ON si_streams", "id", "survivor_id"),
        ("UPDATE OF survivor_id ON si_streams", "id", "survivor_id"),
    ):
        _reject(
            f"cycle_{child}_{event.split()[0]}",
            event,
            f"""NEW.{child} IS NOT NULL AND EXISTS (
                WITH RECURSIVE descendants(id) AS (
                    SELECT NEW.{child}
                    UNION SELECT l.child_id FROM si_lineage l JOIN descendants d
                        ON l.parent_id = d.id WHERE l.owner_id = NEW.owner_id
                    UNION SELECT s.survivor_id FROM si_streams s JOIN descendants d
                        ON s.id = d.id WHERE s.owner_id = NEW.owner_id
                        AND s.survivor_id IS NOT NULL
                ) SELECT 1 FROM descendants WHERE id = NEW.{parent})""",
        )


def downgrade() -> None:
    # SQLite drops indexes and triggers owned by dropped tables automatically.
    for parent in _CACHE_PARENTS:
        for event in ("INSERT", "UPDATE"):
            op.execute(f"DROP TRIGGER si_{parent}_protect_{event}")
    for trigger in ("transaction_move", "card_move", "connection_move"):
        op.execute(f"DROP TRIGGER si_{trigger}")
    for table in (
        "currency_approvals",
        "provenance",
        "memberships",
        "evidence",
        "assignments",
        "sources",
        "lineage",
        "decisions",
        "streams",
        "state",
    ):
        op.drop_table(f"si_{table}")
