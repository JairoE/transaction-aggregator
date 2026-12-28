"""SQLite-specific archive invariants on disposable production migrations."""

import json
import sqlite3
from contextlib import closing

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import (
    BankConnection,
    Base,
    CardAccount,
    Owner,
    SyncJob,
    Transaction,
    new_id,
)
from app.reporting.models import Run
from app.reporting.schedule import Slot, periods
from app.reporting.store import Manual, Revision, materialize, persist
from tests.conftest import alembic_config
from tests.migrations.test_push import seed as seed_device
from tests.services.test_push_devices import setup_owners
from tests.services.test_report_store import DUE, prepare, record_slot

TABLES = ("si_schedules", "si_runs", "si_requests", "si_reports")


def test_populated_0012_round_trip(tmp_path, monkeypatch):
    # Environment overrides Config. Never run this against an inherited URL.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    path = tmp_path / "archive.db"
    url = f"sqlite+pysqlite:///{path}"
    config = alembic_config(url)
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["0013"]
    assert scripts.get_revision("0013").down_revision == "0012"
    command.upgrade(config, "0012")
    engine = create_engine(url)
    with Session(engine) as session:
        session.add_all(
            [
                Owner(id="a", email="a@example.org", password_hash="fake"),
                BankConnection(
                    id="bank",
                    owner_id="a",
                    institution_id="i",
                    institution_name="Example",
                    plaid_environment="sandbox",
                    bank_slug="example",
                    sync_cursor="saved",
                ),
                CardAccount(
                    id="card",
                    connection_id="bank",
                    plaid_account_id="account",
                    name="Card",
                ),
                Transaction(
                    id="tx",
                    plaid_transaction_id="provider",
                    card_account_id="card",
                    name="Original",
                    search_text="original",
                    amount_cents=1200,
                ),
                SyncJob(id="job", connection_id="bank", trigger="manual"),
            ]
        )
        session.commit()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        seed_device(db)
        db.execute(
            "INSERT INTO si_state (owner_id,id,generation) VALUES ('a','state',8)"
        )
    for target in ("0013", "0012", "0013"):
        (command.downgrade if target == "0012" else command.upgrade)(config, target)
        with Session(engine) as session:
            assert session.scalar(select(BankConnection.sync_cursor)) == "saved"
            assert session.scalar(select(Transaction.amount_cents)) == 1200
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            assert db.execute("SELECT generation FROM si_state").fetchone() == (8,)
            assert db.execute("SELECT claim_token FROM si_attempts").fetchone() == (
                "claim",
            )
            assert db.execute("SELECT state FROM si_outbox").fetchone() == ("running",)
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute("""
                    INSERT INTO sync_jobs(id,connection_id,trigger,state,attempts,run_after,created_at,updated_at)
                    SELECT 'dupe',connection_id,trigger,'queued',0,run_after,created_at,updated_at FROM sync_jobs
                """)
            for term in ("edited", "original"):
                db.execute("UPDATE transactions SET search_text=?", (term,))
                assert db.execute(
                    "SELECT rowid FROM transactions_fts WHERE transactions_fts MATCH ?",
                    (term,),
                ).fetchall() == [(1,)]
            if target == "0012":
                names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
                assert not names.intersection(TABLES)
                assert (
                    not {
                        "si_outbox_report",
                        "si_report_owner_INSERT",
                        "si_report_owner_UPDATE",
                    }
                    & names
                )
            else:
                for table in TABLES:
                    assert not Base.metadata.tables[table].dialect_options["sqlite"][
                        "with_rowid"
                    ]
                    with pytest.raises(sqlite3.OperationalError, match="rowid"):
                        db.execute(f"SELECT rowid FROM {table}")
                db.execute("""INSERT INTO si_schedules(owner_id,id,version,mode,effective_at,scanned_through)
                              VALUES ('a','pref',1,'monthly','2026-09-01','2026-09-01')""")
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
    engine.dispose()


def clone(db, table, row_id, **changes):
    row = dict(db.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())
    row.update(changes)
    db.execute(
        f"INSERT OR REPLACE INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
        tuple(row.values()),
    )


