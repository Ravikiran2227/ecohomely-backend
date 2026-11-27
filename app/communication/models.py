"""Department 14 (handover v1.32 10P item 3; NEW / RECONSTRUCTED, CR-T82..T84; migration 0059).

The customer<->partner chat itself lives in Firestore (Session T2 / Functions); 05 never stores or reads its messages.
05 records only:
- `chat_oversight_grants`: a time-limited (max CHAT_OVERSIGHT_MAX_MINUTES, at most 2 h), reason-required, logged
  permission for ONE staff member to look at the chat of ONE job, only inside an open support ticket linked to that job
  (the contact-reveal principle: per case, never standing, never browsing). The Functions side asks 05 before it shows
  a chat to staff (`GET /internal/chat/status`).
- `chat_moderation_decisions`: the decision on a conduct or safety report (a support ticket with a job link): block
  the job's chat, or no action. A block is lifted only by the head of D14 and never by the person who blocked.
Rows are never deleted."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values

MODERATION_DECISIONS = ("block", "no_action")
REPORT_CATEGORIES = ("partner_conduct", "customer_conduct", "safety")


class ChatOversightGrant(Base):
    __tablename__ = "chat_oversight_grants"
    __table_args__ = (
        CheckConstraint("expires_at > created_at", name="expires_after_start"),
        CheckConstraint("(ended_at IS NULL) = (ended_by IS NULL)", name="end_recorded"),
        Index("ix_chat_oversight_grants_job_staff", "job_id", "staff_id"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # cog-<hex>
    ticket_id: Mapped[str] = mapped_column(String(64), ForeignKey(
        "support_tickets.id", ondelete="RESTRICT", name="fk_chat_oversight_grants_ticket"), nullable=False)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey(
        "jobs.id", ondelete="RESTRICT", name="fk_chat_oversight_grants_job"), nullable=False)
    staff_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ChatModerationDecision(Base):
    __tablename__ = "chat_moderation_decisions"
    __table_args__ = (
        UniqueConstraint("ticket_id", name="uq_chat_moderation_decisions_ticket"),
        CheckConstraint(in_values("decision", list(MODERATION_DECISIONS)), name="decision_valid"),
        CheckConstraint("lifted_at IS NULL OR decision = 'block'", name="only_blocks_lift"),
        CheckConstraint("(lifted_at IS NULL) = (lifted_by IS NULL) AND (lifted_at IS NULL) = (lift_reason IS NULL)",
                        name="lift_recorded"),
        CheckConstraint("lifted_by IS NULL OR lifted_by <> decided_by", name="lift_by_another"),
        Index("ix_chat_moderation_decisions_job", "job_id"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # cmd-<hex>
    ticket_id: Mapped[str] = mapped_column(String(64), ForeignKey(
        "support_tickets.id", ondelete="RESTRICT", name="fk_chat_moderation_decisions_ticket"), nullable=False)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey(
        "jobs.id", ondelete="RESTRICT", name="fk_chat_moderation_decisions_job"), nullable=False)
    decision: Mapped[str] = mapped_column(String(12), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    decided_by: Mapped[str] = mapped_column(String(64), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lifted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lifted_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lift_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
