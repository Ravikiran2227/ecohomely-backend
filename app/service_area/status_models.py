"""T-B1: per-pincode service status for Regular and Instant (migration 0027).

NEW / RECONSTRUCTED design (OD-P3-8, handover 10B "Pincode service areas"):

- `service_area_pincodes`: one row per pincode, with TWO independent
  statuses (Regular, Instant): live / pilot / waitlist / not_served.
- `service_area_status_changes`: the approval workflow (proposer and
  approver are different people; emergency suspension by one person with a
  second person's confirmation within 24 hours).
- `service_area_audit_events`: append-only (database triggers) record of
  every seed, proposal, decision, suspension and escalation.

Regular and Instant statuses are never mixed: every row and rule here names
its product. No Regular `Bookings` data is read or written."""

from datetime import datetime
from enum import StrEnum

from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, in_values


class Product(StrEnum):
    REGULAR = "regular"
    INSTANT = "instant"


class AreaStatus(StrEnum):
    LIVE = "live"
    PILOT = "pilot"
    WAITLIST = "waitlist"
    NOT_SERVED = "not_served"


class ChangeKind(StrEnum):
    STATUS_CHANGE = "status_change"          # two-person: proposer != approver
    UNBLOCK_INSTANT = "unblock_instant"      # two-person: lift the Instant promotion block
    EMERGENCY_SUSPENSION = "emergency_suspension"  # one person acts, a second confirms within 24 h
    REBLOCK_INSTANT = "reblock_instant"      # S1-T6 E-167, two-person: set the Instant promotion block again


class ChangeState(StrEnum):
    PENDING = "pending"                      # waiting for the second person
    APPROVED = "approved"                    # second person approved; applied
    REJECTED = "rejected"                    # second person refused
    WITHDRAWN = "withdrawn"                  # the proposer took it back, or an emergency suspension superseded it
    UNCONFIRMED = "unconfirmed"              # suspension applied, waiting for the second person
    CONFIRMED = "confirmed"                  # suspension confirmed by a second person


OPEN_STATES = (ChangeState.PENDING.value, ChangeState.UNCONFIRMED.value)


class AuditEvent(StrEnum):
    SEEDED = "seeded"
    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"
    SUSPENDED = "suspended"
    SUSPENSION_CONFIRMED = "suspension_confirmed"
    SUSPENSION_ESCALATED = "suspension_escalated"
    UNBLOCKED = "unblocked"


STATUS_VALUES = [s.value for s in AreaStatus]
PRODUCT_VALUES = [p.value for p in Product]


