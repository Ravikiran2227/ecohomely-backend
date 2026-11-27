"""S1-T6 (migration 0047): E-165 reveal grants and the staff tools (saved views, presence, incident acknowledgements).
No phone number or other contact data is stored in any of these tables."""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

CONTEXT_KINDS = ("sos", "job", "booking", "deletion_case", "verification_case")


class RevealGrant(Base):
    """E-165: one staff member's time-limited permission to see one party's phone in one context, with the reason.
    A repeat inside the window reuses the grant (never extended); the context is re-checked on every call."""

    __tablename__ = "reveal_grants"
    __table_args__ = (
        CheckConstraint("party IN ('customer', 'partner')", name="party_valid"),
        CheckConstraint("context_kind IN (" + ", ".join(f"'{k}'" for k in CONTEXT_KINDS) + ")", name="context_valid"),
        CheckConstraint("expires_at > granted_at", name="expires_after_start"),
        CheckConstraint("length(trim(reason_code)) > 0", name="reason_not_blank"),
        Index("ix_reveal_grants_lookup", "actor", "party", "subject_id", "context_kind", "context_ref", "expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    party: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(64), nullable=False)
    context_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    context_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StaffSavedView(Base):
    """CR-B-F1-14: a staff member's named filter set for one console screen (filters only, never data)."""

    __tablename__ = "staff_saved_views"
    __table_args__ = (UniqueConstraint("staff_id", "screen", "name_key", name="uq_staff_saved_views_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    staff_id: Mapped[str] = mapped_column(String(128), nullable=False)
    screen: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    name_key: Mapped[str] = mapped_column(String(64), nullable=False)  # lower-case: names are unique ignoring case
    filters: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StaffPresence(Base):
    """CR-B-F1-15: who has a record open (heartbeat); rows older than the TTL are ignored and pruned. Not audited."""

    __tablename__ = "staff_presence"
    __table_args__ = (Index("ix_staff_presence_resource_seen", "resource", "seen_at"),)

    staff_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    resource: Mapped[str] = mapped_column(String(128), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    since: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SystemIncidentAck(Base):
    """CR-B-F1-4: a PA acknowledged a system incident (E-164). `failures_at_ack` ties it to that failure run."""

    __tablename__ = "system_incident_acks"
    __table_args__ = (Index("ix_system_incident_acks_incident", "incident_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(String(64), nullable=False)
    failures_at_ack: Mapped[int] = mapped_column(Integer, nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    acknowledged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
