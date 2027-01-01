"""SQLite-specific archive invariants on disposable production migrations."""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta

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
from app.reporting.models import Report, Run
from app.reporting.schedule import Slot, periods
from app.reporting.store import Manual, Prepared, Revision, materialize, persist
from tests.conftest import alembic_config
from tests.migrations.test_push import seed as seed_device
from tests.services.test_push_devices import setup_owners
from tests.services.test_report_store import DUE, prepare, record_slot
from tests.services.test_reporting_domain import snapshot as snapshot_fixture  # noqa: F401

TABLES = ("si_schedules", "si_runs", "si_requests", "si_reports")


def test_populated_0012_round_trip(tmp_path, monkeypatch):
    # Environment overrides Config. Never run this against an inherited URL.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    path = tmp_path / "archive.db"
    url = f"sqlite+pysqlite:///{path}"
    config = alembic_config(url)
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["0015"]
    assert scripts.get_revision("0015").down_revision == "0014"
    assert scripts.get_revision("0014").down_revision == "0013"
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
                              VALUES ('a','pref',1,'monthly','2026-09-01T00:00:00+00:00','2026-09-01T00:00:00+00:00')""")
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
        # SQLite string functions can stop at NUL while an event's full text
        # remains distinct from the canonical report event.
        for suffix in ("\x00extra", "extra"):
            with pytest.raises(sqlite3.IntegrityError, match="si_outbox_report"):
                enqueue(first.id + suffix)
        with pytest.raises(sqlite3.IntegrityError, match="si_outbox_identity"):
            db.execute(
                "UPDATE si_outbox SET event_id=? WHERE event_id GLOB 'report/*'",
                ("report/" + second.id,),
            )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def test_report_and_request_identifiers_reject_trailing_nul(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        scheduled = await record_slot(session)
        request = Manual(new_id())
        manual = await persist(session, "a", prepare(previous=scheduled.id), request)
    await database.dispose()
    with closing(sqlite3.connect(database.engine.url.database)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError, match="ck_si_report_uuid"):
            clone(
                db,
                "si_reports",
                manual.id,
                id=new_id() + "\x00extra",
                revision=2,
                prior_revision_id=manual.id,
            )
        with pytest.raises(sqlite3.IntegrityError, match="ck_si_report_kind"):
            clone(
                db,
                "si_reports",
                manual.id,
                id=new_id(),
                revision=1,
                prior_revision_id=None,
                logical_key="manual/" + new_id() + "\x00extra",
            )
        # Isolate the UUID CHECK on this disposable database. Earlier
        # identity and result triggers otherwise reject the altered request.
        db.execute("DROP TRIGGER si_requests_insert")
        db.execute("DROP TRIGGER si_requests_result")
        with pytest.raises(sqlite3.IntegrityError, match="ck_si_request_uuid"):
            clone(db, "si_requests", request.request_id, id=new_id() + "\x00extra")
        assert db.execute("SELECT count(*) FROM si_reports").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM si_requests").fetchone()[0] == 1
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def test_bulk_baseline_cannot_point_into_the_future(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        old = await record_slot(session, DUE.replace(month=8, day=15))
        current = await record_slot(session)
        updated = await persist(
            session,
            "a",
            prepare(windows=periods(Slot(old.slot_date, old.generated_at, 1))),
            Revision(new_id(), old.id),
        )
    await database.dispose()
    with closing(sqlite3.connect(database.engine.url.database)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        revision = dict(
            id=new_id(),
            revision=2,
            prior_revision_id=current.id,
            previous_report_id=updated.id,
            snapshot_json=json.dumps(
                current.snapshot | {"previous_report_id": updated.id}
            ),
        )
        with pytest.raises(sqlite3.IntegrityError, match="si_reports_baseline"):
            clone(db, "si_reports", current.id, **revision)
        clone(
            db,
            "si_reports",
            current.id,
            **revision,
            generated_at=updated.generated_at.isoformat(),
        )


async def test_bulk_timestamps_use_utc_wire_formats(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        first = await record_slot(session)
    await database.dispose()
    with closing(sqlite3.connect(database.engine.url.database)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        revision = dict(id=new_id(), revision=2, prior_revision_id=first.id)
        for stamp in (
            "2026-09-01 12:01:00+00:00",
            "2026-09-01T12:01:00Z",
            "2026-09-01T12:01:00+01:00",
            "2026-09-01T12:01:00.000000+00:00",
            "2026-09-01T12:01:00.1+00:00",
            "2026-09-01T24:00:00+00:00",
            "2026-09-31T12:00:00+00:00",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="si_reports_time_insert"):
                clone(db, "si_reports", first.id, **revision, generated_at=stamp)
        with pytest.raises(sqlite3.IntegrityError, match="si_reports_time_insert"):
            clone(
                db,
                "si_reports",
                first.id,
                **revision,
                knowledge_at="2026-09-01 12:00:00+00:00",
            )
        with pytest.raises(sqlite3.IntegrityError, match="si_schedules_time_update"):
            db.execute("UPDATE si_schedules SET effective_until='2026-09-02'")
        with pytest.raises(sqlite3.IntegrityError, match="si_runs_time_insert"):
            db.execute("""INSERT INTO si_runs(owner_id,id,schedule_version,local_date,due_at)
                          VALUES ('a','bad',1,'2026-09-15','2026-09-15 12:00:00+00:00')""")
        clone(
            db,
            "si_reports",
            first.id,
            **revision,
            generated_at=DUE.replace(microsecond=1).isoformat(),
        )
        with pytest.raises(sqlite3.IntegrityError, match="si_reports_prior"):
            clone(
                db,
                "si_reports",
                first.id,
                id=new_id(),
                revision=3,
                prior_revision_id=revision["id"],
            )


async def test_bulk_snapshot_structure_and_privacy(database, snapshot_fixture):  # noqa: F811
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        first = await record_slot(session)
    await database.dispose()
    rich = snapshot_fixture.to_json_dict()
    item = rich["items"][0]
    item["reasons"][0]["facts"]["amounts"] = [
        None,
        False,
        "label",
        {"currency": "USD", "cents": -10},
    ]
    item["history"][0]["mask"] = "0042"
    payload = first.snapshot | {
        k: rich[k]
        for k in (
            "totals",
            "sources",
            "items",
            "renewals",
            "upcoming_count",
            "changes",
        )
    }
    encoded = json.dumps(payload)
    with closing(sqlite3.connect(database.engine.url.database)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")

        def insert(value):
            clone(
                db,
                "si_reports",
                first.id,
                id=new_id(),
                revision=2,
                prior_revision_id=first.id,
                snapshot_json=value,
            )

        def reject(value):
            with pytest.raises(sqlite3.IntegrityError, match="si_reports_values"):
                insert(value)
            restored = Report(
                owner_id="a",
                generation=0,
                decision_version=0,
                generated_at=DUE,
                snapshot_json=value,
            )
            with pytest.raises(ValueError, match="Invalid stored report snapshot"):
                _ = restored.snapshot

        for before, after in (
            ('"start": "2026-08-01"', '"start": "2026-08-01", "start": "2020-01-01"'),
            ('"count":', '"count": 99, "cou\\u006et":'),
            ('"mask": "0042"', '"mask": "0042", "mask": "1234567890123456"'),
        ):
            bad = encoded.replace(before, after, 1)
            assert bad != encoded
            reject(bad)

        def reject_payload(invalid):
            reject(json.dumps(invalid))
            with pytest.raises(ValueError):
                Prepared("a", invalid, (0, 0), DUE)

        for patch in (
            {"mask": "0000000000000000", "expected": 23, "descriptor": "synthetic"},
            item | {"descriptor": "synthetic"},
            item | {"mask": "１２３４"},
            item | {"mask": "1234\x00more"},
            item | {"expected": 23},
            item | {"name": "1234-5678-9012-3456"},
            item | {"institution": "１１１１ ٢٢٢٢ 3333 ⁴⁴⁴⁵"},
            item | {"reasons": [{"code": "test", "facts": {"descriptor": "raw"}}]},
            item | {"reasons": [{"code": "test", "facts": {"mask": "12345"}}]},
            item | {"expected": {"currency": "USD", "cents": 0}},
            item | {"monthly": {"currency": "EUR", "cents": 50}},
            item | {"expected": {"currency": "ABC", "cents": 50}},
            item | {"included": 1},
            item | {"history": [item["history"][0] | {"mask": 1234}]},
            item | {"history": [item["history"][0] | {"card": "1234 5678 9012 3456"}]},
            item | {"last": item["last"] | {"descriptor": "synthetic"}},
            item
            | {"reasons": [{"code": "test", "facts": {"x": [{"descriptor": "raw"}]}}]},
        ):
            reject_payload(payload | {"items": [patch]})
        change = payload["changes"][0] | {"kind": "card_change"}
        for digits in (
            "0000 0000 0000 0000",
            "１１１１_٢٢٢٢\u200b3333·⁴",
            "①②③④⑤⑥⑦⑧⑨⑩⑪",
        ):
            for key in ("before", "after"):
                reject_payload(payload | {"changes": [change | {key: digits}]})
            reject_payload(payload | {"warnings": [digits]})
            for facts in (
                {"before": digits},
                {"values": [False, digits]},
                {digits: "label"},
            ):
                reason = {"code": "test", "facts": facts}
                reject_payload(payload | {"items": [item | {"reasons": [reason]}]})
        for stamp in (
            "invalid-clock-value",
            "2026-02-29T00:00:00Z",
            "2026-09-01T12:00:00+00:00",
            "2026-09-01T12:00:00.010Z",
            "2026-09-01T24:00:00Z",
        ):
            source = payload["sources"][0] | {"cache_as_of": stamp}
            reject_payload(payload | {"sources": [source]})

        # JSON encodes each literal backslash as a pair, then adds one more
        # backslash for an actual NUL. Exercise odd runs of one, three and five.
        reject(encoded + "\0")
        for prefix in ("", "\\", "\\\\"):
            value = "Plan " + prefix + "\0tail"
            reject_payload(payload | {"changes": [change | {"before": value}]})
            reject_payload(payload | {"items": [item | {"stream_id": value}]})
            for facts in ({value: "label"}, {"label": value}):
                reason = {"code": "test", "facts": facts}
                reject_payload(payload | {"items": [item | {"reasons": [reason]}]})

        # These printable spellings encode as even runs of two, four and six.
        literals = ["Plan " + "\\" * count + "u0000" for count in (1, 2, 3)]
        reason = {"code": "test", "facts": {value: value for value in literals}}
        payload["items"] = [item | {"reasons": [*item["reasons"], reason]}]
        payload["changes"] = [change | {"before": value} for value in literals]
        encoded = json.dumps(payload)
        assert Prepared("a", payload, (0, 0), DUE).data.to_json_dict() == payload
        insert(encoded)
        assert (
            db.execute(
                "SELECT snapshot_json FROM si_reports WHERE revision=2"
            ).fetchone()[0]
            == encoded
        )


async def test_bulk_versions_match_prepared_nonblank_rule(database):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        first = await record_slot(session)
    await database.dispose()
    with closing(sqlite3.connect(database.engine.url.database)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")

        def insert(versions):
            clone(
                db,
                "si_reports",
                first.id,
                id=new_id(),
                revision=2,
                prior_revision_id=first.id,
                snapshot_json=json.dumps(first.snapshot | versions),
                **versions,
            )

        for field in ("algorithm_version", "config_version"):
            for blank in ("", "   ", "\t\r\n", "\x1c\u00a0\u2003\u3000"):
                versions = {field: blank}
                with pytest.raises(ValueError):
                    Prepared("a", first.snapshot | versions, (0, 0), DUE)
                with pytest.raises(sqlite3.IntegrityError):
                    insert(versions)

        versions = {"algorithm_version": " \tv3\u2003 ", "config_version": "v4"}
        prepared = Prepared("a", first.snapshot | versions, (0, 0), DUE)
        insert(versions)
        row = db.execute(
            "SELECT algorithm_version, config_version FROM si_reports WHERE revision=2"
        ).fetchone()
        assert tuple(row) == (
            prepared.data.algorithm_version,
            prepared.data.config_version,
        )


async def test_report_events_retired_across_archive_migrations(database, monkeypatch):
    await setup_owners(database)
    async with database.session_factory.begin() as session:
        reports = [
            await record_slot(session, due)
            for due in (
                DUE.replace(month=8),
                DUE.replace(month=8, day=15),
                DUE,
                DUE.replace(day=15),
            )
        ]
    path = database.engine.url.database
    await database.dispose()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    config = alembic_config(f"sqlite+pysqlite:///{path}")

    def enqueue(db, row_id, report_id, due, state):
        running = state == "running"
        db.execute(
            """INSERT INTO si_outbox(owner_id,id,event_id,device_id,device_version,
            due_at,next_at,expires_at,state,attempts,claim_token,lease_until,sending_at)
            VALUES('a',?,?,'device',1,?,?,?,?,?,?,?,?)""",
            (
                row_id,
                "report/" + report_id,
                due.isoformat(),
                due.isoformat(),
                (due + timedelta(days=1)).isoformat(),
                state,
                int(state != "queued"),
                "sending" if running else None,
                (due + timedelta(seconds=120)).isoformat() if running else None,
                due.isoformat() if running else None,
            ),
        )

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        seed_device(db)
        for report, state in zip(
            reports, ("queued", "retry", "running", "accepted"), strict=True
        ):
            enqueue(db, state, report.id, report.generated_at, state)
        db.execute("""INSERT INTO si_attempts(owner_id,id,outbox_id,number,claim_token,
            started_at,ended_at,outcome,status) VALUES
            ('a','send','running',1,'sending','2026-09-01',NULL,NULL,NULL),
            ('a','sent','accepted',1,'past','2026-09-15','2026-09-15','accepted',201)""")
    expected = {
        "queued": "suppressed",
        "retry": "suppressed",
        "running": "unknown",
        "accepted": "accepted",
        "event": "running",
    }
    for target in ("0012", "0013"):
        (command.downgrade if target == "0012" else command.upgrade)(config, target)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            assert dict(db.execute("SELECT id,state FROM si_outbox")) == expected
            assert set(db.execute("SELECT id,outcome,status FROM si_attempts")) == {
                ("send", "unknown", None),
                ("sent", "accepted", 201),
                ("attempt", None, None),
            }
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            if target == "0012":
                enqueue(db, "legacy", new_id(), DUE, "queued")
                expected["legacy"] = "suppressed"
            else:
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute("UPDATE si_outbox SET state='queued' WHERE id='legacy'")