class ServiceAreaPincode(TimestampMixin, Base):
    """The current status of one pincode for each product. Written only by
    `app.service_area.status` (and the audited seed)."""

    __tablename__ = "service_area_pincodes"
    __table_args__ = (
        CheckConstraint(in_values("regular_status", STATUS_VALUES), name="regular_status_valid"),
        CheckConstraint(in_values("instant_status", STATUS_VALUES), name="instant_status_valid"),
        CheckConstraint("length(pincode) = 6", name="pincode_six_characters"),
        CheckConstraint("pilot_daily_cap IS NULL OR pilot_daily_cap > 0", name="pilot_daily_cap_positive"),
    )

    pincode: Mapped[str] = mapped_column(String(6), primary_key=True)
    # OD-P3-8: single city today, but new tables carry the column.
    city_id: Mapped[str] = mapped_column(String(32), nullable=False)
    zone: Mapped[str] = mapped_column(String(64), nullable=False)
    regular_status: Mapped[str] = mapped_column(String(16), nullable=False)
    instant_status: Mapped[str] = mapped_column(String(16), nullable=False)
    # Owner confirmation pending: Instant promotion is refused while true.
    instant_promotion_blocked: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # Area names of this pincode (display, E-30); from the owner list.
    area_names: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    # Pilot bookings accepted per IST day; None = the configured default (SERVICE_AREA_PILOT_DAILY_CAP_DEFAULT).
    pilot_daily_cap: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ServiceAreaStatusChange(Base):
    __tablename__ = "service_area_status_changes"
    __table_args__ = (
        CheckConstraint(in_values("product", PRODUCT_VALUES), name="product_valid"),
        CheckConstraint(in_values("kind", [k.value for k in ChangeKind]), name="kind_valid"),
        CheckConstraint(in_values("state", [s.value for s in ChangeState]), name="state_valid"),
        CheckConstraint(in_values("from_status", STATUS_VALUES), name="from_status_valid"),
        CheckConstraint(in_values("to_status", STATUS_VALUES), name="to_status_valid"),
        CheckConstraint("length(trim(reason)) > 0", name="reason_not_blank"),
        CheckConstraint("daily_cap IS NULL OR daily_cap > 0", name="daily_cap_positive"),
        # The second person is never the first (also enforced in the service).
        CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by", name="two_different_people"),
        # An emergency suspension carries its confirmation deadline.
        CheckConstraint("kind <> 'emergency_suspension' OR confirm_by IS NOT NULL", name="suspension_has_deadline"),
        # Lifting the Instant promotion block needs the owner's recorded pincode confirmation.
        CheckConstraint("kind <> 'unblock_instant' OR (owner_confirmation_ref IS NOT NULL AND length(trim(owner_confirmation_ref)) > 0)",
                        name="unblock_has_owner_confirmation"),
        # One open change per pincode and product.
        Index("uq_service_area_status_changes_open", "pincode", "product", unique=True,
              postgresql_where=text("state IN ('pending', 'unconfirmed')"),
              sqlite_where=text("state IN ('pending', 'unconfirmed')")),
        Index("ix_service_area_status_changes_state", "state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pincode: Mapped[str] = mapped_column(
        String(6), ForeignKey("service_area_pincodes.pincode", ondelete="RESTRICT"), nullable=False)
    product: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    from_status: Mapped[str] = mapped_column(String(16), nullable=False)
    to_status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    proposed_by: Mapped[str] = mapped_column(String(128), nullable=False)
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Emergency suspension only: the second person must act by this time.
    confirm_by: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Emergency suspension only: set once the overdue-confirmation alert has been sent.
    # Proposal to Pilot: the daily booking cap applied when it is approved (E-34).
    daily_cap: Mapped[int | None] = mapped_column(Integer, nullable=True)
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Unblock only: where the owner's confirmation of the pincode is recorded (message, date, document).
    owner_confirmation_ref: Mapped[str | None] = mapped_column(Text, nullable=True)


class ServiceAreaAuditEvent(Base):
    """Append-only (database triggers, migration 0027)."""

    __tablename__ = "service_area_audit_events"
    __table_args__ = (
        CheckConstraint(in_values("event_type", [e.value for e in AuditEvent]), name="event_type_valid"),
        CheckConstraint("product IS NULL OR " + in_values("product", PRODUCT_VALUES), name="product_valid"),
        Index("ix_service_area_audit_events_pincode_id", "pincode", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    pincode: Mapped[str] = mapped_column(String(6), nullable=False)
    product: Mapped[str | None] = mapped_column(String(16), nullable=True)
    from_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    change_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # `system` for automatic entries (a suspension superseding a proposal, an overdue-suspension alert).
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ServiceAreaWaitlist(Base):
    """E-31: a customer's interest in a pincode that is not served yet, with the consent given.
    The full consent ledger (COM-CNS-001) arrives with notifications; these fields are the recorded consent."""

    __tablename__ = "service_area_waitlist"
    __table_args__ = (
        UniqueConstraint("pincode", "product", "customer_id", name="uq_service_area_waitlist_member"),
        CheckConstraint(in_values("product", PRODUCT_VALUES), name="product_valid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pincode: Mapped[str] = mapped_column(
        String(6), ForeignKey("service_area_pincodes.pincode", ondelete="RESTRICT"), nullable=False)
    product: Mapped[str] = mapped_column(String(16), nullable=False)
    customer_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False)
    consent_channel: Mapped[str] = mapped_column(String(24), nullable=False)
    consent_purpose: Mapped[str] = mapped_column(String(64), nullable=False)
    consent_text_version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)