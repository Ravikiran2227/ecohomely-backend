"""Phase 2: Operations / Quality staff and their explicit role grants.

A staff member is a Microsoft Entra ID user of ONE tenant, identified by the
token's verified (`tid`, `oid`) — the tenant id and the user's immutable
object id. Never by name, e-mail or UPN, which can change or be reassigned.

Roles are explicit rows in `staff_role_grants`. Nothing in a token or a
request grants a role, and no role implies another: Operations does not get
Quality permissions, nor the reverse. Staff and grants are created by an
administrator (`python -m app.staff.cli`), never through the HTTP API.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, in_values


class StaffRole(StrEnum):
    # Legacy Entra roles (Phase 2). `operations` counts as IO and `quality_reviewer` as QR (contract section 2).
    OPERATIONS = "operations"
    QUALITY_REVIEWER = "quality_reviewer"
    # P4 department roles (T-M1a; matrix in P4_DEPARTMENT_CHARTERS.md section 11). Granted by an administrator.
    CS = "cs"  # Support
    CM = "cm"  # Compliance
    PM = "pm"  # Partner manager
    BO = "bo"  # Booking operations
    IO = "io"  # Instant Ops
    QR = "qr"  # Quality reviewer
    VO = "vo"  # Verification
    TR = "tr"  # Training
    FO = "fo"  # Finance officer (maker)
    FA = "fa"  # Finance approver (checker)
    DH = "dh"  # Department head
    PA = "pa"  # Platform admin
    SA = "sa"  # Super admin
    AU = "au"  # Auditor (read)
    OC = "oc"  # On-call
    MK = "mk"  # Marketing officer (D8; handover 10N, contract 17; migration 0054)
    SM = "sm"  # Social media officer (D13; handover v1.32 10P, owner 19 Nov 2026; migration 0057)
    CO = "co"  # Communication officer (D14; handover v1.32 10P, owner 19 Nov 2026; migration 0057)


class StaffMember(TimestampMixin, Base):
    __tablename__ = "staff_members"
    __table_args__ = (
        UniqueConstraint("entra_tenant_id", "entra_object_id", name="uq_staff_members_entra_identity"),
    )

    # Stable internal id (e.g. `stf-<hex>`): the actor id recorded on job events.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    entra_tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    entra_object_id: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    # The kill switch: an inactive member authenticates but is refused (403).
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class StaffRoleGrant(TimestampMixin, Base):
    __tablename__ = "staff_role_grants"
    __table_args__ = (
        UniqueConstraint("staff_id", "role", name="uq_staff_role_grants_staff_id_role"),
        CheckConstraint(in_values("role", [r.value for r in StaffRole]), name="role_valid"),
        Index("ix_staff_role_grants_staff_id", "staff_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    staff_id: Mapped[str] = mapped_column(String(64), ForeignKey("staff_members.id", ondelete="CASCADE"),
                                          nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    # Who granted it (free text, e.g. the administrator's name) — audit only.
    granted_by: Mapped[str] = mapped_column(String(200), nullable=False)


class Department(StrEnum):
    """T2-M2: the live departments (P4 charters; numbering as in the blueprint).

    D5 and D6 joined on 23 Nov 2026 (risk R-G, migration 0063). The workspace tables had allowed
    them all along, so work could be routed to a department nobody could be assigned to; the console
    showed that as a shell. They have no role of their own yet and are run by a department head."""

    D1 = "D1"  # Customer Management
    D2 = "D2"  # Worker / Partner Management
    D3 = "D3"  # Booking & Service Operations
    D4 = "D4"  # Instant Services Operations
    D5 = "D5"  # Supplier & Vendor Management (risk R-G, owner 23 Nov 2026; migration 0063)
    D6 = "D6"  # Materials & Inventory Management (risk R-G, owner 23 Nov 2026; migration 0063)
    D7 = "D7"  # Payments & Finance
    D8 = "D8"  # Marketing & Growth (handover 10N; migration 0054)
    D9 = "D9"  # Customer Support & Assistance
    D10 = "D10"  # Quality, Reviews & Disputes
    D11 = "D11"  # HR, Verification & Compliance
    D12 = "D12"  # Analytics, Technology & Platform Admin
    D13 = "D13"  # Digital Marketing & Social Media (handover v1.32 10P; migration 0057)
    D14 = "D14"  # In-house Communication & Chat (handover v1.32 10P; migration 0057)


class StaffDepartmentAssignment(TimestampMixin, Base):
    """T2-M2 (migration 0031): a staff member's department assignment (P4 section 11: "a role needs the department
    assignment as well as the role", IAM-STF-002). `is_head` marks the department a DH heads ("own department").
    Created by an administrator (`python -m app.staff.cli assign-department`), never through the HTTP API."""

    __tablename__ = "staff_department_assignments"
    __table_args__ = (
        UniqueConstraint("staff_id", "department", name="uq_staff_department_assignments_staff_id_department"),
        CheckConstraint(in_values("department", [d.value for d in Department]), name="department_valid"),
        Index("ix_staff_department_assignments_staff_id", "staff_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    staff_id: Mapped[str] = mapped_column(String(64), ForeignKey("staff_members.id", ondelete="CASCADE"),
                                          nullable=False)
    department: Mapped[str] = mapped_column(String(4), nullable=False)
    is_head: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    granted_by: Mapped[str] = mapped_column(String(200), nullable=False)


class HeadAction(StrEnum):
    ASSIGN = "assign"  # make the person head of the department
    REMOVE = "remove"  # the person stays in the department but no longer heads it


class ProposalState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class DepartmentHeadProposal(Base):
    """T2-M3 (migration 0032): a two-person change of who heads a department (approval kind `staff_role`, contract
    E-120/E-121). An SA proposes, a DIFFERENT SA approves or rejects; neither may be the person concerned. One open
    proposal per person and department. Applied (and audited) in the approving transaction."""

    __tablename__ = "department_head_proposals"
    __table_args__ = (
        CheckConstraint(in_values("department", [d.value for d in Department]), name="department_valid"),
        CheckConstraint(in_values("action", [a.value for a in HeadAction]), name="action_valid"),
        CheckConstraint(in_values("state", [s.value for s in ProposalState]), name="state_valid"),
        CheckConstraint("length(trim(reason_code)) > 0", name="reason_not_blank"),
        CheckConstraint("staff_id <> proposed_by", name="not_own_proposal"),
        CheckConstraint("decided_by IS NULL OR (decided_by <> proposed_by AND decided_by <> staff_id)",
                        name="two_different_people"),
        CheckConstraint("(state = 'pending') = (decided_by IS NULL)", name="decided_iff_closed"),
        Index("uq_department_head_proposals_open", "staff_id", "department", unique=True,
              postgresql_where=text("state = 'pending'"), sqlite_where=text("state = 'pending'")),
        Index("ix_department_head_proposals_state", "state", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    staff_id: Mapped[str] = mapped_column(String(64), ForeignKey("staff_members.id", ondelete="CASCADE"),
                                          nullable=False)
    department: Mapped[str] = mapped_column(String(4), nullable=False)
    action: Mapped[str] = mapped_column(String(8), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(500), nullable=False)
    proposed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