async def test_history_resists_replace_identity_changes_and_foreign_links(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        first = await record_slot(session)
        manual = Manual(new_id())
        other = await persist(session, "a", prepare(previous=first.id), manual)
        await materialize(session, "a", DUE.replace(day=15))
        run = await session.scalar(select(Run).where(Run.due_at != DUE))
    await database.dispose()
    with closing(sqlite3.connect(database.engine.url.database)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=OFF")
        for table in TABLES:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"DELETE FROM {table}")
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}")
            existing = db.execute(f"SELECT id FROM {table} LIMIT 1").fetchone()[0]
            with pytest.raises(sqlite3.IntegrityError):
                clone(db, table, existing, id=new_id())
        for statement in (
            "UPDATE si_reports SET snapshot_json='{}'",
            "UPDATE si_reports SET revision=revision+1",
            "UPDATE si_requests SET digest=zeroblob(32)",
            "UPDATE si_requests SET owner_id='b'",
            "UPDATE si_runs SET status='running' WHERE status='queued'",
            "UPDATE si_runs SET attempts=7 WHERE status='queued'",
            "UPDATE si_runs SET retry_at='2027' WHERE status='queued'",
            "UPDATE si_runs SET due_at='2027'",
            "UPDATE si_runs SET status='queued',report_id=NULL WHERE status='succeeded'",
            "UPDATE si_schedules SET version=2",
            "UPDATE si_schedules SET scanned_through='2030'",
            "UPDATE si_schedules SET scanned_through=effective_at",
            "UPDATE OR REPLACE owners SET email='a@example.org' WHERE id='b'",
            "INSERT OR REPLACE INTO owners SELECT * FROM owners WHERE id='a'",
            """INSERT OR REPLACE INTO owners(rowid,id,email,password_hash,created_at,updated_at)
               SELECT rowid,'c','c@example.org','fake',created_at,updated_at FROM owners WHERE id='a'""",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
        for payload in (
            {"descriptor": "unexpected"},
            {"totals": [{"actual_cents": False}]},
            {"totals": [{"actual_cents": 2**53}]},
            {"totals": [{"actual_cents": 1.5}]},
            {"changes": [{"after": {"currency": "USD", "cents": "100"}}]},
        ):
            with pytest.raises(sqlite3.IntegrityError, match="si_reports_values"):
                clone(
                    db,
                    "si_reports",
                    first.id,
                    id=new_id(),
                    revision=2,
                    prior_revision_id=first.id,
                    snapshot_json=json.dumps(first.snapshot | payload),
                )
        for changes in (
            {"owner_id": "b", "id": new_id()},
            {"prior_revision_id": other.id, "revision": 2, "id": new_id()},
            {"prior_revision_id": first.id, "revision": 3, "id": new_id()},
            {
                "id": new_id(),
                "revision": 2,
                "prior_revision_id": first.id,
                "snapshot_json": "not-json",
            },
            {
                "id": new_id(),
                "revision": 2,
                "prior_revision_id": first.id,
                "snapshot_json": "{}",
            },
            {
                "id": new_id(),
                "revision": 2,
                "prior_revision_id": first.id,
                "algorithm_version": "other",
            },
        ):
            with pytest.raises(sqlite3.IntegrityError):
                clone(db, "si_reports", first.id, **changes)
        with pytest.raises(sqlite3.IntegrityError):
            clone(db, "si_requests", manual.request_id, owner_id="b")
        with pytest.raises(sqlite3.IntegrityError):
            clone(db, "si_runs", run.id, owner_id="b")
        for bad_result in (first.id, other.id, new_id()):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "UPDATE si_runs SET status='succeeded',report_id=? WHERE id=?",
                    (bad_result, run.id),
                )
        db.execute("DELETE FROM owners WHERE id='a'")
        assert all(
            not db.execute(f"SELECT * FROM {table}").fetchall() for table in TABLES
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def test_outbox_guard_requires_scheduled_first_revision_slot_and_consent(
    database,
):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        first = await record_slot(session)
        foreign = await record_slot(session, owner="b")
        manual = await persist(
            session, "a", prepare(previous=first.id), Manual(new_id())
        )
        data = prepare(windows=periods(Slot(DUE.date(), DUE, 1)))
        second = await persist(session, "a", data, Revision(new_id(), first.id))
    await database.dispose()
    with closing(sqlite3.connect(database.engine.url.database)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        seed_device(db)

        def enqueue(report_id, due_at=DUE):
            db.execute(
                """INSERT INTO si_outbox(
                owner_id,id,event_id,device_id,device_version,due_at,next_at,expires_at)
                VALUES('a',?,?,'device',1,?,?,'2026-09-02T12:00:00+00:00')""",
                (
                    new_id(),
                    "report/" + report_id,
                    due_at.isoformat(),
                    due_at.isoformat(),
                ),
            )

        for invalid in (manual.id, foreign.id, second.id, new_id()):
            with pytest.raises(sqlite3.IntegrityError, match="si_outbox_report"):
                enqueue(invalid)
        with pytest.raises(sqlite3.IntegrityError, match="si_outbox_report"):
            enqueue(first.id, DUE.replace(minute=1))
        db.execute(
            "UPDATE si_devices SET consent_since=?",
            (DUE.replace(microsecond=1).isoformat(),),
        )
        with pytest.raises(sqlite3.IntegrityError, match="si_outbox_consent"):
            enqueue(first.id)
        db.execute("UPDATE si_devices SET consent_since=?", (DUE.isoformat(),))
        enqueue(first.id)
        with pytest.raises(sqlite3.IntegrityError):
            enqueue(first.id)
        with pytest.raises(sqlite3.IntegrityError, match="si_outbox_identity"):
            db.execute(
                "UPDATE si_outbox SET event_id=? WHERE event_id GLOB 'report/*'",
                ("report/" + second.id,),
            )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
