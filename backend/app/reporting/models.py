"""Owner-scoped reporting records. Revision 0013 installs SQLite history guards."""

import json
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, UtcDateTime, new_id


class _Owned:
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("owners.id", ondelete="CASCADE"), primary_key=True, sort_order=-2
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, sort_order=-1
    )


def _report(column: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["owner_id", column], ["si_reports.owner_id", "si_reports.id"]
    )


def _uuid(column: str) -> str:
    return (
        f"instr({column},char(0)) = 0 AND length({column}) = 36 "
        f"AND {column} GLOB '????????-????-????-????-????????????' "
        f"AND length(replace({column},'-','')) = 32 "
        f"AND {column} NOT GLOB '*[^0-9a-f-]*'"
    )


class Schedule(_Owned, Base):
    __tablename__ = "si_schedules"
    __table_args__ = (
        UniqueConstraint("owner_id", "version", name="ux_si_schedule_version"),
        Index(
            "ux_si_schedule_open",
            "owner_id",
            unique=True,
            sqlite_where=text("effective_until IS NULL"),
        ),
        CheckConstraint(
            "typeof(version) = 'integer' AND version > 0", name="ck_si_schedule_version"
        ),
        CheckConstraint(
            "mode IN ('monthly','twice_monthly')", name="ck_si_schedule_mode"
        ),
        CheckConstraint(
            "scanned_through >= effective_at AND "
            "(effective_until IS NULL OR effective_until >= scanned_through)",
            name="ck_si_schedule_interval",
        ),
        {"sqlite_with_rowid": False},
    )

    version: Mapped[int]
    mode: Mapped[str]
    effective_at: Mapped[datetime] = mapped_column(UtcDateTime)
    effective_until: Mapped[datetime | None] = mapped_column(UtcDateTime)
    scanned_through: Mapped[datetime] = mapped_column(UtcDateTime)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate report fields")
    return result


class Report(_Owned, Base):
    __tablename__ = "si_reports"
    __table_args__ = (
        _report("prior_revision_id"),
        _report("previous_report_id"),
        UniqueConstraint("owner_id", "logical_key", "revision", name="ux_si_revision"),
        Index("ix_si_archive", "owner_id", "generated_at", "id"),
        Index("ix_si_baseline", "owner_id", "slot_date", "revision"),
        CheckConstraint(_uuid("id"), name="ck_si_report_uuid"),
        CheckConstraint(
            "instr(logical_key,char(0)) = 0 AND ((kind = 'scheduled' AND slot_date IS NOT NULL AND slot_date = period_end "
            "AND logical_key = 'scheduled/' || slot_date) OR "
            "(kind = 'manual' AND slot_date IS NULL AND substr(logical_key,1,7) = 'manual/' AND "
            + _uuid("substr(logical_key,8)")
            + "))",
            name="ck_si_report_kind",
        ),
        CheckConstraint(
            "typeof(revision) = 'integer' AND revision >= 1 AND "
            "(revision = 1) = (prior_revision_id IS NULL)",
            name="ck_si_report_revision",
        ),
        CheckConstraint(
            "period_start < period_end AND comparison_start < comparison_end "
            "AND comparison_end <= period_start AND date(as_of, '+1 day') IS period_end "
            "AND knowledge_at <= generated_at",
            name="ck_si_report_window",
        ),
        CheckConstraint(
            "typeof(generation) = 'integer' AND generation >= 0 AND "
            "typeof(decision_version) = 'integer' AND decision_version >= 0 AND "
            "schema_version = 1 AND length(algorithm_version) > 0 AND length(config_version) > 0",
            name="ck_si_report_versions",
        ),
        CheckConstraint(
            "CASE WHEN json_valid(snapshot_json) THEN "
            "json_type(snapshot_json) IS 'object' AND "
            "json_extract(snapshot_json,'$.period.start') IS period_start AND "
            "json_extract(snapshot_json,'$.period.end_exclusive') IS period_end AND "
            "json_extract(snapshot_json,'$.comparison.start') IS comparison_start AND "
            "json_extract(snapshot_json,'$.comparison.end_exclusive') IS comparison_end AND "
            "json_extract(snapshot_json,'$.knowledge_at') IS replace(knowledge_at,'+00:00','Z') AND "
            "json_type(snapshot_json,'$.previous_report_id') IS NOT NULL AND "
            + " AND ".join(
                f"json_extract(snapshot_json,'$.{key}') IS {key}"
                for key in (
                    "schema_version",
                    "algorithm_version",
                    "config_version",
                    "generation",
                    "decision_version",
                    "as_of",
                    "previous_report_id",
                )
            )
            + " AND "
            + " AND ".join(
                f"json_type(snapshot_json,'$.{key}') IS 'array'"
                for key in (
                    "totals",
                    "changes",
                    "renewals",
                    "items",
                    "sources",
                    "warnings",
                )
            )
            + " AND "
            + " AND ".join(
                f"json_type(snapshot_json,'$.{key}') IS 'integer' AND "
                f"json_extract(snapshot_json,'$.{key}') BETWEEN 0 AND 9007199254740991"
                for key in (
                    "active_count",
                    "confirmed_count",
                    "candidate_count",
                    "upcoming_count",
                    "generation",
                    "decision_version",
                    "schema_version",
                )
            )
            + " AND json_extract(snapshot_json,'$.upcoming_count') IS json_array_length(snapshot_json,'$.renewals') "
            "AND coalesce(json_type(snapshot_json,'$.partial') IN ('true','false'),0) ELSE 0 END",
            name="ck_si_report_snapshot",
        ),
        {"sqlite_with_rowid": False},
    )

    logical_key: Mapped[str]
    kind: Mapped[str]
    revision: Mapped[int]
    prior_revision_id: Mapped[str | None] = mapped_column(String(36))
    previous_report_id: Mapped[str | None] = mapped_column(String(36))
    slot_date: Mapped[date | None]
    generated_at: Mapped[datetime] = mapped_column(UtcDateTime)
    knowledge_at: Mapped[datetime] = mapped_column(UtcDateTime)
    as_of: Mapped[date]
    period_start: Mapped[date]
    period_end: Mapped[date]
    comparison_start: Mapped[date]
    comparison_end: Mapped[date]
    schema_version: Mapped[int]
    algorithm_version: Mapped[str]
    config_version: Mapped[str]
    generation: Mapped[int]
    decision_version: Mapped[int]
    snapshot_json: Mapped[str]

    @property
    def snapshot(self) -> dict:
        """Return a detached copy. Reading history needs no live evidence."""
        # Apply the same schema on read, including to restored archives. Import
        # lazily since the store also uses these records for queries.
        from .store import Prepared

        try:
            payload = json.loads(self.snapshot_json, object_pairs_hook=_unique_object)
            Prepared(
                self.owner_id,
                payload,
                (self.generation, self.decision_version),
                self.generated_at,
            )
        except (TypeError, ValueError, RecursionError):
            raise ValueError("Invalid stored report snapshot") from None
        return payload


