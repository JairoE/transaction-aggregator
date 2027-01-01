"""Provenance migration keeps old decisions without granting forward proof."""

import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory

from tests.conftest import alembic_config


@pytest.fixture(autouse=True)
def no_external_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)


def test_legacy_decision_round_trip_and_database_guards(tmp_path: Path) -> None:
    path = tmp_path / "provenance.db"
    config = alembic_config(f"sqlite+pysqlite:///{path}")
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_revision("0014").down_revision == "0013"
    command.upgrade(config, "0013")
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute(
            "INSERT INTO owners (id,email,password_hash,created_at,updated_at) "
            "VALUES ('owner','owner@example.org','fake',"
            "'2026-03-01T00:00:00+00:00','2026-03-01T00:00:00+00:00')"
        )
        db.execute(
            "INSERT INTO si_streams (owner_id,id,created_at) "
            "VALUES ('owner','stream','2026-03-01T00:00:00+00:00')"
        )
        db.execute(
            "INSERT INTO si_decisions "
            "(owner_id,id,stream_id,version,action,effective_date,confirmed) "
            "VALUES ('owner','old','stream',1,'confirm','2026-03-01',1)"
        )
    command.upgrade(config, "0014")
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        old = db.execute(
            "SELECT confirmed,cadence_confirmation_pending,confirmed_frequency,"
            "confirmed_currency,confirmed_anchor FROM si_decisions WHERE id='old'"
        ).fetchone()
        assert old == (1, 0, None, None, None)
        with pytest.raises(sqlite3.IntegrityError, match="provenance"):
            db.execute(
                "INSERT INTO si_decisions (owner_id,id,stream_id,version,action,"
                "effective_date,confirmed_frequency) VALUES "
                "('owner','partial','stream',2,'edit','2026-03-01','monthly')"
            )
        with pytest.raises(sqlite3.IntegrityError, match="provenance"):
            db.execute(
                "UPDATE si_decisions SET cadence_confirmation_pending=2 WHERE id='old'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="provenance"):
            db.execute(
                "UPDATE si_decisions SET confirmed_frequency='monthly',"
                "confirmed_currency='usd',confirmed_anchor='2026-03-01' "
                "WHERE id='old'"
            )
        db.execute(
            "INSERT INTO si_decisions (owner_id,id,stream_id,version,action,"
            "effective_date,confirmed,confirmed_frequency,confirmed_currency,"
            "confirmed_anchor) VALUES ('owner','new','stream',2,'confirm',"
            "'2026-03-01',1,'monthly','USD','2026-03-01')"
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        with pytest.raises(sqlite3.OperationalError, match="no such column: rowid"):
            db.execute("SELECT rowid FROM si_decisions")
    command.downgrade(config, "0013")
    with sqlite3.connect(path) as db:
        assert "confirmed_anchor" not in {
            row[1] for row in db.execute("PRAGMA table_info(si_decisions)")
        }
        assert db.execute(
            "SELECT confirmed FROM si_decisions WHERE id='old'"
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT confirmed FROM si_decisions WHERE id='new'"
        ).fetchone() == (1,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
