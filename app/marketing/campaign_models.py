"""Segments and campaigns (contract 17.1, GRW-SEG-001, GRW-CMP-001; migration 0056). A segment is a rule set: its
members are computed on demand and never stored or listed (counts and masked samples only). A campaign is push or SMS
only, approved by a different person (the head of D8), and sent by the server task `campaign_send`, which writes one
result row per customer. Rows are never deleted."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class CampaignStatus(StrEnum):
    PROPOSED = "proposed"
    SCHEDULED = "scheduled"
    REJECTED = "rejected"
    SENDING = "sending"
    COMPLETED = "completed"
    STOPPED = "stopped"


RECIPIENT_STATUSES = ("sent", "suppressed", "failed")
CAMPAIGN_CHANNELS = ("push", "sms")


class MarketingSegment(Base):
    __tablename__ = "marketing_segments"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # sg-<hex>
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    rules: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MarketingCampaign(Base):
    __tablename__ = "marketing_campaigns"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in CampaignStatus]), name="status_valid"),
        CheckConstraint(in_values("channel", list(CAMPAIGN_CHANNELS)), name="channel_valid"),
        CheckConstraint("purpose = 'marketing'", name="purpose_valid"),
        CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by", name="two_different_people"),
        CheckConstraint("status NOT IN ('scheduled', 'sending', 'completed') OR decided_by IS NOT NULL",
                        name="approved_before_sending"),
        Index("ix_marketing_campaigns_status_schedule", "status", "schedule_at"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # cm-<hex>
    segment_id: Mapped[str] = mapped_column(String(40), ForeignKey("marketing_segments.id", ondelete="RESTRICT"),
                                            nullable=False)
    channel: Mapped[str] = mapped_column(String(8), nullable=False)
    template_id: Mapped[str] = mapped_column(String(64), nullable=False)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    schedule_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    audience_estimate: Mapped[int] = mapped_column(Integer, nullable=False)
    proposed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stopped_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CampaignRecipient(Base):
    """One result per campaign and customer (idempotent sends). `reason` for suppressed / failed: no_consent, cap,
    no_phone, provider_error. Only ever inserted. No phone number or text is stored."""

    __tablename__ = "campaign_recipients"
    __table_args__ = (
        UniqueConstraint("campaign_id", "customer_id", name="uq_campaign_recipients_campaign_customer"),
        CheckConstraint(in_values("status", list(RECIPIENT_STATUSES)), name="status_valid"),
        CheckConstraint("(status = 'sent') = (reason IS NULL)", name="reason_iff_not_sent"),
        Index("ix_campaign_recipients_customer_sent", "customer_id", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[str] = mapped_column(String(40), ForeignKey(
        "marketing_campaigns.id", ondelete="RESTRICT", name="fk_campaign_recipients_campaign"), nullable=False)
    customer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