class Request(_Owned, Base):
    """The client request UUID is the owner-scoped primary key."""

    __tablename__ = "si_requests"
    __table_args__ = (
        _report("report_id"),
        UniqueConstraint("owner_id", "report_id", name="ux_si_request_result"),
        CheckConstraint(_uuid("id"), name="ck_si_request_uuid"),
        CheckConstraint(
            "typeof(digest) = 'blob' AND length(digest) = 32",
            name="ck_si_request_digest",
        ),
        {"sqlite_with_rowid": False},
    )

    digest: Mapped[bytes]
    report_id: Mapped[str] = mapped_column(String(36))


class Run(_Owned, Base):
    __tablename__ = "si_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_id", "schedule_version"],
            ["si_schedules.owner_id", "si_schedules.version"],
        ),
        _report("report_id"),
        UniqueConstraint("owner_id", "local_date", name="ux_si_run_slot"),
        Index("ix_si_run_ready", "owner_id", "status", "due_at"),
        CheckConstraint(
            "date(local_date) IS local_date AND substr(local_date,9) IN ('01','15') "
            "AND substr(due_at,1,10) = local_date",
            name="ck_si_run_date",
        ),
        CheckConstraint(
            "status IN ('queued','running','retry','succeeded','failed')",
            name="ck_si_run_status",
        ),
        CheckConstraint(
            "typeof(attempts) = 'integer' AND attempts BETWEEN 0 AND 6 AND "
            "(status != 'retry' OR attempts BETWEEN 1 AND 5) AND "
            "(status != 'running' OR attempts >= 1)",
            name="ck_si_run_attempts",
        ),
        CheckConstraint(
            "(status = 'running') = (claim_token IS NOT NULL) AND "
            "(status = 'running') = (lease_until IS NOT NULL) AND "
            "(status = 'retry') = (retry_at IS NOT NULL) AND "
            "(status = 'succeeded') = (report_id IS NOT NULL) AND "
            "(status = 'failed') = (failure_code IS NOT NULL)",
            name="ck_si_run_execution",
        ),
        CheckConstraint(
            "length(failure_code) BETWEEN 1 AND 64 AND failure_code NOT GLOB '*[^a-z0-9_]*'",
            name="ck_si_run_failure",
        ),
        {"sqlite_with_rowid": False},
    )

    schedule_version: Mapped[int]
    local_date: Mapped[date]
    due_at: Mapped[datetime] = mapped_column(UtcDateTime)
    status: Mapped[str] = mapped_column(server_default="queued")
    attempts: Mapped[int] = mapped_column(server_default="0")
    claim_token: Mapped[str | None]
    lease_until: Mapped[datetime | None] = mapped_column(UtcDateTime)
    retry_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    failure_code: Mapped[str | None]
    report_id: Mapped[str | None] = mapped_column(String(36))
