"""Only exact unknown legacy USD versions can receive an owner currency review."""

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models import BankConnection, CardAccount, Owner, Transaction
from app.subscriptions.models import (
    Decision,
    EvidenceVersion,
    Membership,
    Source,
    Stream,
)
from tests.conftest import alembic_config


@pytest.fixture(autouse=True)
def no_external_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)


def _insert_version(
    db: sqlite3.Connection,
    source: str,
    *,
    currency: str | None = None,
    currency_source: str = "legacy_unknown",
) -> None:
    db.execute(
        """INSERT INTO si_evidence
           (owner_id,id,source_id,valid_from,connection_id,card_id,
            institution_id,posted_date,amount_cents,currency,currency_source,
            descriptor,observed_at)
           VALUES ('a',?,?,?,?,?,'institution','2026-03-10',1200,?,?,
                   'Legacy utility','2026-03-11T00:00:00+00:00')""",
        (f"version-{source}", source, 1, "bank-a", "card-a", currency, currency_source),
    )


def test_null_legacy_fallback_upgrade_review_and_downgrade(tmp_path: Path) -> None:
    path = tmp_path / "legacy-review.db"
    config = alembic_config(f"sqlite+pysqlite:///{path}")
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["0015"]
    assert scripts.get_revision("0015").down_revision == "0014"
    command.upgrade(config, "0014")
    engine = create_engine(f"sqlite+pysqlite:///{path}")
    with Session(engine) as session:
        session.add(Owner(id="a", email="a@example.org", password_hash="fake"))
        session.add(
            BankConnection(
                id="bank-a",
                owner_id="a",
                bank_slug="example",
                institution_id="institution",
                institution_name="Example",
                plaid_environment="sandbox",
                lifecycle_status="active",
            )
        )
        session.add(
            CardAccount(
                id="card-a",
                connection_id="bank-a",
                plaid_account_id="account-a",
                name="Retired card",
                is_active=False,
            )
        )
        session.add(Stream(owner_id="a", id="stream"))
        session.flush()
        for name, currency in (
            ("null", "USD"),
            ("known", "USD"),
            ("explicit", "USD"),
            ("cad", "CAD"),
            ("after-down", "USD"),
        ):
            session.add(
                Transaction(
                    id=f"tx-{name}",
                    plaid_transaction_id=f"provider-{name}",
                    card_account_id="card-a",
                    name="Legacy utility",
                    posted_date=date(2026, 3, 10),
                    amount_cents=1200,
                    currency_code=currency,
                    pending=False,
                )
            )
        session.flush()
        for name in ("null", "known", "explicit", "cad", "after-down"):
            session.add(
                Source(
                    owner_id="a",
                    id=name,
                    connection_id="bank-a",
                    card_id="card-a",
                    provider_id=f"provider-{name}",
                )
            )
        session.flush()
        for name in ("null", "known", "explicit", "cad", "after-down"):
            session.add(
                Membership(
                    owner_id="a", stream_id="stream", source_id=name, valid_from=1
                )
            )
        session.add(
            EvidenceVersion(
                owner_id="a",
                id="version-known",
                source_id="known",
                valid_from=1,
                connection_id="bank-a",
                card_id="card-a",
                institution_id="institution",
                posted_date=date(2026, 3, 10),
                amount_cents=1200,
                currency="USD",
                currency_source="legacy_unknown",
                descriptor="Legacy utility",
                observed_at=datetime(2026, 3, 11, tzinfo=UTC),
            )
        )
        for version in (1, 2, 3):
            session.add(
                Decision(
                    owner_id="a",
                    stream_id="stream",
                    version=version,
                    action="confirm_currency",
                    effective_date=date(2026, 3, 10),
                )
            )
        session.commit()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="si_evidence_source"):
            _insert_version(db, "null")
    command.upgrade(config, "0015")
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        _insert_version(db, "null")
        with pytest.raises(sqlite3.IntegrityError):
            _insert_version(db, "explicit", currency_source="explicit")
        with pytest.raises(sqlite3.IntegrityError, match="si_evidence_source"):
            _insert_version(db, "cad")
        db.execute(
            "INSERT INTO si_currency_approvals"
            "(owner_id,id,evidence_id,decision_version,currency)"
            " VALUES ('a','approval-null','version-null',1,'USD')"
        )
        db.execute(
            "UPDATE bank_connections SET lifecycle_status='disconnected' WHERE id='bank-a'"
        )
        with pytest.raises(sqlite3.IntegrityError, match="si_currency_review"):
            db.execute(
                "INSERT INTO si_currency_approvals"
                "(owner_id,id,evidence_id,decision_version,currency)"
                " VALUES ('a','approval-known','version-known',2,'USD')"
            )
        db.execute(
            "UPDATE bank_connections SET lifecycle_status='active' WHERE id='bank-a'"
        )
        db.execute(
            "INSERT INTO si_currency_approvals"
            "(owner_id,id,evidence_id,decision_version,currency)"
            " VALUES ('a','approval-known','version-known',2,'USD')"
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    command.downgrade(config, "0014")
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="si_evidence_source"):
            _insert_version(db, "after-down")
        assert db.execute(
            "SELECT currency FROM si_evidence WHERE id='version-null'"
        ).fetchone() == (None,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    command.upgrade(config, "0015")
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    engine.dispose()
