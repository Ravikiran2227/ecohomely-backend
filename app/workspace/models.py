"""C1 section 3 T item 1 (migration 0050): department workspaces - who works on a queue item, and handoffs between
departments. No contact data is stored: a handoff note refuses a phone number or an e-mail address."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values

# All twelve departments (blueprint section 4). The staff realm's `Department` enum holds only the Release 1 live
# ones (D5, D6 materials are workspace shells, D8 grows with marketing), so workspace tables keep their own list.
WORKSPACE_DEPARTMENTS = ("D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8", "D9", "D10", "D11", "D12", "D13", "D14")
HANDOFF_STATES = ("sent", "accepted", "done", "returned")


class WorkItemAssignment(Base):
    """One row per queue item that was ever claimed (`kind` + `ref`). `assignee_id` NULL = unassigned. A claim is a
    compare-and-set (`UPDATE ... WHERE assignee_id IS NULL`, or the unique key on the first insert); `version` grows
    on every change. Support tickets keep their assignee on the ticket row (`support_tickets.assignee_id`, also set by
`POST /operations/tickets/{id}/assign`), never here: one source of truth."""

    __tablename__ = "work_item_assignments"
    __table_args__ = (
        UniqueConstraint("item_kind", "item_ref", name="uq_work_item_assignments_item"),
        CheckConstraint(in_values("department", list(WORKSPACE_DEPARTMENTS)), name="department_valid"),
        CheckConstraint("version >= 1", name="version_valid"),
        Index("ix_work_item_assignments_assignee", "assignee_id"),
        Index("ix_work_item_assignments_department", "department"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    item_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    department: Mapped[str] = mapped_column(String(4), nullable=False)
    assignee_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DepartmentHandoff(Base):
    """A handoff from one department to another, optionally linked to one record (`item_type` + `item_ref`).
    sent -> accepted -> done; sent or accepted -> returned (with a reason). Every change is audited."""

    __tablename__ = "department_handoffs"
    __table_args__ = (
        CheckConstraint(in_values("from_department", list(WORKSPACE_DEPARTMENTS)), name="from_valid"),
        CheckConstraint(in_values("to_department", list(WORKSPACE_DEPARTMENTS)), name="to_valid"),
        CheckConstraint("from_department <> to_department", name="two_departments"),
        CheckConstraint(in_values("state", list(HANDOFF_STATES)), name="state_valid"),
        CheckConstraint("(item_type IS NULL) = (item_ref IS NULL)", name="item_pair"),
        CheckConstraint("length(trim(note)) > 0", name="note_not_blank"),
        CheckConstraint("(state = 'sent') OR accepted_by IS NOT NULL OR state = 'returned'", name="accepted_recorded"),
        CheckConstraint("(state = 'done') = (done_at IS NOT NULL)", name="done_recorded"),
        CheckConstraint("(state = 'returned') = (returned_at IS NOT NULL AND return_reason_code IS NOT NULL)",
                        name="returned_recorded"),
        Index("ix_department_handoffs_to_state", "to_department", "state", "created_at"),
        Index("ix_department_handoffs_from_state", "from_department", "state", "created_at"),
        Index("ix_department_handoffs_item", "item_type", "item_ref"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    from_department: Mapped[str] = mapped_column(String(4), nullable=False)
    to_department: Mapped[str] = mapped_column(String(4), nullable=False)
    item_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    item_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str] = mapped_column(String(500), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    done_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    done_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    returned_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    return_reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    return_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
