"""Scoped subscription persistence. The sync or request writer owns the commit."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import and_, case, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BankConnection, CardAccount, Transaction
from app.subscriptions.models import CurrencyApproval, EvidenceVersion, Source


@dataclass(frozen=True, slots=True)
class EvidenceRow:
    id: str
    card_id: str
    institution_id: str
    posted_date: date
    amount_cents: int
    currency: str | None
    currency_source: str
    merchant_id: str | None
    merchant: str | None
    descriptor: str
    category: str | None
    predecessor_id: str | None
    observed_at: datetime
    connection_id: str
    source_id: str
    valid_from: int
    valid_to: int | None
    version_id: str


async def source_id_for_transaction(
    session: AsyncSession, owner_id: str, connection_id: str, transaction_id: str
) -> str:
    """Resolve a flushed cache row, even if pending. Re-adds reuse the same ID."""
    row = (
        await session.execute(
            select(Transaction.plaid_transaction_id, Transaction.card_account_id)
            .join(CardAccount, Transaction.card_account_id == CardAccount.id)
            .join(BankConnection, CardAccount.connection_id == BankConnection.id)
            .where(
                BankConnection.owner_id == owner_id,
                BankConnection.id == connection_id,
                BankConnection.lifecycle_status == "active",
                Transaction.id == transaction_id,
            )
        )
    ).one_or_none()
    if row is None:
        raise LookupError("transaction unavailable")

    provider_id, card_id = row
    # The insert guard rejects conflicting identities before ON CONFLICT runs.
    # UPDATE first takes SQLite's writer lock even on a miss, so concurrent
    # resolutions cannot both decide to insert the same provider identity.
    source_id = await session.scalar(
        update(Source)
        .where(
            Source.owner_id == owner_id,
            Source.connection_id == connection_id,
            Source.provider_id == provider_id,
        )
        .values(card_id=card_id)
        .returning(Source.id)
    )
    if source_id is not None:
        return source_id
    return (
        await session.scalars(
            insert(Source)
            .values(
                owner_id=owner_id,
                connection_id=connection_id,
                provider_id=provider_id,
                card_id=card_id,
            )
            .returning(Source.id)
        )
    ).one()


async def load_evidence(
    session: AsyncSession,
    owner_id: str,
    generation: int,
    *,
    decision_version: int | None = None,
) -> list[EvidenceRow]:
    """Read posted versions with current approvals or an explicit decision fence.

    The stable source is the detector ID. version_id is only for binding reviews.
    Never join to the mutable transaction cache when reading a historical generation.
    Retired cards retain posted history while their bank connection remains active.
    """
    evidence = EvidenceVersion
    approval = and_(
        CurrencyApproval.owner_id == evidence.owner_id,
        CurrencyApproval.evidence_id == evidence.id,
    )
    if decision_version is not None:
        approval = and_(approval, CurrencyApproval.decision_version <= decision_version)
    reviewed_legacy = and_(
        CurrencyApproval.id.is_not(None),
        evidence.currency_source == "legacy_unknown",
        or_(evidence.currency.is_(None), evidence.currency == "USD"),
    )
    rows = await session.execute(
        select(
            evidence.source_id.label("id"),
            evidence.card_id,
            evidence.institution_id,
            evidence.posted_date,
            evidence.amount_cents,
            case(
                (reviewed_legacy, CurrencyApproval.currency),
                else_=evidence.currency,
            ).label("currency"),
            case(
                (reviewed_legacy, "owner_confirmed"),
                else_=evidence.currency_source,
            ).label("currency_source"),
            evidence.merchant_id,
            evidence.merchant,
            evidence.descriptor,
            evidence.category,
            evidence.predecessor_id,
            evidence.observed_at,
            evidence.connection_id,
            evidence.source_id,
            evidence.valid_from,
            evidence.valid_to,
            evidence.id.label("version_id"),
        )
        .join(
            BankConnection,
            and_(
                BankConnection.owner_id == evidence.owner_id,
                BankConnection.id == evidence.connection_id,
            ),
        )
        .join(
            CardAccount,
            and_(
                CardAccount.connection_id == evidence.connection_id,
                CardAccount.id == evidence.card_id,
            ),
        )
        .outerjoin(CurrencyApproval, approval)
        .where(
            evidence.owner_id == owner_id,
            BankConnection.lifecycle_status == "active",
            evidence.valid_from <= generation,
            or_(evidence.valid_to.is_(None), generation < evidence.valid_to),
        )
        .order_by(evidence.posted_date, evidence.source_id)
    )
    return [EvidenceRow(**row) for row in rows.mappings()]
