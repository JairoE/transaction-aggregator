"""reports

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-27 23:11:22.001470
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from itertools import groupby
from unicodedata import normalize

import sqlalchemy as sa
from alembic import op

import app.models

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _retire_report_events() -> None:
    # No report survives crossing the 0012 boundary. A send already
    # started has an unknown result. Never retry it or change closed attempts.
    op.execute("""
        UPDATE si_attempts AS a
        SET ended_at = max(a.started_at, strftime('%Y-%m-%dT%H:%M:%S+00:00','now')),
            outcome = CASE WHEN o.sending_at IS NULL THEN 'suppressed' ELSE 'unknown' END
        FROM si_outbox AS o
        WHERE a.owner_id = o.owner_id AND a.outbox_id = o.id
          AND a.ended_at IS NULL AND o.event_id GLOB 'report/*'
          AND o.state IN ('queued','retry','running')
    """)
    op.execute("""
        UPDATE si_outbox
        SET state = CASE WHEN sending_at IS NULL THEN 'suppressed' ELSE 'unknown' END,
            sending_at = NULL, claim_token = NULL, lease_until = NULL
        WHERE event_id GLOB 'report/*' AND state IN ('queued','retry','running')
    """)


def upgrade() -> None:
    _retire_report_events()
    op.create_table(
        "si_reports",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("logical_key", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("prior_revision_id", sa.String(length=36), nullable=True),
        sa.Column("previous_report_id", sa.String(length=36), nullable=True),
        sa.Column("slot_date", sa.Date(), nullable=True),
        sa.Column("generated_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("knowledge_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("as_of", sa.Date(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("comparison_start", sa.Date(), nullable=False),
        sa.Column("comparison_end", sa.Date(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("algorithm_version", sa.String(), nullable=False),
        sa.Column("config_version", sa.String(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("decision_version", sa.Integer(), nullable=False),
        sa.Column("snapshot_json", sa.String(), nullable=False),
        sa.CheckConstraint(
            "(kind = 'scheduled' AND slot_date IS NOT NULL AND slot_date = period_end AND "
            "logical_key = 'scheduled/' || slot_date) OR (kind = 'manual' AND slot_date IS NULL "
            "AND instr(logical_key,char(0)) = 0 AND substr(logical_key,1,7) = 'manual/' AND length(substr(logical_key,8)) = 36 AND "
            "substr(logical_key,8) GLOB '????????-????-????-????-????????????' AND "
            "length(replace(substr(logical_key,8),'-','')) = 32 AND substr(logical_key,8) NOT "
            "GLOB '*[^0-9a-f-]*')",
            name="ck_si_report_kind",
        ),
        sa.CheckConstraint(
            "CASE WHEN json_valid(snapshot_json) THEN json_type(snapshot_json) IS 'object' AND "
            "json_extract(snapshot_json,'$.period.start') IS period_start AND "
            "json_extract(snapshot_json,'$.period.end_exclusive') IS period_end AND "
            "json_extract(snapshot_json,'$.comparison.start') IS comparison_start AND "
            "json_extract(snapshot_json,'$.comparison.end_exclusive') IS comparison_end AND "
            "json_extract(snapshot_json,'$.knowledge_at') IS replace(knowledge_at,'+00:00','Z') "
            "AND json_type(snapshot_json,'$.previous_report_id') IS NOT NULL AND "
            "json_extract(snapshot_json,'$.schema_version') IS schema_version AND "
            "json_extract(snapshot_json,'$.algorithm_version') IS algorithm_version AND "
            "json_extract(snapshot_json,'$.config_version') IS config_version AND "
            "json_extract(snapshot_json,'$.generation') IS generation AND "
            "json_extract(snapshot_json,'$.decision_version') IS decision_version AND "
            "json_extract(snapshot_json,'$.as_of') IS as_of AND "
            "json_extract(snapshot_json,'$.previous_report_id') IS previous_report_id AND "
            "json_type(snapshot_json,'$.totals') IS 'array' AND "
            "json_type(snapshot_json,'$.changes') IS 'array' AND "
            "json_type(snapshot_json,'$.renewals') IS 'array' AND "
            "json_type(snapshot_json,'$.items') IS 'array' AND "
            "json_type(snapshot_json,'$.sources') IS 'array' AND "
            "json_type(snapshot_json,'$.warnings') IS 'array' AND "
            "json_type(snapshot_json,'$.active_count') IS 'integer' AND "
            "json_extract(snapshot_json,'$.active_count') BETWEEN 0 AND 9007199254740991 AND "
            "json_type(snapshot_json,'$.confirmed_count') IS 'integer' AND "
            "json_extract(snapshot_json,'$.confirmed_count') BETWEEN 0 AND 9007199254740991 AND "
            "json_type(snapshot_json,'$.candidate_count') IS 'integer' AND "
            "json_extract(snapshot_json,'$.candidate_count') BETWEEN 0 AND 9007199254740991 AND "
            "json_type(snapshot_json,'$.upcoming_count') IS 'integer' AND "
            "json_extract(snapshot_json,'$.upcoming_count') BETWEEN 0 AND 9007199254740991 AND "
            "json_type(snapshot_json,'$.generation') IS 'integer' AND "
            "json_extract(snapshot_json,'$.generation') BETWEEN 0 AND 9007199254740991 AND "
            "json_type(snapshot_json,'$.decision_version') IS 'integer' AND "
            "json_extract(snapshot_json,'$.decision_version') BETWEEN 0 AND 9007199254740991 AND "
            "json_type(snapshot_json,'$.schema_version') IS 'integer' AND "
            "json_extract(snapshot_json,'$.schema_version') BETWEEN 0 AND 9007199254740991 AND "
            "json_extract(snapshot_json,'$.upcoming_count') IS "
            "json_array_length(snapshot_json,'$.renewals') AND "
            "coalesce(json_type(snapshot_json,'$.partial') IN ('true','false'),0) ELSE 0 END",
            name="ck_si_report_snapshot",
        ),
        sa.CheckConstraint(
            "instr(id,char(0)) = 0 AND length(id) = 36 AND id GLOB '????????-????-????-????-????????????' AND "
            "length(replace(id,'-','')) = 32 AND id NOT GLOB '*[^0-9a-f-]*'",
            name="ck_si_report_uuid",
        ),
        sa.CheckConstraint(
            "period_start < period_end AND comparison_start < comparison_end AND comparison_end "
            "<= period_start AND date(as_of, '+1 day') IS period_end AND knowledge_at <= "
            "generated_at",
            name="ck_si_report_window",
        ),
        sa.CheckConstraint(
            "typeof(generation) = 'integer' AND generation >= 0 AND typeof(decision_version) = "
            "'integer' AND decision_version >= 0 AND schema_version = 1 AND "
            "length(algorithm_version) > 0 AND length(config_version) > 0",
            name="ck_si_report_versions",
        ),
        sa.CheckConstraint(
            "typeof(revision) = 'integer' AND revision >= 1 AND (revision = 1) = "
            "(prior_revision_id IS NULL)",
            name="ck_si_report_revision",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "previous_report_id"],
            ["si_reports.owner_id", "si_reports.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "prior_revision_id"],
            ["si_reports.owner_id", "si_reports.id"],
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint(
            "owner_id", "logical_key", "revision", name="ux_si_revision"
        ),
        sqlite_with_rowid=False,
    )
    with op.batch_alter_table("si_reports", schema=None) as batch_op:
        batch_op.create_index(
            "ix_si_archive", ["owner_id", "generated_at", "id"], unique=False
        )
        batch_op.create_index(
            "ix_si_baseline", ["owner_id", "slot_date", "revision"], unique=False
        )

    op.create_table(
        "si_schedules",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(), nullable=False),
        sa.Column("effective_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("effective_until", app.models.UtcDateTime(length=32), nullable=True),
        sa.Column("scanned_through", app.models.UtcDateTime(length=32), nullable=False),
        sa.CheckConstraint(
            "mode IN ('monthly','twice_monthly')", name="ck_si_schedule_mode"
        ),
        sa.CheckConstraint(
            "typeof(version) = 'integer' AND version > 0", name="ck_si_schedule_version"
        ),
        sa.CheckConstraint(
            "scanned_through >= effective_at AND (effective_until IS NULL OR effective_until >= scanned_through)",
            name="ck_si_schedule_interval",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint("owner_id", "version", name="ux_si_schedule_version"),
        sqlite_with_rowid=False,
    )
    with op.batch_alter_table("si_schedules", schema=None) as batch_op:
        batch_op.create_index(
            "ux_si_schedule_open",
            ["owner_id"],
            unique=True,
            sqlite_where=sa.text("effective_until IS NULL"),
        )

    op.create_table(
        "si_requests",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("digest", sa.LargeBinary(), nullable=False),
        sa.Column("report_id", sa.String(length=36), nullable=False),
        sa.CheckConstraint(
            "instr(id,char(0)) = 0 AND length(id) = 36 AND id GLOB '????????-????-????-????-????????????' AND "
            "length(replace(id,'-','')) = 32 AND id NOT GLOB '*[^0-9a-f-]*'",
            name="ck_si_request_uuid",
        ),
        sa.CheckConstraint(
            "typeof(digest) = 'blob' AND length(digest) = 32",
            name="ck_si_request_digest",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "report_id"],
            ["si_reports.owner_id", "si_reports.id"],
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint("owner_id", "report_id", name="ux_si_request_result"),
        sqlite_with_rowid=False,
    )
    op.create_table(
        "si_runs",
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("schedule_version", sa.Integer(), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("due_at", app.models.UtcDateTime(length=32), nullable=False),
        sa.Column("status", sa.String(), server_default="queued", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claim_token", sa.String(), nullable=True),
        sa.Column("lease_until", app.models.UtcDateTime(length=32), nullable=True),
        sa.Column("retry_at", app.models.UtcDateTime(length=32), nullable=True),
        sa.Column("failure_code", sa.String(), nullable=True),
        sa.Column("report_id", sa.String(length=36), nullable=True),
        sa.CheckConstraint(
            "(status = 'running') = (claim_token IS NOT NULL) AND (status = 'running') = "
            "(lease_until IS NOT NULL) AND (status = 'retry') = (retry_at IS NOT NULL) AND "
            "(status = 'succeeded') = (report_id IS NOT NULL) AND (status = 'failed') = "
            "(failure_code IS NOT NULL)",
            name="ck_si_run_execution",
        ),
        sa.CheckConstraint(
            "date(local_date) IS local_date AND substr(local_date,9) IN ('01','15') AND "
            "substr(due_at,1,10) = local_date",
            name="ck_si_run_date",
        ),
        sa.CheckConstraint(
            "length(failure_code) BETWEEN 1 AND 64 AND failure_code NOT GLOB '*[^a-z0-9_]*'",
            name="ck_si_run_failure",
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','retry','succeeded','failed')",
            name="ck_si_run_status",
        ),
        sa.CheckConstraint(
            "typeof(attempts) = 'integer' AND attempts BETWEEN 0 AND 6 AND (status != 'retry' OR "
            "attempts BETWEEN 1 AND 5) AND (status != 'running' OR attempts >= 1)",
            name="ck_si_run_attempts",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "report_id"],
            ["si_reports.owner_id", "si_reports.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "schedule_version"],
            ["si_schedules.owner_id", "si_schedules.version"],
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("owner_id", "id"),
        sa.UniqueConstraint("owner_id", "local_date", name="ux_si_run_slot"),
        sqlite_with_rowid=False,
    )
    with op.batch_alter_table("si_runs", schema=None) as batch_op:
        batch_op.create_index(
            "ix_si_run_ready", ["owner_id", "status", "due_at"], unique=False
        )

    _protect_history()
    _protect_links()
    _protect_times()


def _reject(name: str, event: str, condition: str) -> None:
    op.execute(f"""
        CREATE TRIGGER si_{name} BEFORE {event}
        WHEN {condition}
        BEGIN SELECT RAISE(ABORT, 'si_{name}'); END
    """)


def _protect_history() -> None:
    # REPLACE can bypass DELETE triggers. Cover every unique key including
    # the legacy owners rowid and email. Child tables are WITHOUT ROWID.
    for event in ("INSERT", "UPDATE"):
        skip = "AND p.rowid != OLD.rowid" if event == "UPDATE" else ""
        _reject(
            f"report_owner_{event}",
            f"{event} ON owners",
            f"""EXISTS (SELECT 1 FROM owners p WHERE
                (p.rowid = NEW.rowid OR p.id = NEW.id OR p.email = NEW.email)
                {skip} AND (EXISTS (SELECT 1 FROM si_schedules WHERE owner_id = p.id)
                  OR EXISTS (SELECT 1 FROM si_reports WHERE owner_id = p.id)))""",
        )
    for table, alternate in (
        ("reports", "logical_key = NEW.logical_key AND revision = NEW.revision"),
        ("requests", "report_id = NEW.report_id"),
        ("runs", "local_date = NEW.local_date"),
        (
            "schedules",
            """version = NEW.version OR
            (effective_until IS NULL AND NEW.effective_until IS NULL)""",
        ),
    ):
        _reject(
            f"{table}_insert",
            f"INSERT ON si_{table}",
            f"""EXISTS (SELECT 1 FROM si_{table}
                WHERE owner_id = NEW.owner_id AND (id = NEW.id OR ({alternate})))""",
        )
        _reject(
            f"{table}_retain",
            f"DELETE ON si_{table}",
            "EXISTS (SELECT 1 FROM owners WHERE id = OLD.owner_id)",
        )
    for table in ("reports", "requests"):
        _reject(f"{table}_immutable", f"UPDATE ON si_{table}", "1")
    _reject(
        "runs_identity",
        "UPDATE OF id,owner_id,local_date,due_at,schedule_version ON si_runs",
        "1",
    )
    _reject("runs_complete", "UPDATE ON si_runs", "OLD.status = 'succeeded'")
    _reject(
        "schedules_identity",
        "UPDATE OF id,owner_id,version,mode,effective_at ON si_schedules",
        "1",
    )
    _reject(
        "schedules_open",
        "INSERT ON si_schedules",
        """NEW.scanned_through != NEW.effective_at OR NEW.effective_until IS NOT NULL OR
            (NEW.version > 1 AND NOT EXISTS (SELECT 1 FROM si_schedules
                WHERE owner_id = NEW.owner_id AND version = NEW.version - 1
                AND effective_until = NEW.effective_at))""",
    )
    _reject(
        "schedules_progress",
        "UPDATE ON si_schedules",
        """OLD.effective_until IS NOT NULL OR NEW.scanned_through < OLD.scanned_through OR
            (NEW.scanned_through > OLD.scanned_through AND NOT EXISTS (
                SELECT 1 FROM si_runs WHERE owner_id = NEW.owner_id
                AND schedule_version = NEW.version AND due_at = NEW.scanned_through))""",
    )


def _utc(value: str, suffix: str) -> str:
    # datetime.isoformat() omits zero microseconds and pads all others to
    # six digits. Only parse whole seconds to avoid SQLite millisecond rounding.
    base = f"substr({value},1,19)"
    tail = f"substr({value},20)"
    return f"""(typeof({value}) = 'text' AND instr({value}, char(0)) = 0
        AND substr({value},1,4) BETWEEN '0001' AND '9999'
        AND strftime('%Y-%m-%dT%H:%M:%S', {base}, '+0 seconds') IS {base}
        AND ({tail} = '{suffix}' OR
            ({tail} GLOB '.{"[0-9]" * 6}{suffix}' AND {tail} != '.000000{suffix}')))"""


def _protect_times() -> None:
    # All comparisons in the archive, schedule and run fences use text order.
    for table, columns in (
        ("reports", ("generated_at", "knowledge_at")),
        ("schedules", ("effective_at", "scanned_through", "effective_until")),
        ("runs", ("due_at", "lease_until", "retry_at")),
    ):
        invalid = " OR ".join(
            f"(NEW.{col} IS NOT NULL AND NOT {_utc('NEW.' + col, '+00:00')})"
            for col in columns
        )
        _reject(f"{table}_time_insert", f"INSERT ON si_{table}", invalid)
        if table != "reports":
            _reject(f"{table}_time_update", f"UPDATE ON si_{table}", invalid)


# Freeze the v1 wire schema here. A leading ? allows explicit null, * means
# an array, and only reason facts have arbitrary field names. Keep this
# independent of future changes to the application dataclasses and of Python
# SQL functions, which are unavailable to plain SQLite writers.
_RECORDS = {
    "snapshot": """
        schema_version:int algorithm_version:label config_version:label as_of:date
        knowledge_at:utc generation:int decision_version:int period:period
        comparison:period previous_report_id:?text active_count:int confirmed_count:int
        candidate_count:int upcoming_count:int totals:*total renewals:*renewal
        changes:*change items:*item sources:*source warnings:*label partial:bool
    """,
    "period": "start:date end_exclusive:date",
    "money": "currency:currency cents:int",
    "total": """
        currency:currency actual_cents:?int prior_actual_cents:?int delta_cents:?int
        monthly_cents:?count annual_cents:?count upcoming_cents:?count
    """,
    "renewal": "stream_id:text date:date amount:money",
    "change": "kind:label stream_id:text related_id:?text before:atom after:atom",
    "item": """
        stream_id:text version:count name:label merchant:?label institution:?label
        mask:?mask kind:kind frequency:?frequency confidence:confidence decision:label
        lifecycle:lifecycle included:bool last:?charge previous:?charge expected:?money
        next_date:?date monthly:?money annual:?money reasons:*reason history:*history
        duplicate_ids:*text
    """,
    "charge": "date:date amount:money",
    "history": "date:date amount:money role:role institution:?label card:?label mask:?mask",
    "reason": "code:label facts:facts",
    "source": """
        connection_id:text institution:label cache_as_of:?utc state:state action:action
        warnings:*label earliest_posted_date:?date latest_posted_date:?date
    """,
}


_CURRENCIES = """
    AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BMD BND BOB BRL
    BSD BTN BWP BYN BZD CAD CDF CHF CNY COP CRC CUP CVE CZK DKK DOP
    DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GTQ GYD HKD HNL
    HTG HUF IDR ILS INR IRR JMD KES KGS KHR KPW KYD KZT LAK LBP LKR
    LRD LSL MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN
    NAD NGN NIO NOK NPR NZD PAB PEN PGK PHP PKR PLN QAR RON RSD RUB
    SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB
    TJS TMT TOP TRY TTD TWD TZS UAH USD UYU UZS VED VES WST XCD XCG
    YER ZAR ZMW ZWG
    """.split()


def _label_class(char: str) -> str:
    """Reduce NFKC to digits, word boundaries and ignored separators."""
    folded = normalize("NFKC", char)
    if len(folded) == 1:
        return "d" if folded.isdecimal() else "w" if folded.isalnum() else ""
    # Compatibility characters can expand to multiple digits or include
    # a letter (e.g. ⑳ -> 20, ㋋ -> 12月, ㎡ -> m2).
    pattern = "".join("d" if c.isdecimal() else "w" for c in folded if c.isalnum())
    return re.sub("w+", "w", pattern)


def _digit_run() -> str:
    # Stock SQLite has no Unicode normalization or regex. Compile the Python
    # 3.12 (Unicode 15) alphanumerics into compact GLOB ranges once at upgrade.
    ranges: dict[str, str] = defaultdict(str)
    for kind, chars in groupby(map(chr, range(0x323B0)), _label_class):
        if kind:
            group = "".join(chars)
            ranges[kind] += group if len(group) < 3 else group[0] + "-" + group[-1]
    return f"""CASE
        WHEN ch GLOB '[{ranges["d"]}]' THEN digits + 1
        WHEN ch GLOB '[{ranges["dd"]}]' THEN digits + 2
        WHEN ch GLOB '[{ranges["ddd"]}]' THEN digits + 3
        WHEN ch GLOB '[{ranges["wd"]}]' THEN 1
        WHEN ch GLOB '[{ranges["dw"]}]' THEN CASE WHEN digits >= 12 THEN 13 ELSE 0 END
        WHEN ch GLOB '[{ranges["ddw"]}]' THEN CASE WHEN digits >= 11 THEN 13 ELSE 0 END
        WHEN ch GLOB '[{ranges["w"]}]' THEN 0
        ELSE digits END"""


def _protect_snapshot() -> None:
    currencies = ",".join(f"'{code}'" for code in _CURRENCIES)
    # Match Python str.strip() for v1 versions. SQLite trim defaults to ASCII space.
    whitespace = (
        "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,"
        "8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)"
    )
    fields = ",".join(
        f"('{record}','{key}','{kind}')"
        for record, spec in _RECORDS.items()
        for key, kind in (field.split(":") for field in spec.split())
    )
    # Compare decoded keys per parent, including escaped spellings. Validate
    # every child against its parent type, never by matching user-controlled
    # JSON paths. A fact can be an atom or a flat array of atoms. The only
    # object-valued atom is Money.
    # Strip escaped backslash pairs before looking for a NUL escape. Some
    # SQLite versions truncate decoded JSON strings at NUL, including keys.
    _reject(
        "reports_values",
        "INSERT ON si_reports",
        rf"""CASE WHEN typeof(NEW.snapshot_json) = 'text' AND json_valid(NEW.snapshot_json) THEN
            instr(NEW.snapshot_json, char(0))
            OR instr(replace(NEW.snapshot_json, '\\', ''), '\u0000')
            OR trim(NEW.algorithm_version, {whitespace}) = ''
            OR trim(NEW.config_version, {whitespace}) = ''
            OR EXISTS (SELECT 1 FROM json_tree(NEW.snapshot_json)
                GROUP BY parent, key HAVING count(*) > 1)
            OR json_extract(NEW.snapshot_json,'$.confirmed_count') > json_extract(NEW.snapshot_json,'$.active_count')
            OR EXISTS (SELECT 1 FROM json_each(NEW.snapshot_json,'$.totals') WHERE type = 'object'
                GROUP BY json_extract(value,'$.currency') HAVING count(*) > 1)
            OR EXISTS (
                WITH RECURSIVE fields(record, name, field_type) AS (VALUES {fields}),
                nodes(kind, t, v) AS (
                    SELECT 'snapshot', json_type(NEW.snapshot_json), NEW.snapshot_json
                    UNION ALL
                    SELECT CASE
                        WHEN n.kind = 'facts' AND j.key IN ('descriptor','card_number','access_token') THEN NULL
                        WHEN n.kind = 'facts' AND j.key = 'mask' AND j.type != 'null' THEN 'mask'
                        WHEN n.kind = 'facts' AND j.type = 'array' THEN '*atom'
                        WHEN n.kind = 'facts' THEN 'atom'
                        WHEN n.kind LIKE '*%' THEN substr(n.kind,2)
                        WHEN j.type = 'null' AND f.field_type LIKE '?%' THEN 'null'
                        ELSE ltrim(f.field_type, '?') END, j.type, j.value
                    FROM nodes n
                    JOIN json_each(CASE WHEN n.t IN ('object','array') THEN n.v ELSE '[]' END) j
                    LEFT JOIN fields f ON f.record = CASE WHEN n.kind = 'atom' THEN 'money' ELSE n.kind END
                        AND f.name = j.key
                ),
                labels(v) AS (
                    SELECT v FROM nodes WHERE t = 'text' AND kind IN ('label','atom')
                    UNION ALL
                    SELECT j.key FROM nodes n JOIN json_each(
                        CASE WHEN n.kind = 'facts' AND n.t = 'object' THEN n.v ELSE '{{}}' END
                    ) j
                ),
                runs(v, pos, ch, digits) AS (
                    -- One character expands to at most three decimal digits.
                    SELECT v, 1, substr(v,1,1), 0 FROM labels WHERE length(v) >= 5
                    UNION ALL
                    SELECT v, pos+1, substr(v,pos+1,1), {_digit_run()}
                    FROM runs WHERE ch != '' AND digits < 13
                )
                SELECT 1 FROM nodes WHERE
                    (t = 'integer' AND v NOT BETWEEN -9007199254740991 AND 9007199254740991)
                    OR CASE WHEN t = 'object' THEN CASE kind
                        WHEN 'renewal' THEN json_extract(v,'$.amount.cents') <= 0
                        WHEN 'history' THEN CASE json_extract(v,'$.role')
                            WHEN 'purchase' THEN json_extract(v,'$.amount.cents') <= 0
                            WHEN 'refund' THEN json_extract(v,'$.amount.cents') >= 0 END
                        WHEN 'item' THEN json_extract(v,'$.expected.cents') <= 0
                            OR json_extract(v,'$.monthly.cents') < 0 OR json_extract(v,'$.annual.cents') < 0
                            OR json_extract(v,'$.expected.currency') != json_extract(v,'$.monthly.currency')
                            OR json_extract(v,'$.expected.currency') != json_extract(v,'$.annual.currency')
                            OR json_extract(v,'$.monthly.currency') != json_extract(v,'$.annual.currency')
                    END END
                    OR NOT coalesce(CASE
                        WHEN kind IS NULL THEN 0
                        WHEN kind LIKE '*%' THEN t = 'array'
                        WHEN kind = 'facts' THEN t = 'object'
                        WHEN kind = 'atom' AND t != 'object' THEN t IN ('null','text','integer','true','false')
                        WHEN kind = 'null' THEN t = 'null'
                        WHEN kind = 'bool' THEN t IN ('true','false')
                        WHEN kind = 'int' THEN t = 'integer'
                        WHEN kind = 'count' THEN t = 'integer' AND v >= 0
                        WHEN kind IN ('text','label') THEN t = 'text'
                        WHEN kind = 'utc' THEN t = 'text' AND {_utc("v", "Z")}
                        WHEN kind = 'date' THEN t = 'text' AND length(v) = 10
                            AND substr(v,1,4) != '0000' AND date(v,'+0 days') = v
                        WHEN kind = 'mask' THEN t = 'text' AND v GLOB '[0-9][0-9][0-9][0-9]'
                        WHEN kind = 'currency' THEN v IN ({currencies})
                        WHEN kind = 'role' THEN v IN ('purchase','refund')
                        WHEN kind = 'kind' THEN v IN ('subscription','bill','installment','habitual',
                            'transfer','card_payment','unclassified')
                        WHEN kind = 'frequency' THEN v IN ('weekly','biweekly','monthly','quarterly','semiannual','annual')
                        WHEN kind = 'confidence' THEN v IN ('high','probable','possible')
                        WHEN kind = 'lifecycle' THEN v IN ('active','late','possibly_canceled','canceled',
                            'dismissed','unsupported','merged')
                        WHEN kind = 'state' THEN v IN ('ready','syncing','stale','needs_reconnect',
                            'consent_expired','provider_degraded','disconnected')
                        WHEN kind = 'action' THEN v IN ('none','sync','reconnect','renew_consent')
                        WHEN t = 'object' THEN (SELECT count(*) FROM json_each(v)) =
                            (SELECT count(*) FROM fields WHERE record = CASE WHEN kind = 'atom' THEN 'money' ELSE kind END)
                        ELSE 0 END, 0)
                UNION ALL SELECT 1 FROM runs WHERE digits >= 13
            ) ELSE 1 END""",
    )


def _protect_links() -> None:
    _reject(
        "runs_schedule",
        "INSERT ON si_runs",
        """NEW.status != 'queued' OR NOT EXISTS (SELECT 1 FROM si_schedules s
            WHERE s.owner_id = NEW.owner_id AND s.version = NEW.schedule_version
            AND (s.mode = 'twice_monthly' OR substr(NEW.local_date,9) = '01')
            AND s.effective_at < NEW.due_at AND s.effective_until IS NULL)""",
    )
    _reject(
        "runs_result",
        "UPDATE OF report_id ON si_runs",
        """NEW.report_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM si_reports
            WHERE owner_id = NEW.owner_id AND id = NEW.report_id
            AND slot_date = NEW.local_date AND revision = 1)""",
    )
    _protect_snapshot()
    _reject(
        "reports_slot",
        "INSERT ON si_reports",
        """NEW.kind = 'scheduled' AND NOT EXISTS (SELECT 1 FROM si_runs
            WHERE owner_id = NEW.owner_id AND local_date = NEW.slot_date
            AND due_at <= NEW.generated_at)""",
    )
    _reject(
        "reports_prior",
        "INSERT ON si_reports",
        """NEW.revision > 1 AND NOT EXISTS (SELECT 1 FROM si_reports
            WHERE owner_id = NEW.owner_id AND id = NEW.prior_revision_id
            AND logical_key = NEW.logical_key AND revision = NEW.revision - 1
            AND period_start = NEW.period_start AND period_end = NEW.period_end
            AND comparison_start = NEW.comparison_start AND comparison_end = NEW.comparison_end
            AND as_of = NEW.as_of AND generated_at <= NEW.generated_at)""",
    )
    _reject(
        "reports_baseline",
        "INSERT ON si_reports",
        """NEW.previous_report_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM si_reports p JOIN si_runs r
              ON r.owner_id = p.owner_id AND r.local_date = p.slot_date
            WHERE p.owner_id = NEW.owner_id AND p.id = NEW.previous_report_id
            AND p.generated_at <= NEW.generated_at
            AND (p.slot_date < NEW.slot_date OR
                (NEW.kind = 'manual' AND r.due_at < NEW.generated_at)))""",
    )
    _reject(
        "requests_result",
        "INSERT ON si_requests",
        """NOT EXISTS (SELECT 1 FROM si_reports WHERE owner_id = NEW.owner_id
            AND id = NEW.report_id AND (revision > 1 OR logical_key = 'manual/' || NEW.id))""",
    )
    # 0012 already guards all outbox identity fields, replacement and consent.
    _reject(
        "outbox_report",
        "INSERT ON si_outbox",
        """NEW.event_id GLOB 'report/*' AND
            (instr(NEW.event_id,char(0)) != 0 OR NOT EXISTS (
            SELECT 1 FROM si_reports p JOIN si_runs r
              ON r.owner_id = p.owner_id AND r.local_date = p.slot_date
            WHERE p.owner_id = NEW.owner_id AND NEW.event_id = 'report/' || p.id
            AND p.kind = 'scheduled' AND p.revision = 1 AND r.due_at = NEW.due_at))""",
    )

    _reject(
        "outbox_report_replay",
        "UPDATE OF state ON si_outbox",
        """NEW.event_id GLOB 'report/*' AND OLD.state NOT IN ('queued','retry','running')
            AND NEW.state IN ('queued','retry','running')""",
    )


def downgrade() -> None:
    _retire_report_events()
    op.execute("DROP TRIGGER si_outbox_report_replay")
    op.execute("DROP TRIGGER si_outbox_report")
    for event in ("INSERT", "UPDATE"):
        op.execute(f"DROP TRIGGER si_report_owner_{event}")
    for table in ("runs", "requests", "schedules", "reports"):
        op.drop_table(f"si_{table}")
