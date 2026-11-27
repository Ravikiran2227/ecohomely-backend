"""Department 13 Digital Marketing & Social Media (handover v1.32 10P item 3; NEW / RECONSTRUCTED, CR-T80/T81;
migration 0058).

- `social_calendar_entries`: the content calendar of posts approved in Postiz, entered by hand until a Postiz API
  adapter exists (developer list). Title, channels, planned time, status, optional agency and Postiz reference; no
  post text, no media, no secret.
- `marketing_leads`: people who asked to be contacted (social messages, events, the website) before they have a
  customer account. A lead needs the person's consent to be contacted; the phone is shown in full only to the person
  working the lead (the workspace assignee of queue kind `lead`; every view audited) and is erased by the `lead_retention` task once the lead is closed or
  converted and LEAD_RETENTION_DAYS have passed. Converting links the lead to the customer account the person created
  themselves (staff never create accounts). Rows are never deleted."""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values

CALENDAR_STATUSES = ("planned", "published", "cancelled")
LEAD_SOURCES = ("facebook", "instagram", "youtube", "linkedin", "x", "google_business", "website", "event",
                "referral", "phone", "other")
LEAD_STATUSES = ("new", "contacted", "converted", "closed")


class SocialCalendarEntry(Base):
    __tablename__ = "social_calendar_entries"
    __table_args__ = (
        CheckConstraint(in_values("status", list(CALENDAR_STATUSES)), name="status_valid"),
        CheckConstraint("version >= 1", name="version_valid"),
        Index("ix_social_calendar_entries_planned", "planned_at"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # cal-<hex>
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    channels: Mapped[list[Any]] = mapped_column(JSON, nullable=False)
    planned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    agency_id: Mapped[str | None] = mapped_column(String(40), ForeignKey(
        "marketing_agencies.id", ondelete="RESTRICT", name="fk_social_calendar_entries_agency"), nullable=True)
    postiz_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MarketingLead(Base):
    __tablename__ = "marketing_leads"
    __table_args__ = (
        CheckConstraint(in_values("source", list(LEAD_SOURCES)), name="source_valid"),
        CheckConstraint(in_values("status", list(LEAD_STATUSES)), name="status_valid"),
        CheckConstraint("consent_contact = TRUE", name="consent_given"),
        CheckConstraint("(status = 'converted') = (customer_id IS NOT NULL)", name="converted_linked"),
        CheckConstraint("(status = 'closed') = (close_reason IS NOT NULL)", name="closed_reason"),
        CheckConstraint("phone_e164 IS NOT NULL OR phone_erased_at IS NOT NULL", name="phone_or_erased"),
        CheckConstraint("version >= 1", name="version_valid"),
        Index("ix_marketing_leads_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # ld-<hex>
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    phone_e164: Mapped[str | None] = mapped_column(String(16), nullable=True)  # NULL only after erasure
    phone_erased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pincode: Mapped[str | None] = mapped_column(String(6), nullable=True)
    service_interest: Mapped[str | None] = mapped_column(String(100), nullable=True)
    consent_contact: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    # Who works the lead is the workspace assignment (`work_item_assignments`, kind `lead`): one source of truth.
    customer_id: Mapped[str | None] = mapped_column(String(64), ForeignKey(
        "customers.id", ondelete="RESTRICT", name="fk_marketing_leads_customer"), nullable=True)
    close_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
