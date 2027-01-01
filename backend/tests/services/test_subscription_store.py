import asyncio
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import delete, func, insert, literal, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BankConnection, CardAccount, Owner, Transaction
from app.subscriptions.models import (
    Assignment,
    CurrencyApproval,
    Decision,
    EvidenceVersion,
    Lineage,
    Membership,
    Provenance,
    Source,
    Stream,
)
from app.subscriptions.store import load_evidence, source_id_for_transaction
from tests.fakes import plaid

DAY = date(2026, 3, 10)
OBSERVED = datetime(2026, 3, 11, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clear_external_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # The shared settings fixture installs its own temporary URL after this one.
    monkeypatch.delenv("DATABASE_URL", raising=False)


def transaction(id: str) -> Transaction:
    return Transaction(
        id=id,
        plaid_transaction_id="provider",
        card_account_id="card-a",
        name="Sample",
        amount_cents=1200,
        posted_date=DAY,
    )


@pytest.fixture
async def cache(db_session: AsyncSession) -> AsyncSession:
    for owner in ("a", "b"):
        db_session.add(
            Owner(id=owner, email=f"{owner}@example.org", password_hash="fake")
        )
        db_session.add(
            BankConnection(
                id=f"bank-{owner}",
                owner_id=owner,
                bank_slug="example",
                institution_id="institution",
                institution_name="Example",
                plaid_environment="sandbox",
            )
        )
        db_session.add(
            CardAccount(
                id=f"card-{owner}",
                connection_id=f"bank-{owner}",
                plaid_account_id=f"account-{owner}",
                name="Example",
            )
        )
    db_session.add(transaction("tx"))
    await db_session.flush()
    return db_session


def evidence(source_id: str, start: int = 1, **changes) -> EvidenceVersion:
    values = dict(
        owner_id="a",
        source_id=source_id,
        card_id="card-a",
        connection_id="bank-a",
        institution_id="institution",
        posted_date=DAY,
        amount_cents=1200,
        currency="USD",
        currency_source="legacy_unknown",
        descriptor="Sample",
        observed_at=OBSERVED,
        valid_from=start,
    )
    return EvidenceVersion(**(values | changes))


async def save(session, *records):
    session.add_all(records)
    await session.flush()


async def reject(session, record):
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await save(session, record)


async def count(session, table):
    return await session.scalar(select(func.count()).select_from(table))


async def test_identity_replay_removal_and_readd(cache):
    source_id = await source_id_for_transaction(cache, "a", "bank-a", "tx")
    assert await source_id_for_transaction(cache, "a", "bank-a", "tx") == source_id
    assert source_id not in {"tx", "provider"}
    await save(
        cache, Provenance(owner_id="a", transaction_id="tx", currency_source="explicit")
    )
    version = evidence(source_id, currency_source="explicit")
    await save(cache, version)
    assert await load_evidence(cache, "a", 0) == []
    assert await load_evidence(cache, "b", 1) == []
    version.valid_to = 2
    await cache.flush()
    await cache.execute(delete(Transaction))
    assert await count(cache, Provenance) == 0
    assert await count(cache, Source) == 1
    assert await load_evidence(cache, "a", 2) == []
    [historical] = await load_evidence(cache, "a", 1)
    assert historical.id == historical.source_id == source_id
    assert historical.observed_at == OBSERVED and historical.posted_date == DAY
    assert historical.valid_to == 2 and historical.currency_source == "explicit"
    await save(cache, transaction("readded"))
    assert await source_id_for_transaction(cache, "a", "bank-a", "readded") == source_id
    await save(cache, evidence(source_id, 3))
    [current] = await load_evidence(cache, "a", 3)
    assert current.id == historical.id and current.version_id != historical.version_id
    assert await count(cache, EvidenceVersion) == 2
    await cache.execute(
        update(CardAccount).where(CardAccount.id == "card-a").values(is_active=False)
    )
    # Card retirement changes current account selection, not posted bank history.
    assert (await load_evidence(cache, "a", 3))[0].version_id == current.version_id
    assert (await load_evidence(cache, "a", 1))[0].version_id == historical.version_id


async def test_retired_card_history_survives_replacement_until_bank_disconnect(cache):
    old_source = await source_id_for_transaction(cache, "a", "bank-a", "tx")
    await save(cache, evidence(old_source, currency_source="explicit"))
    await save(
        cache,
        CardAccount(
            id="card-a-new",
            connection_id="bank-a",
            plaid_account_id="account-a-new",
            name="Replacement",
        ),
    )
    cache.add(
        Transaction(
            id="tx-new",
            plaid_transaction_id="provider-new",
            card_account_id="card-a-new",
            name="Sample",
            amount_cents=1600,
            posted_date=date(2026, 4, 10),
        )
    )
    await cache.flush()
    new_source = await source_id_for_transaction(cache, "a", "bank-a", "tx-new")
    await save(
        cache,
        evidence(
            new_source,
            start=2,
            card_id="card-a-new",
            posted_date=date(2026, 4, 10),
            amount_cents=1600,
            currency_source="explicit",
        ),
    )
    await cache.execute(
        update(CardAccount).where(CardAccount.id == "card-a").values(is_active=False)
    )

    generation_one = await load_evidence(cache, "a", 1)
    generation_two = await load_evidence(cache, "a", 2)
    assert [
        (row.source_id, row.card_id, row.amount_cents) for row in generation_one
    ] == [(old_source, "card-a", 1200)]
    assert [
        (row.source_id, row.card_id, row.amount_cents) for row in generation_two
    ] == [
        (old_source, "card-a", 1200),
        (new_source, "card-a-new", 1600),
    ]
    assert sum(row.amount_cents for row in generation_two) == 2800
    assert await load_evidence(cache, "b", 2) == []

    await cache.execute(
        update(BankConnection)
        .where(BankConnection.id == "bank-a")
        .values(lifecycle_status="removed")
    )
    assert await load_evidence(cache, "a", 1) == []
    assert await load_evidence(cache, "a", 2) == []


async def test_correction_can_change_cards_inside_the_same_connection(cache):
    source_id = await source_id_for_transaction(cache, "a", "bank-a", "tx")
    original = evidence(source_id)
    await save(
        cache,
        original,
        Provenance(owner_id="a", transaction_id="tx", currency_source="legacy_unknown"),
    )
    await save(
        cache,
        CardAccount(
            id="replacement",
            connection_id="bank-a",
            plaid_account_id="new",
            name="Replacement",
        ),
    )
    original.valid_to = 2
    await cache.execute(update(Transaction).values(card_account_id="replacement"))
    assert await source_id_for_transaction(cache, "a", "bank-a", "tx") == source_id
    await save(cache, evidence(source_id, 2, card_id="replacement"))
    assert (await load_evidence(cache, "a", 1))[0].card_id == "card-a"
    assert (await load_evidence(cache, "a", 2))[0].card_id == "replacement"


async def test_owner_and_cache_guards_on_inserts_and_updates(cache):
    for owner, bank in (("a", "bank-b"), ("b", "bank-a"), ("b", "bank-b")):
        with pytest.raises(LookupError):
            await source_id_for_transaction(cache, owner, bank, "tx")
        await reject(
            cache,
            Source(
                owner_id=owner,
                connection_id=bank,
                card_id="card-a",
                provider_id="provider",
            ),
        )
    await reject(
        cache, Provenance(owner_id="b", transaction_id="tx", currency_source="explicit")
    )
    source_id = await source_id_for_transaction(cache, "a", "bank-a", "tx")
    await save(
        cache, Provenance(owner_id="a", transaction_id="tx", currency_source="explicit")
    )
    await save(
        cache, Stream(owner_id="b", id="foreign"), Stream(owner_id="a", id="local")
    )
    for changes in (
        {"owner_id": "b"},
        {"connection_id": "bank-b"},
        {"card_id": "card-b"},
        {"institution_id": "other"},
        {"source_id": "unknown"},
        {"amount_cents": 12},
        {"currency": "CAD"},
        {"currency_source": "owner_confirmed"},
    ):
        await reject(cache, evidence(**({"source_id": source_id} | changes)))
    await reject(
        cache,
        Membership(
            owner_id="a", stream_id="foreign", source_id=source_id, valid_from=1
        ),
    )
    await reject(
        cache,
        Membership(
            owner_id="b", stream_id="foreign", source_id=source_id, valid_from=1
        ),
    )
    await reject(
        cache,
        Decision(
            owner_id="b",
            stream_id="local",
            version=1,
            action="edit",
            effective_date=DAY,
        ),
    )
    for statement in (
        update(BankConnection)
        .where(BankConnection.id == "bank-a")
        .values(owner_id="b"),
        update(CardAccount)
        .where(CardAccount.id == "card-a")
        .values(connection_id="bank-b"),
        update(Transaction).values(card_account_id="card-b"),
        update(Provenance).values(owner_id="b"),
        update(Source).values(card_id="card-b"),
    ):
        with pytest.raises(IntegrityError):
            async with cache.begin_nested():
                await cache.execute(statement)
    await cache.execute(update(Transaction).values(pending=True))
    await reject(cache, evidence(source_id))


async def test_generation_intervals_and_estimate_constraints(cache):
    source_id = await source_id_for_transaction(cache, "a", "bank-a", "tx")
    await save(cache, Stream(owner_id="a", id="s"), Stream(owner_id="a", id="other"))
    for start, end in ((1, 4), (4, None)):
        await save(cache, evidence(source_id, start, valid_to=end))
        await save(
            cache,
            Membership(
                owner_id="a",
                stream_id="s",
                source_id=source_id,
                valid_from=start,
                valid_to=end,
            ),
        )
    for start, end in ((1, 2), (2, 3), (3, 5), (5, None), (0, 0), (-1, 0)):
        await reject(cache, evidence(source_id, start, valid_to=end))
        await reject(
            cache,
            Membership(
                owner_id="a",
                stream_id="other",
                source_id=source_id,
                valid_from=start,
                valid_to=end,
            ),
        )
    for fields in (
        {"kind": "unknown"},
        {"status": "unknown"},
        {"confidence": "certain"},
        {"frequency": "daily"},
        {"expected_currency": "USD"},
        {"expected_cents": 1},
        {"expected_cents": 0, "expected_currency": "USD"},
        {"expected_cents": 1.5, "expected_currency": "USD"},
        {"expected_cents": 2**53, "expected_currency": "USD"},
    ):
        await reject(cache, Stream(owner_id="a", **fields))


def decision(version, action, stream="s"):
    return Decision(
        owner_id="a",
        stream_id=stream,
        action=action,
        version=version,
        effective_date=DAY,
        name="Manual name",
        frequency="monthly",
        expected_cents=1100,
        expected_currency="USD",
    )


async def test_decisions_cannot_be_replaced_with_recursive_triggers_off(cache):
    await cache.execute(text("PRAGMA recursive_triggers = OFF"))
    assert await cache.scalar(text("PRAGMA recursive_triggers")) == 0
    await save(cache, Stream(owner_id="a", id="s"), Stream(owner_id="b", id="s"))
    original = decision(1, "edit")
    await save(cache, original)

    replacement = text("""
        INSERT OR REPLACE INTO si_decisions
            (owner_id, id, version, stream_id, action, effective_date)
        VALUES (:owner, :id, :version, 's', 'dismiss', '2026-03-10')
    """)
    for id, version in ((original.id, 2), ("new", 1)):
        with pytest.raises(IntegrityError, match="si_decisions_append_only"):
            await cache.execute(
                replacement, {"owner": "a", "id": id, "version": version}
            )
    with pytest.raises(OperationalError, match="no column named rowid"):
        await cache.execute(
            text("""
            INSERT OR REPLACE INTO si_decisions
                (rowid, owner_id, id, version, stream_id, action, effective_date)
            VALUES (1, 'a', 'new', 2, 's', 'dismiss', '2026-03-10')
        """)
        )

    await cache.execute(replacement, {"owner": "b", "id": original.id, "version": 1})
    await save(cache, decision(2, "dismiss"))
    assert [
        tuple(row)
        for row in await cache.execute(
            select(
                Decision.owner_id, Decision.version, Decision.action, Decision.name
            ).order_by(Decision.owner_id, Decision.version)
        )
    ] == [
        ("a", 1, "edit", "Manual name"),
        ("a", 2, "dismiss", "Manual name"),
        ("b", 1, "dismiss", None),
    ]


async def test_concurrent_resolution_reuses_the_same_source(cache, database):
    await cache.commit()

    async def resolve():
        async with database.session() as session:
            source = await source_id_for_transaction(session, "a", "bank-a", "tx")
            await session.commit()
            return source

    first, second = await asyncio.gather(resolve(), resolve())
    assert first == second
    assert await count(cache, Source) == 1


@pytest.fixture
async def history(cache):
    await cache.execute(text("PRAGMA recursive_triggers = OFF"))
    assert await cache.scalar(text("PRAGMA foreign_keys")) == 1
    source = await source_id_for_transaction(cache, "a", "bank-a", "tx")
    await save(cache, *(Stream(owner_id="a", id=i) for i in ("s", "child", "other")))
    await save(
        cache,
        evidence(source, id="reviewed"),
        Membership(owner_id="a", stream_id="s", source_id=source, valid_from=1),
    )
    await save(
        cache,
        decision(1, "split"),
        decision(2, "split"),
        decision(3, "confirm_currency"),
        decision(4, "confirm_currency"),
    )
    await save(
        cache,
        Assignment(
            owner_id="a",
            stream_id="s",
            source_id=source,
            action="pin",
            decision_version=1,
        ),
        Lineage(owner_id="a", parent_id="s", child_id="child", decision_version=1),
        CurrencyApproval(
            owner_id="a", evidence_id="reviewed", currency="USD", decision_version=3
        ),
    )
    return source


async def reject_replacement(session, model, target=None, **changes):
    table = model.__table__
    columns = [literal(changes[c.name]) if c.name in changes else c for c in table.c]
    source = select(*columns)
    if target is not None:
        source = source.where(table.c.id == target)
    replacement = (
        insert(table).prefix_with("OR REPLACE").from_select(table.c.keys(), source)
    )
    with pytest.raises(IntegrityError) as error:
        async with session.begin_nested():
            await session.execute(replacement)
    prefix = table.name if table.name.startswith("si_") else f"si_{table.name}"
    assert str(error.value.orig).startswith(f"{prefix}_")


async def test_replacement_cannot_redirect_history_or_cascade_from_its_parents(
    cache, history
):
    await reject_replacement(cache, Lineage, child_id="other", decision_version=2)
    await reject_replacement(cache, Lineage, id="new", decision_version=2)
    await reject_replacement(cache, Assignment, decision_version=2)
    await reject_replacement(cache, Assignment, id="new", action="exclude")
    await reject_replacement(cache, CurrencyApproval, decision_version=4)
    await reject_replacement(cache, CurrencyApproval, id="new", decision_version=4)
    await reject_replacement(cache, Source, id="new")
    another = transaction("another")
    another.plaid_transaction_id = "other-provider"
    await save(cache, another)
    await reject_replacement(cache, Source, provider_id="other-provider")
    await reject_replacement(cache, Stream, target="s", status="active")
    assert await source_id_for_transaction(cache, "a", "bank-a", "tx") == history
    assert await cache.scalar(select(Lineage.decision_version)) == 1
    assert await cache.scalar(select(Assignment.action)) == "pin"
    assert await cache.scalar(select(CurrencyApproval.decision_version)) == 3
    assert not (await cache.execute(text("PRAGMA foreign_key_check"))).all()


async def test_closed_versions_keep_membership_and_review_after_replacement_attempts(
    cache, history
):
    for model in (EvidenceVersion, Membership):
        await reject_replacement(cache, model, id="new", valid_from=2)
        await cache.execute(update(model).values(valid_to=2))
        await reject_replacement(cache, model, id="new")
        await reject_replacement(cache, model, valid_from=2, valid_to=None)
        with pytest.raises(IntegrityError):
            await cache.execute(update(model).values(valid_to=3))
    with pytest.raises(IntegrityError):
        await cache.execute(update(Membership).values(stream_id="child"))
    await cache.execute(update(Stream).values(version=1))
    await save(
        cache,
        evidence(history, 2),
        Membership(owner_id="a", stream_id="child", source_id=history, valid_from=2),
    )
    [old] = await load_evidence(cache, "a", 1, decision_version=3)
    [current] = await load_evidence(cache, "a", 2)
    assert old.version_id == "reviewed" and old.currency_source == "owner_confirmed"
    assert (
        current.version_id != old.version_id
        and current.currency_source == "legacy_unknown"
    )
    assert list(
        await cache.scalars(
            select(Membership.stream_id).order_by(Membership.valid_from)
        )
    ) == ["s", "child"]
    assert not (await cache.execute(text("PRAGMA foreign_key_check"))).all()


async def test_null_legacy_currency_overlay_is_exact_version_and_decision_fenced(
    cache,
) -> None:
    source_id = await source_id_for_transaction(cache, "a", "bank-a", "tx")
    await save(cache, Stream(owner_id="a", id="legacy-stream"))
    version = evidence(source_id, id="null-legacy", currency=None)
    await save(
        cache,
        version,
        Membership(
            owner_id="a", stream_id="legacy-stream", source_id=source_id, valid_from=1
        ),
    )
    await save(cache, decision(1, "confirm_currency", stream="legacy-stream"))
    await save(
        cache,
        CurrencyApproval(
            owner_id="a", evidence_id="null-legacy", decision_version=1, currency="USD"
        ),
    )
    [before] = await load_evidence(cache, "a", 1, decision_version=0)
    [reviewed] = await load_evidence(cache, "a", 1, decision_version=1)
    assert before.currency is None and before.currency_source == "legacy_unknown"
    assert reviewed.currency == "USD" and reviewed.currency_source == "owner_confirmed"
    version.valid_to = 2
    await cache.flush()
    await save(cache, evidence(source_id, 2, id="corrected-null", currency=None))
    [corrected] = await load_evidence(cache, "a", 2, decision_version=1)
    assert corrected.version_id == "corrected-null"
    assert corrected.currency is None and corrected.currency_source == "legacy_unknown"


@pytest.mark.parametrize(
    ("model", "target", "other"),
    [
        (CardAccount, "card-a", "card-b"),
        (BankConnection, "bank-a", "bank-b"),
        (Owner, "a", "b"),
    ],
)
async def test_legacy_parent_replacement_cannot_purge_history(
    cache, history, model, target, other
):
    table = model.__tablename__
    # Different primary key, same unique email, account or active institution.
    await reject_replacement(cache, model, target=target, id="new")
    for operation in (
        f"INSERT OR REPLACE INTO {table} SELECT * FROM {table} WHERE id=:target",
        f"UPDATE OR REPLACE {table} SET rowid=(SELECT rowid FROM {table} WHERE id=:target) WHERE id=:other",
    ):
        with pytest.raises(IntegrityError, match="si_"):
            async with cache.begin_nested():
                await cache.execute(text(operation), {"target": target, "other": other})
    assert await count(cache, CurrencyApproval) == 1
    assert await count(cache, Lineage) == 1


async def test_cache_updates_sync_replay_and_disconnect_with_evidence(
    db_session,
    connected_connection,
    owner,
    sync_service,
    connection_service,
    fake_plaid,
):
    bank = connected_connection.id
    charge = plaid.transaction("provider", "acct-credit-1", posted=DAY, amount="12.00")
    fake_plaid.script_sync(
        connected_connection.access_token,
        [
            plaid.page(added=[charge]),
            plaid.page(
                request_cursor="cursor-1", added=[charge], next_cursor="cursor-2"
            ),
        ],
    )
    assert (await sync_service.synchronize(bank)).added == 1
    tx = await db_session.scalar(select(Transaction))
    source = await source_id_for_transaction(db_session, owner.id, bank, tx.id)
    await save(
        db_session,
        evidence(
            source,
            owner_id=owner.id,
            connection_id=bank,
            card_id=tx.card_account_id,
            institution_id="ins_128026",
        ),
    )
    await db_session.execute(update(Owner).values(email="updated@example.org"))
    await db_session.execute(update(CardAccount).values(name="Updated"))
    await db_session.commit()
    assert (await sync_service.synchronize(bank)).added == 0
    assert await source_id_for_transaction(db_session, owner.id, bank, tx.id) == source
    assert len(await load_evidence(db_session, owner.id, 1)) == 1
    await connection_service.disconnect(owner, bank)
    assert (
        await count(db_session, Source) == await count(db_session, EvidenceVersion) == 0
    )
    assert await db_session.scalar(select(BankConnection.lifecycle_status)) == "removed"


@pytest.mark.parametrize("parent", [Source, CardAccount, BankConnection, Owner])
async def test_purge_cascades_still_remove_history(cache, history, parent):
    await cache.execute(delete(parent))
    for model in (Source, EvidenceVersion, Assignment, Membership, CurrencyApproval):
        assert await count(cache, model) == 0
    assert await count(cache, Decision) == (0 if parent is Owner else 4)
    assert await count(cache, Lineage) == (0 if parent is Owner else 1)
    assert not (await cache.execute(text("PRAGMA foreign_key_check"))).all()


async def test_decisions_approvals_and_source_purge(cache):
    source_id = await source_id_for_transaction(cache, "a", "bank-a", "tx")
    original = evidence(source_id)
    await save(
        cache, original, Stream(owner_id="a", id="s"), Stream(owner_id="a", id="child")
    )
    await save(
        cache,
        Membership(owner_id="a", stream_id="s", source_id=source_id, valid_from=1),
    )
    await save(cache, decision(1, "split"), decision(2, "confirm_currency"))
    await reject(cache, decision(2, "edit"))
    await save(
        cache,
        Lineage(owner_id="a", parent_id="s", child_id="child", decision_version=1),
    )
    await save(
        cache,
        Assignment(
            owner_id="a",
            source_id=source_id,
            stream_id="s",
            decision_version=1,
            action="pin",
        ),
    )
    await save(cache, decision(3, "edit"))
    await save(
        cache,
        Assignment(
            owner_id="a",
            source_id=source_id,
            stream_id="s",
            decision_version=3,
            action="exclude",
        ),
    )
    for version, currency in ((1, "USD"), (2, "CAD")):
        await reject(
            cache,
            CurrencyApproval(
                owner_id="a",
                evidence_id=original.id,
                decision_version=version,
                currency=currency,
            ),
        )
    await save(
        cache,
        CurrencyApproval(
            owner_id="a", evidence_id=original.id, decision_version=2, currency="USD"
        ),
    )
    [before_review] = await load_evidence(cache, "a", 1, decision_version=1)
    assert before_review.currency_source == "legacy_unknown"
    assert (await load_evidence(cache, "a", 1))[0].currency_source == "owner_confirmed"
    with pytest.raises(IntegrityError):
        async with cache.begin_nested():
            await cache.execute(update(EvidenceVersion).values(amount_cents=1300))
    original.valid_to = 2
    await cache.flush()
    await cache.execute(update(Transaction).values(amount_cents=1300))
    await save(cache, evidence(source_id, 2, amount_cents=1300))
    [corrected] = await load_evidence(cache, "a", 2)
    assert (
        corrected.currency_source == "legacy_unknown" and corrected.amount_cents == 1300
    )

    await cache.execute(delete(Transaction))
    assert await count(cache, Assignment) == 2
    assert await count(cache, Membership) == 1
    await cache.execute(update(BankConnection).values(lifecycle_status="removed"))
    assert await load_evidence(cache, "a", 1) == []
    await cache.execute(delete(CardAccount).where(CardAccount.id == "card-a"))
    for table in (Source, EvidenceVersion, CurrencyApproval, Assignment, Membership):
        assert await count(cache, table) == 0
    assert await count(cache, Lineage) == 1
    assert await count(cache, Decision) == 3
    assert await cache.scalar(select(Decision.name)) == "Manual name"
    await cache.execute(delete(Owner).where(Owner.id == "a"))
    for table in (Lineage, Decision, Stream):
        assert await count(cache, table) == 0


async def test_cycles_across_lineage_and_survivors_are_rejected(cache):
    await save(cache, *(Stream(owner_id="a", id=id) for id in ("s", "b", "c")))
    await save(cache, decision(1, "split"), decision(2, "merge", "s"))
    await save(
        cache, Lineage(owner_id="a", parent_id="s", child_id="b", decision_version=1)
    )
    await cache.execute(
        update(Stream).where(Stream.id == "b").values(status="merged", survivor_id="c")
    )
    await reject(
        cache, Lineage(owner_id="a", parent_id="c", child_id="s", decision_version=2)
    )
    await reject(
        cache, Lineage(owner_id="a", parent_id="s", child_id="s", decision_version=1)
    )
    for statement in (
        update(Stream).where(Stream.id == "c").values(status="merged", survivor_id="s"),
        update(Lineage).values(child_id="c"),
        update(Decision).values(action="dismiss"),
        delete(Decision),
    ):
        with pytest.raises(IntegrityError):
            async with cache.begin_nested():
                await cache.execute(statement)
