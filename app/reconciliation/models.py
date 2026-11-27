"""S1-T5 (PROPOSED contract R1 sections 5-6; FIN-REC-001, ANL-KPI-001): reconciliation runs and gaps, and the KPI
snapshots the daily task writes. Migration 0046. Rows are never deleted; a gap is explained, never removed; no money
moves here."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values

SCOPES = ("instant", "tolet", "subscription", "all")


class GapKind(StrEnum):
    MISSING_IN_LEDGER = "missing_in_ledger"
    MISSING_AT_PROVIDER = "missing_at_provider"
    AMOUNT_MISMATCH = "amount_mismatch"
    STATUS_MISMATCH = "status_mismatch"
    REFUND_MISMATCH = "refund_mismatch"
    DUPLICATE_CAPTURE = "duplicate_capture"
    LATE_CAPTURE = "late_capture"


class GapStatus(StrEnum):
    OPEN = "open"
    EXPLAINED = "explained"


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"
    __table_args__ = (
        CheckConstraint(in_values("scope", list(SCOPES)), name="scope_valid"),
        CheckConstraint("generation >= 1", name="generation_valid"),
        UniqueConstraint("business_date", "scope", "generation", name="uq_reconciliation_runs_date_scope_generation"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # rc-<seq>
    seq: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False)  # IST day, YYYY-MM-DD
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    ledger_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    matched: Mapped[int] = mapped_column(Integer, nullable=False)
    gaps: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ReconciliationGap(Base):
    __tablename__ = "reconciliation_gaps"
    __table_args__ = (
        CheckConstraint(in_values("kind", [k.value for k in GapKind]), name="kind_valid"),
        CheckConstraint(in_values("status", [s.value for s in GapStatus]), name="status_valid"),
        CheckConstraint("(status = 'explained') = (explained_at IS NOT NULL AND reason_code IS NOT NULL)",
                        name="explained_has_reason"),
        Index("ix_reconciliation_gaps_run_status", "run_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(32), ForeignKey("reconciliation_runs.id", ondelete="RESTRICT"),
                                        nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    payment_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    job_or_order_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    provider_amount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ledger_amount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    explained_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    explained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class KpiSnapshot(Base):
    """One computed value of one KPI for one period (and pincode, when the KPI is per pincode). Written only by the
    `kpi_snapshot` task; reads never recompute."""

    __tablename__ = "kpi_snapshots"
    __table_args__ = (
        CheckConstraint(in_values("status", ["ok", "not_available"]), name="status_valid"),
        Index("ix_kpi_snapshots_code_period", "kpi_code", "period_start"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kpi_code: Mapped[str] = mapped_column(String(64), nullable=False)
    department: Mapped[str] = mapped_column(String(4), nullable=False)
    period: Mapped[str] = mapped_column(String(16), nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    pincode: Mapped[str | None] = mapped_column(String(6), nullable=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    numerator: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    denominator: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    unit: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    not_available_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    definition_version: Mapped[str] = mapped_column(String(16), nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
