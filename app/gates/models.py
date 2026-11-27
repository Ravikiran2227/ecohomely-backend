"""T-M2b (contract S1, WRK-GAT-001): who decided each onboarding gate for a partner, and the Solo trial record.

`worker_gate_decisions` is append-only in spirit (rows are only added; a later decision on the same gate supersedes the
earlier one): the latest row of a gate is its result. It is keyed by the partner's sign-in (`auth_subject`, the Firebase
uid) because gate 1 is decided before any worker row exists. Gates 3 (verification), 5 (training) and 6 (activation) must
be decided by three different people (P4 section 11B): `app.gates.service.record_decision` enforces it.

`worker_subscriptions` is the minimal record gate 4 needs (contract E-10/E-11: a 7-day trial for a Solo partner; billing
is after the MVP). One row per partner."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values

DECIDED_GATES = (1, 3, 5, 6)  # the gates a staff member decides
SEPARATED_GATES = (3, 5, 6)  # decided by three different people


class GateOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"


class SubscriptionPlan(StrEnum):
    SOLO = "solo"
    TEAM = "team"


class SubscriptionStatus(StrEnum):
    TRIAL = "trial"
    ACTIVE = "active"
    EXPIRED = "expired"


class WorkerGateDecision(Base):
    __tablename__ = "worker_gate_decisions"
    __table_args__ = (
        CheckConstraint(f"gate IN ({', '.join(str(g) for g in DECIDED_GATES)})", name="gate_valid"),
        CheckConstraint(in_values("outcome", [o.value for o in GateOutcome]), name="outcome_valid"),
        Index("ix_worker_gate_decisions_subject_gate_id", "auth_subject", "gate", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    auth_subject: Mapped[str] = mapped_column(String(128), nullable=False)
    gate: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(8), nullable=False)
    decided_by: Mapped[str] = mapped_column(String(64), nullable=False)  # the staff id
    role: Mapped[str] = mapped_column(String(8), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reference: Mapped[str | None] = mapped_column(String(128), nullable=True)  # gate 1: the Regular approval reference
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorkerSubscription(Base):
    __tablename__ = "worker_subscriptions"
    __table_args__ = (
        CheckConstraint(in_values("plan", [p.value for p in SubscriptionPlan]), name="plan_valid"),
        CheckConstraint(in_values("status", [s.value for s in SubscriptionStatus]), name="status_valid"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    auth_subject: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    worker_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"),
                                                  nullable=True)
    plan: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    trial_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # = the period end
    # S1-T3 (E-146, migration 0044): start of the paid period (null while trial-only).
    period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
