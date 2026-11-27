"""Agency access register (contract 17.5, GRW-SOC-001; migration 0055). Records who at an outside social-media agency
may use which channels in Postiz, and from when to when. Postiz itself is a separate tool: nothing here talks to it,
and no password, token or other secret is ever stored (requests that look like one are refused). Rows are never
deleted; every action is in the staff audit (`app.audit`)."""

from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import JSON, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class PersonStatus(StrEnum):
    NO_ACCESS = "no_access"
    GRANT_PENDING = "grant_pending"
    GRANT_APPROVED = "grant_approved"  # approved; waiting for the Postiz admin to apply it (E-394)
    ACTIVE = "active"
    REVOKE_PENDING = "revoke_pending"  # revoked here; waiting for the Postiz admin to remove it (E-394)
    EXPIRED_REVOKE_PENDING = "expired_revoke_pending"  # the end date passed; revoke task raised
    REVOKED = "revoked"


GRANT_STATES = ("pending", "approved", "rejected", "withdrawn")
REVOKE_REASONS = ("offboarded", "contract_ended", "security", "other")
CHANNELS = ("facebook", "instagram", "youtube", "linkedin", "x", "google_business")
NOTICE_KINDS = ("end_7d", "end_1d", "expired", "revoke_alert", "review_missing")


class MarketingAgency(Base):
    __tablename__ = "marketing_agencies"
    __table_args__ = (CheckConstraint("contract_end >= contract_start", name="contract_valid"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # ag-<hex>
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    contract_start: Mapped[date] = mapped_column(Date, nullable=False)
    contract_end: Mapped[date] = mapped_column(Date, nullable=False)
    contact_name: Mapped[str] = mapped_column(String(200), nullable=False)
    contact_email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    revoked_all_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AgencyPerson(Base):
    __tablename__ = "agency_people"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in PersonStatus]), name="status_valid"),
        CheckConstraint("to_date >= from_date", name="dates_valid"),
        CheckConstraint("revoke_reason IS NULL OR " + in_values("revoke_reason", list(REVOKE_REASONS)),
                        name="revoke_reason_valid"),
        Index("ix_agency_people_agency", "agency_id"),
        Index("ix_agency_people_status_to", "status", "to_date"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # ap-<hex>
    agency_id: Mapped[str] = mapped_column(String(40), ForeignKey("marketing_agencies.id", ondelete="RESTRICT"),
                                           nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    postiz_username: Mapped[str] = mapped_column(String(100), nullable=False)
    channels: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    from_date: Mapped[date] = mapped_column(Date, nullable=False)
    to_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    revoke_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AgencyAccessGrant(Base):
    """A grant proposal (E-392): SM proposes, a DIFFERENT person who heads D13 decides (handover v1.32 10P) (E-393, kind
    `agency_access_grant`). One pending proposal per person."""

    __tablename__ = "agency_access_grants"
    __table_args__ = (
        CheckConstraint(in_values("state", list(GRANT_STATES)), name="state_valid"),
        CheckConstraint("to_date >= from_date", name="dates_valid"),
        CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by", name="two_different_people"),
        CheckConstraint("(state = 'pending') = (decided_at IS NULL)", name="decided_iff_closed"),
        Index("uq_agency_access_grants_pending", "person_id", unique=True,
              postgresql_where=text("state = 'pending'"), sqlite_where=text("state = 'pending'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    person_id: Mapped[str] = mapped_column(String(40), ForeignKey("agency_people.id", ondelete="RESTRICT"),
                                           nullable=False)
    channels: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    from_date: Mapped[date] = mapped_column(Date, nullable=False)
    to_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    proposed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)  # None for `withdrawn` (by a revoke)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AgencyAccessReview(Base):
    """The monthly offboarding checklist (E-396): who checked which people for which month."""

    __tablename__ = "agency_access_reviews"
    __table_args__ = (Index("ix_agency_access_reviews_period", "period"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    period: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM (IST)
    checked_people: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    note: Mapped[str] = mapped_column(String(500), nullable=False)
    reviewed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AgencyAccessNotice(Base):
    """One reminder or alert to DH(D13) (and SA for revokes), sent once per subject and kind (E-395, E-397). The
    notifier is the mock: this row IS the record of what would be sent. Only ever inserted."""

    __tablename__ = "agency_access_notices"
    __table_args__ = (
        CheckConstraint(in_values("kind", list(NOTICE_KINDS)), name="kind_valid"),
        Index("uq_agency_access_notices_once", "subject", "kind", "due_on", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject: Mapped[str] = mapped_column(String(40), nullable=False)  # ap-... / ag-... / review month
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    due_on: Mapped[date] = mapped_column(Date, nullable=False)
    recipients: Mapped[str] = mapped_column(String(64), nullable=False)  # roles, e.g. "DH(D13)" or "DH(D13),SA"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
