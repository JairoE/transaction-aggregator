"""Bind owner confirmations to detected cadence, currency and phase.

Revision ID: 0014
Revises: 0013
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_INVALID = """
    NEW.cadence_confirmation_pending NOT IN (0,1)
    OR (NEW.confirmed_frequency IS NULL) != (NEW.confirmed_currency IS NULL)
    OR (NEW.confirmed_frequency IS NULL) != (NEW.confirmed_anchor IS NULL)
    OR (NEW.confirmed_frequency IS NOT NULL AND NEW.confirmed_frequency NOT IN
        ('weekly','biweekly','monthly','quarterly','semiannual','annual'))
    OR (NEW.confirmed_currency IS NOT NULL AND NEW.confirmed_currency NOT GLOB
        '[A-Z][A-Z][A-Z]')
    OR (NEW.confirmed_anchor IS NOT NULL AND
        date(NEW.confirmed_anchor) IS NOT NEW.confirmed_anchor)
"""


def upgrade() -> None:
    # SQLite can add these to the existing WITHOUT ROWID table in place. A
    # table recreation would risk its composite owner keys and audit history.
    op.add_column(
        "si_decisions",
        sa.Column(
            "cadence_confirmation_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column("si_decisions", sa.Column("confirmed_frequency", sa.String()))
    op.add_column("si_decisions", sa.Column("confirmed_currency", sa.String()))
    op.add_column("si_decisions", sa.Column("confirmed_anchor", sa.Date()))
    for event in ("INSERT", "UPDATE"):
        op.execute(f"""
            CREATE TRIGGER si_decisions_provenance_{event}
            BEFORE {event} ON si_decisions
            WHEN {_INVALID}
            BEGIN SELECT RAISE(ABORT, 'invalid decision provenance'); END
        """)


def downgrade() -> None:
    for event in ("INSERT", "UPDATE"):
        op.execute(f"DROP TRIGGER si_decisions_provenance_{event}")
    for column in (
        "confirmed_anchor",
        "confirmed_currency",
        "confirmed_frequency",
        "cadence_confirmation_pending",
    ):
        op.drop_column("si_decisions", column)
