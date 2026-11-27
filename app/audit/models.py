"""T2-M3: `staff_audit_events` (migration 0032), the generic append-only audit log of staff actions.

One row per event: who (`actor`, a staff id or `system` / `cli:<name>`), with which roles, what (`kind`, e.g.
`staff.signed_in`, `department_head.proposed`, `approval.decided`), on what (`subject`, e.g. `staff:<id>`, `sr-<n>`),
the department it belongs to (for DH scoping of E-126), the reason code and a small before/after. Never a token, a
password, a TOTP code or a full phone number. On PostgreSQL triggers refuse UPDATE and DELETE (append-only)."""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class StaffAuditEvent(Base):
    __tablename__ = "staff_audit_events"
    __table_args__ = (
        CheckConstraint("length(trim(kind)) > 0", name="kind_not_blank"),
        CheckConstraint("length(trim(actor)) > 0", name="actor_not_blank"),
        Index("ix_staff_audit_events_created_at", "created_at", "id"),
        Index("ix_staff_audit_events_actor", "actor", "id"),
        Index("ix_staff_audit_events_subject", "subject", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_roles: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    subject: Mapped[str] = mapped_column(String(128), nullable=False)
    department: Mapped[str | None] = mapped_column(String(4), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(500), nullable=True)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
