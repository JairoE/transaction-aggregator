"""Permit exact owner review of unknown legacy USD evidence versions.

Revision ID: 0015
Revises: 0014
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_CACHE = """
    SELECT 1 FROM transactions t
    JOIN card_accounts c ON c.id = t.card_account_id
    JOIN bank_connections b ON b.id = c.connection_id
    WHERE b.owner_id = NEW.owner_id AND b.lifecycle_status = 'active'
"""


def _evidence_source_condition(*, allow_unknown_null: bool) -> str:
    currency = """NEW.currency_source NOT IN ('legacy_unknown','explicit')
        OR NEW.currency IS t.currency_code"""
    if allow_unknown_null:
        # The cache's conventional USD fallback must not silently become
        # verified currency. The version remains legacy_unknown until an owner
        # approves that exact immutable evidence ID.
        currency += """ OR (NEW.currency_source = 'legacy_unknown'
            AND NEW.currency IS NULL AND t.currency_code = 'USD')"""
    return f"""NOT EXISTS ({_CACHE} AND b.id = NEW.connection_id
        AND b.institution_id = NEW.institution_id AND c.id = NEW.card_id
        AND t.pending = 0 AND t.posted_date = NEW.posted_date
        AND t.amount_cents = NEW.amount_cents AND ({currency})
        AND t.plaid_transaction_id = (SELECT s.provider_id FROM si_sources s
            WHERE s.owner_id = NEW.owner_id AND s.id = NEW.source_id
            AND s.connection_id = NEW.connection_id AND s.card_id = NEW.card_id)
        AND (NEW.predecessor_id IS NULL OR EXISTS (SELECT 1 FROM si_sources p
            WHERE p.owner_id = NEW.owner_id AND p.id = NEW.predecessor_id
            AND p.connection_id = b.id)))"""


def _currency_review_condition(*, allow_unknown_null: bool) -> str:
    currency = "e.currency = NEW.currency"
    if allow_unknown_null:
        currency = """(e.currency = NEW.currency
            OR (e.currency IS NULL AND NEW.currency = 'USD'))"""
    if allow_unknown_null:
        # This review is bound to the exact active bank/card/source and stream,
        # including a retired card whose bank remains connected.
        joins = """JOIN si_sources s ON s.owner_id = e.owner_id
                AND s.id = e.source_id AND s.connection_id = e.connection_id
                AND s.card_id = e.card_id
            JOIN card_accounts c ON c.id = e.card_id
                AND c.connection_id = e.connection_id
            JOIN bank_connections b ON b.id = e.connection_id
                AND b.owner_id = e.owner_id AND b.lifecycle_status = 'active'
            """
    else:
        joins = ""
    return f"""NOT EXISTS (SELECT 1 FROM si_evidence e
        {joins}JOIN si_memberships m ON m.owner_id = e.owner_id
            AND m.source_id = e.source_id
        JOIN si_decisions d ON d.owner_id = m.owner_id
            AND d.stream_id = m.stream_id
        WHERE e.owner_id = NEW.owner_id AND e.id = NEW.evidence_id
        AND e.currency_source = 'legacy_unknown' AND {currency}
        AND e.valid_to IS NULL AND m.valid_to IS NULL
        AND d.version = NEW.decision_version AND d.action = 'confirm_currency')"""


def _create(name: str, table: str, condition: str, *, error: str) -> None:
    op.execute(f"""
        CREATE TRIGGER si_{name} BEFORE INSERT ON {table}
        WHEN {condition}
        BEGIN SELECT RAISE(ABORT, 'si_{error}'); END
    """)


def upgrade() -> None:
    # Create replacement guards before removing the older guards. A failed
    # SQLite DDL step must not briefly leave accepted evidence unguarded.
    _create(
        "evidence_source_v2",
        "si_evidence",
        _evidence_source_condition(allow_unknown_null=True),
        error="evidence_source",
    )
    _create(
        "currency_review_v2",
        "si_currency_approvals",
        _currency_review_condition(allow_unknown_null=True),
        error="currency_review",
    )
    op.execute("DROP TRIGGER si_evidence_source")
    op.execute("DROP TRIGGER si_currency_review")


def downgrade() -> None:
    _create(
        "currency_review",
        "si_currency_approvals",
        _currency_review_condition(allow_unknown_null=False),
        error="currency_review",
    )
    _create(
        "evidence_source",
        "si_evidence",
        _evidence_source_condition(allow_unknown_null=False),
        error="evidence_source",
    )
    op.execute("DROP TRIGGER si_currency_review_v2")
    op.execute("DROP TRIGGER si_evidence_source_v2")
