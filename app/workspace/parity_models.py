"""C1 item 3 parity batch B (migration 0051): notification read marks (PM-01), partner re-review cases (PM-14),
app minimum-version proposals (PM-25), announcements (PM-20), staff access proposals (PM-03) and export requests
(PM-26). Every two-person table enforces "decider is not the
proposer" in the database too. No contact data is stored."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values

DECISION_STATES = ("pending", "approved", "rejected")


class StaffNotificationRead(Base):
    """PM-01: a staff member marked one derived notification as read (`notification_id` is stable, e.g.
    `approval:refund_approval:rr-1`). Notifications themselves are computed from live queues, never stored."""

    __tablename__ = "staff_notification_reads"

    staff_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    notification_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PartnerReReview(Base):
    """PM-14: a partner edit after approval waits for Verification (D11). Opened by PM/VO/DH, decided by VO or DH(D11),
    never the person who opened it. One open case per partner and trigger."""

    __tablename__ = "partner_re_reviews"
    __table_args__ = (
        CheckConstraint(in_values("state", ["open", "approved", "rejected"]), name="state_valid"),
        CheckConstraint("decided_by IS NULL OR decided_by <> created_by", name="two_different_people"),
        CheckConstraint("(state = 'open') = (decided_by IS NULL)", name="decided_iff_closed"),
        Index("uq_partner_re_reviews_open", "worker_id", "trigger", unique=True,
              postgresql_where=text("state = 'open'"), sqlite_where=text("state = 'open'")),
        Index("ix_partner_re_reviews_state", "state", "due_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    trigger: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(500), nullable=True)


class AppVersionProposal(Base):
    """PM-25 (IAM-APP-001, approval kind `app_min_version`): PA proposes, a different SA approves. The newest approved
    row per app and platform is the policy the apps read."""

    __tablename__ = "app_version_proposals"
    __table_args__ = (
        CheckConstraint(in_values("app", ["customer", "partner"]), name="app_valid"),
        CheckConstraint(in_values("platform", ["android", "ios"]), name="platform_valid"),
        CheckConstraint(in_values("state", list(DECISION_STATES)), name="state_valid"),
        CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by", name="two_different_people"),
        CheckConstraint("(state = 'pending') = (decided_by IS NULL)", name="decided_iff_closed"),
        Index("uq_app_version_proposals_open", "app", "platform", unique=True,
              postgresql_where=text("state = 'pending'"), sqlite_where=text("state = 'pending'")),
        Index("ix_app_version_proposals_policy", "app", "platform", "state", "decided_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    app: Mapped[str] = mapped_column(String(10), nullable=False)
    platform: Mapped[str] = mapped_column(String(8), nullable=False)
    min_version: Mapped[str] = mapped_column(String(16), nullable=False)
    latest_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    proposed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(500), nullable=True)


class Announcement(Base):
    """PM-20: an in-app announcement. CS or DH(D9) proposes; a DIFFERENT DH(D9) or SA approves (= published within
    its window); anyone of DH(D9) / SA unpublishes at once with a reason. Text only (no image upload in R1)."""

    __tablename__ = "announcements"
    __table_args__ = (
        CheckConstraint(in_values("audience", ["customers", "partners", "both"]), name="audience_valid"),
        CheckConstraint(in_values("language", ["en", "te", "hi"]), name="language_valid"),
        CheckConstraint(in_values("state", ["pending", "published", "rejected", "unpublished"]), name="state_valid"),
        CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by", name="two_different_people"),
        CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="window_valid"),
        Index("ix_announcements_state_window", "state", "audience", "starts_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    audience: Mapped[str] = mapped_column(String(10), nullable=False)
    language: Mapped[str] = mapped_column(String(2), nullable=False)
    title: Mapped[str] = mapped_column(String(80), nullable=False)
    body: Mapped[str] = mapped_column(String(1000), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    state: Mapped[str] = mapped_column(String(12), nullable=False)
    proposed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    unpublished_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    unpublished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unpublish_reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


STAFF_ACCESS_ACTIONS = ("grant_role", "revoke_role", "join_department", "leave_department", "enable")


class StaffAccessProposal(Base):
    """PM-03: a role or department change, or re-enabling a disabled account. An SA proposes; a DIFFERENT SA, who is
    not the person concerned either, approves (heads stay with T2's `department_head_proposals`). One open proposal
    per person."""

    __tablename__ = "staff_access_proposals"
    __table_args__ = (
        CheckConstraint(in_values("action", list(STAFF_ACCESS_ACTIONS)), name="action_valid"),
        CheckConstraint(in_values("state", list(DECISION_STATES)), name="state_valid"),
        CheckConstraint("decided_by IS NULL OR (decided_by <> proposed_by AND decided_by <> staff_id)",
                        name="two_different_people"),
        CheckConstraint("proposed_by <> staff_id", name="not_own_access"),
        CheckConstraint("(state = 'pending') = (decided_by IS NULL)", name="decided_iff_closed"),
        CheckConstraint("(action IN ('grant_role', 'revoke_role')) = (role IS NOT NULL)", name="role_pair"),
        CheckConstraint("(action IN ('join_department', 'leave_department')) = (department IS NOT NULL)",
                        name="department_pair"),
        Index("uq_staff_access_proposals_open", "staff_id", unique=True,
              postgresql_where=text("state = 'pending'"), sqlite_where=text("state = 'pending'")),
        Index("ix_staff_access_proposals_state", "state", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    staff_id: Mapped[str] = mapped_column(String(64), ForeignKey("staff_members.id", ondelete="RESTRICT"),
                                          nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    department: Mapped[str | None] = mapped_column(String(4), nullable=True)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    proposed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(500), nullable=True)


EXPORT_DATASETS = ("customers", "partners", "jobs", "regular_bookings")
EXPORT_SECOND_APPROVER_OVER = 100  # ADM-EXP-001 / P1 v1.15 default (owner); the database check below matches it


class ExportRequest(Base):
    """PM-26 (ADM-EXP-001): a masked CSV export. Only metadata is stored; the file is built at download time, masked
    and formula-safe, capped at `row_count` rows. Over 100 rows a DIFFERENT person (DH of the dataset's department
    or SA) approves before it is ready. A ready export downloads only by its requester until `expires_at`."""

    __tablename__ = "export_requests"
    __table_args__ = (
        CheckConstraint(in_values("dataset", list(EXPORT_DATASETS)), name="dataset_valid"),
        CheckConstraint(in_values("state", ["pending", "ready", "rejected"]), name="state_valid"),
        CheckConstraint("decided_by IS NULL OR decided_by <> requested_by", name="two_different_people"),
        CheckConstraint("row_count >= 0", name="row_count_valid"),
        CheckConstraint("downloads >= 0", name="downloads_valid"),
        CheckConstraint("(state = 'ready') = (expires_at IS NOT NULL)", name="ready_has_expiry"),
        CheckConstraint(f"row_count <= {EXPORT_SECOND_APPROVER_OVER} OR state <> 'ready' OR decided_by IS NOT NULL",
                        name="second_approver_over_limit"),
        Index("ix_export_requests_requester", "requested_by", "requested_at"),
        Index("ix_export_requests_state", "state", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dataset: Mapped[str] = mapped_column(String(20), nullable=False)
    filter_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    purpose_code: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    downloads: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
