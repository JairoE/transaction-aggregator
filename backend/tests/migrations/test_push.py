"""Migration and SQLite invariants with only synthetic records."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import Base, Owner
from tests.conftest import alembic_config

TABLES = ("si_devices", "si_outbox", "si_attempts")


@pytest.fixture(autouse=True)
def isolate_url(monkeypatch):
    # Alembic gives the environment priority over the supplied Config.
    monkeypatch.delenv("DATABASE_URL", raising=False)


def seed(db):
    db.execute("""
        INSERT INTO si_devices (
            owner_id,id,label,enabled,status,registration_version,vapid_version,
            registered_at,consent_since,ciphertext,nonce,key_version,key_id,fingerprint
        ) VALUES ('a','device','Phone',1,'active',1,1,'2026-01-01','2026-01-01',
                  'ciphertext','nonce',1,zeroblob(32),zeroblob(32))
    """)
    db.execute("""
        INSERT INTO si_outbox (
            owner_id,id,event_id,device_id,device_version,due_at,expires_at,next_at,
            state,attempts,claim_token,lease_until,test_fingerprint,test_key_id
        ) VALUES ('a','event','test/40195018-c431-489b-a42f-893835c0fab9',
                  'device',1,'2026-01-01','2026-01-01T00:05','2026-01-01','running',1,'claim','2026-01-01T00:02',
                  zeroblob(32),zeroblob(32))
    """)
    db.execute("""
        INSERT INTO si_attempts (owner_id,id,outbox_id,number,claim_token,started_at)
        VALUES ('a','attempt','event',1,'claim','2026-01-01')
    """)


def test_populated_upgrade_downgrade(tmp_path: Path):
    path = tmp_path / "upgrade.db"
    url = f"sqlite+pysqlite:///{path}"
    config = alembic_config(url)
    scripts = ScriptDirectory.from_config(config)
    assert len(scripts.get_heads()) == 1
    assert scripts.get_revision("0012").down_revision == "0011"
    command.upgrade(config, "0011")
    engine = create_engine(url)
    with Session(engine) as session:
        session.add(Owner(id="a", email="a@example.org", password_hash="fake"))
        session.commit()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO si_state(owner_id,id,generation) VALUES ('a','state',7)"
        )
        legacy = set(
            db.execute("""SELECT name,sql FROM sqlite_master
            WHERE tbl_name IN ('transactions','sync_jobs') AND sql IS NOT NULL""")
        )
    for target in ("0012", "0011", "0012"):
        (command.downgrade if target == "0011" else command.upgrade)(config, target)
        with Session(engine) as session:
            assert session.scalar(select(Owner.email)) == "a@example.org"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            assert legacy <= set(db.execute("SELECT name,sql FROM sqlite_master"))
            assert db.execute("SELECT generation FROM si_state").fetchone() == (7,)
            if target == "0011":
                assert not db.execute("""SELECT name FROM sqlite_master
                    WHERE name IN ('si_devices','si_attempts','si_outbox')
                    OR name GLOB 'si_push_*'""").fetchall()
            else:
                for name in TABLES:
                    assert not Base.metadata.tables[name].dialect_options["sqlite"][
                        "with_rowid"
                    ]
                    with pytest.raises(sqlite3.OperationalError, match="rowid"):
                        db.execute(f"SELECT rowid FROM {name}")
                seed(db)
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
    engine.dispose()


def test_owner_boundaries_and_immutable_history(migrated_sqlite_path):
    with closing(sqlite3.connect(migrated_sqlite_path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executemany(
            """INSERT INTO owners(id,email,password_hash,created_at,updated_at)
            VALUES (?,?,'fake','2026-01-01','2026-01-01')""",
            [("a", "a@example.org"), ("b", "b@example.org")],
        )
        seed(db)
        # A report without a durable slot now fails before the device checks.
        # Use a distinct test event so only owner or registration version is wrong.
        for owner, version in (("b", 1), ("a", 2)):
            with pytest.raises(sqlite3.IntegrityError, match="si_outbox_consent"):
                db.execute(
                    """INSERT INTO si_outbox(owner_id,id,event_id,device_id,device_version,
                          due_at,expires_at,next_at,test_fingerprint,test_key_id)
                       VALUES (?,'other','test/8c0b48b8-2ffd-4bd9-92c0-a20c8bdd40a3','device',?,
                          '2026-01-01','2026-01-01T00:05','2026-01-01',zeroblob(32),zeroblob(32))""",
                    (owner, version),
                )
        for query in (
            """INSERT INTO si_devices
                SELECT 'b',id,label,enabled,registration_version,vapid_version,ciphertext,nonce,
                key_version,key_id,fingerprint,status,registered_at,consent_since,last_accepted_at,last_failed_at
                FROM si_devices""",
            """INSERT INTO si_attempts(owner_id,id,outbox_id,number,claim_token,started_at)
               VALUES ('b','other','event',1,'claim','2026-01-01')""",
            """INSERT OR REPLACE INTO si_attempts(owner_id,id,outbox_id,number,claim_token,started_at)
               VALUES ('a','other','event',1,'another','2026-01-01')""",
            "UPDATE si_devices SET registration_version=1.5",
            "UPDATE si_devices SET enabled=0",
            "UPDATE si_devices SET ciphertext=NULL",
            "UPDATE si_outbox SET state='retry'",
            "UPDATE si_outbox SET device_version=2",
            "UPDATE si_outbox SET event_id='test/other'",
            "UPDATE si_attempts SET claim_token='another'",
            "UPDATE si_attempts SET ended_at='2025',outcome='accepted'",
            "UPDATE si_attempts SET ended_at='2027',outcome='arbitrary'",
            "UPDATE si_attempts SET ended_at='2027',outcome='accepted',status=999",
            "INSERT OR REPLACE INTO owners SELECT * FROM owners WHERE id='a'",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(query)
        db.execute(
            "UPDATE si_attempts SET ended_at='2027',outcome='accepted',status=201"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE si_attempts SET status=202")
        for table in TABLES:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"DELETE FROM {table}")
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}")
        db.execute("DELETE FROM owners WHERE id='a'")
        assert all(
            not db.execute(f"SELECT * FROM {table}").fetchall() for table in TABLES
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
