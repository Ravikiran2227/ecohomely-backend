"""Instant Cycle 3: priced extra work with customer approval (migration 0025).

Separate from the Phase 2.8D scope changes (Operations-decided, no money),
which are unchanged. Nothing here charges anyone: `charge_status` is
`not_collected` for every item until the Owner decides how an APPROVED
amount is collected. Only an approved item could ever be charged."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy import UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values
from app.jobs.enums import JobStatus


class ExtraWorkStatus(StrEnum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    DECLINED = "declined"
    WITHDRAWN = "withdrawn"


class ChargeStatus(StrEnum):
    NOT_COLLECTED = "not_collected"
    # T-M3 (E-81/E-82): an approved item sits in an `extra` payment order (`payment_id`) until it is captured.
    AWAITING_PAYMENT = "awaiting_payment"
    COLLECTED = "collected"


class ExtraWorkActorType(StrEnum):
    WORKER = "worker"
    CUSTOMER = "customer"


class ExtraWorkEventType(StrEnum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    DECLINED = "declined"
    WITHDRAWN = "withdrawn"


# On site, before evidence: the same window as scope changes (S-1).
EXTRA_WORK_WINDOW = frozenset({JobStatus.ARRIVED, JobStatus.SCOPE_CONFIRMED, JobStatus.IN_PROGRESS,
                               JobStatus.CHECKLIST_COMPLETED})


class ExtraWorkItem(Base):
    __tablename__ = "extra_work_items"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in ExtraWorkStatus]), name="status_valid"),
        CheckConstraint(in_values("charge_status", [c.value for c in ChargeStatus]), name="charge_status_valid"),
        CheckConstraint("amount_minor > 0 AND gst_minor >= 0 AND total_minor = amount_minor + gst_minor",
                        name="amounts_consistent"),
        CheckConstraint("gst_rate_bps >= 0 AND gst_rate_bps <= 10000", name="gst_rate_valid"),
        CheckConstraint("(status IN ('approved', 'declined')) = (decided_at IS NOT NULL)", name="decision_recorded"),
        UniqueConstraint("worker_id", "idempotency_key", name="uq_extra_work_items_worker_id_idempotency_key"),
        Index("ix_extra_work_items_job_id", "job_id"),
        Index("ix_extra_work_items_status_created_at", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    # T-M3 (rule C2): a server-priced line = catalogue item x quantity at the unit price of the item list (all null for
    # an item proposed before C2); `payment_id` = the `extra` payment order an approved item was put into.
    catalogue_item_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    unit_amount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    gst_rate_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    gst_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    charge_status: Mapped[str] = mapped_column(String(16), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ExtraWorkEvent(Base):
    """Append-only (DB triggers, like the 0023 audit tables)."""

    __tablename__ = "extra_work_events"
    __table_args__ = (
        CheckConstraint(in_values("event_type", [e.value for e in ExtraWorkEventType]), name="event_type_valid"),
        CheckConstraint(in_values("actor_type", [a.value for a in ExtraWorkActorType]), name="actor_type_valid"),
        Index("ix_extra_work_events_item_id_id", "item_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(String(64), ForeignKey("extra_work_items.id", ondelete="RESTRICT"),
                                         nullable=False)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
