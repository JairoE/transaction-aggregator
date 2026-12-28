"""Exercise the real migration chain, including writes from the pre-0011 cache."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import BankConnection, Base, CardAccount, Owner, SyncJob, Transaction
from tests.conftest import alembic_config


@pytest.fixture(autouse=True)
def clear_external_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # Alembic prefers the process URL, so clear it before migration fixtures run.
    monkeypatch.delenv("DATABASE_URL", raising=False)


def test_populated_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "cache.db"
    url = f"sqlite+pysqlite:///{path}"
    config = alembic_config(url)
    scripts = ScriptDirectory.from_config(config)
    assert len(scripts.get_heads()) == 1
    assert scripts.get_revision("0011").down_revision == "0010"
    command.upgrade(config, "0010")
    engine = create_engine(url)
    with Session(engine) as session:
        session.add(Owner(id="a", email="a@example.org", password_hash="fake"))
        session.add(
            BankConnection(
                id="bank",
                owner_id="a",
                institution_id="i",
                institution_name="Example",
                plaid_environment="sandbox",
                bank_slug="example",
                sync_cursor="saved",
            )
        )
        session.add(
            CardAccount(
                id="card",
                connection_id="bank",
                plaid_account_id="account",
                name="Example",
            )
        )
        session.add(
            Transaction(
                id="tx",
                plaid_transaction_id="provider",
                card_account_id="card",
                name="Original",
                search_text="original",
                amount_cents=1200,
            )
        )
        session.add(SyncJob(id="job", connection_id="bank", trigger="manual"))
        session.commit()

    for target in ("0011", "0010", "0011"):
        if target == "0010":
            command.downgrade(config, target)
        else:
            command.upgrade(config, target)
        with Session(engine) as session:
            assert session.scalar(select(BankConnection.sync_cursor)) == "saved"
            assert session.scalar(select(Transaction.amount_cents)) == 1200
            assert session.scalar(select(SyncJob.id)) == "job"

        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            if target == "0011":
                for name in (
                    "si_streams",
                    "si_sources",
                    "si_decisions",
                    "si_lineage",
                    "si_assignments",
                    "si_currency_approvals",
                    "si_evidence",
                    "si_memberships",
                ):
                    table = Base.metadata.tables[name]
                    assert not table.dialect_options["sqlite"]["with_rowid"]
                    with pytest.raises(
                        sqlite3.OperationalError, match="no such column: rowid"
                    ):
                        db.execute(f"SELECT rowid FROM {name}")
                db.execute("INSERT INTO si_state (owner_id,id) VALUES ('a','state')")
                db.execute("""
                    INSERT INTO si_sources (owner_id,id,connection_id,card_id,provider_id)
                    VALUES ('a','source','bank','card','provider')
                """)
            else:
                assert not db.execute(
                    "SELECT name FROM sqlite_master WHERE name GLOB 'si_*'"
                ).fetchall()
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute("""
                    INSERT INTO sync_jobs (id,connection_id,trigger,state,attempts,
                                           run_after,created_at,updated_at)
                    SELECT 'dupe',connection_id,trigger,'queued',0,run_after,created_at,updated_at
                    FROM sync_jobs
                """)
            db.execute("""
                INSERT INTO transactions (
                    id,plaid_transaction_id,card_account_id,name,search_text,amount_cents,
                    currency_code,pending,created_at,updated_at
                ) SELECT 'temporary','provider-2',card_account_id,'Inserted','inserted',
                         amount_cents,currency_code,0,created_at,updated_at FROM transactions
            """)
            match = "SELECT rowid FROM transactions_fts WHERE transactions_fts MATCH ?"
            assert db.execute(match, ("Inserted",)).fetchall()
            db.execute("DELETE FROM transactions WHERE id = 'temporary'")
            assert not db.execute(match, ("Inserted",)).fetchall()
            for term in ("Edited", "Original"):
                db.execute(
                    "UPDATE transactions SET name=?, search_text=?", (term, term)
                )
                assert db.execute(match, (term,)).fetchall() == [(1,)]
            assert not db.execute(match, ("Edited",)).fetchall()
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
    engine.dispose()


def test_migration_preserves_legacy_data_on_invalid_state(
    migrated_sqlite_path: str, seeded_card: dict[str, str]
) -> None:
    with closing(sqlite3.connect(migrated_sqlite_path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("INSERT INTO si_state (owner_id,id) VALUES ('owner-1','x')")
        for fields in (
            "generation=-1",
            "processed_generation=1",
            "decision_version=1.5",
            "attempts=-1",
            "run_token='orphan'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute(f"UPDATE si_state SET {fields}")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute("INSERT INTO si_state (owner_id,id) VALUES ('owner-1','y')")
        assert (
            db.execute("SELECT id FROM card_accounts").fetchone()[0]
            == seeded_card["card_id"]
        )
