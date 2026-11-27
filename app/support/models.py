"""T-I (contract E-124/E-125; migration 0040): support tickets raised by a customer or a partner (or by staff on a customer's
behalf) and answered by Customer Support. A ticket has an SLA: the first staff reply is due within 2 BUSINESS hours (business hours
are a setting, default Mon to Sat 09:00 to 18:00 IST), a safety ticket within 15 minutes, and resolution within 48 hours; the
SLA is stored as due times on the ticket and `sla_state` (ok / warning at 80% / breached) is computed from the clock."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class TicketCategory(StrEnum):
    BOOKING = "booking"
    PAYMENT = "payment"
    REFUND = "refund"
    SAFETY = "safety"
    PARTNER_CONDUCT = "partner_conduct"
    CUSTOMER_CONDUCT = "customer_conduct"
    ACCOUNT = "account"
    MPIN_RESET = "mpin_reset"
    OTHER = "other"


class TicketStatus(StrEnum):
    OPEN = "open"
    PENDING = "pending"  # waiting for the customer / partner
    RESOLVED = "resolved"
    CLOSED = "closed"


class SupportTicket(Base):
    __tablename__ = "support_tickets"
    __table_args__ = (
        CheckConstraint(in_values("category", [c.value for c in TicketCategory]), name="category_valid"),
        CheckConstraint(in_values("status", [s.value for s in TicketStatus]), name="status_valid"),
        CheckConstraint(in_values("owner_type", ["customer", "partner"]), name="owner_type_valid"),
        UniqueConstraint("owner_type", "owner_id", "idempotency_key", name="uq_support_tickets_owner_key"),
        Index("ix_support_tickets_status_created_at", "status", "created_at"),
        Index("ix_support_tickets_owner", "owner_type", "owner_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_type: Mapped[str] = mapped_column(String(8), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    job_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=True)
    category: Mapped[str] = mapped_column(String(24), nullable=False)
    subject: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    assignee_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)  # the owner, or the staff id (on behalf)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    first_response_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolution_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    first_response_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TicketMessage(Base):
    __tablename__ = "ticket_messages"
    __table_args__ = (
        CheckConstraint(in_values("author_type", ["customer", "partner", "staff"]), name="author_type_valid"),
        Index("ix_ticket_messages_ticket_id_id", "ticket_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(64), ForeignKey("support_tickets.id", ondelete="RESTRICT"),
                                           nullable=False)
    author_type: Mapped[str] = mapped_column(String(8), nullable=False)
    author_id: Mapped[str] = mapped_column(String(64), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
