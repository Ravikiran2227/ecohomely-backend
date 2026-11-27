"""C1 section 3 T item 3, parity batch B (OLD_ADMIN_PARITY PM-01, PM-03, PM-14, PM-20, PM-25, PM-26).

- `staff_notification_reads`: read marks of the derived staff notification bell (PM-01).
- `partner_re_reviews`: partner edits after approval wait for Verification (PM-14), two different people.
- `app_version_proposals`: two-person minimum app version (PM-25, IAM-APP-001 `app_min_version`).
- `announcements`: two-person in-app announcements (PM-20), text only.
- `staff_access_proposals`: two-person role / department changes and re-enabling of staff accounts (PM-03).
- `export_requests`: masked CSV exports, a second approver over 100 rows (PM-26, ADM-EXP-001); metadata only.

Downgrade is refused while any row exists, and always offline.

Revision ID: 0051_t_console_parity_b
Revises: 0050_t_department_workspace
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0051_t_console_parity_b"
down_revision: Union[str, None] = "0050_t_department_workspace"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("staff_notification_reads", "partner_re_reviews", "app_version_proposals", "announcements",
          "staff_access_proposals", "export_requests")
ACTIONS = ("grant_role", "revoke_role", "join_department", "leave_department", "enable")
DATASETS = ("customers", "partners", "jobs", "regular_bookings")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "staff_notification_reads",
        sa.Column("staff_id", sa.String(64), nullable=False),
        sa.Column("notification_id", sa.String(200), nullable=False),
        sa.Column("read_at", TZ, nullable=False),
        sa.PrimaryKeyConstraint("staff_id", "notification_id", name=op.f("pk_staff_notification_reads")),
    )
    op.create_table(
        "partner_re_reviews",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("worker_id", sa.String(64), sa.ForeignKey("workers.id", ondelete="RESTRICT",
                                                            name=op.f("fk_partner_re_reviews_worker_id_workers")),
                  nullable=False),
        sa.Column("trigger", sa.String(64), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("due_at", TZ, nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", TZ, nullable=True),
        sa.Column("decision_reason_code", sa.String(64), nullable=True),
        sa.Column("decision_note", sa.String(500), nullable=True),
        sa.CheckConstraint(_in("state", ("open", "approved", "rejected")), name=op.f("ck_partner_re_reviews_state_valid")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> created_by",
                           name=op.f("ck_partner_re_reviews_two_different_people")),
        sa.CheckConstraint("(state = 'open') = (decided_by IS NULL)", name=op.f("ck_partner_re_reviews_decided_iff_closed")),
    )
    op.create_index("uq_partner_re_reviews_open", "partner_re_reviews", ["worker_id", "trigger"], unique=True,
                    postgresql_where=sa.text("state = 'open'"), sqlite_where=sa.text("state = 'open'"))
    op.create_index("ix_partner_re_reviews_state", "partner_re_reviews", ["state", "due_at"])
    op.create_table(
        "app_version_proposals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("app", sa.String(10), nullable=False),
        sa.Column("platform", sa.String(8), nullable=False),
        sa.Column("min_version", sa.String(16), nullable=False),
        sa.Column("latest_version", sa.String(16), nullable=True),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("proposed_by", sa.String(64), nullable=False),
        sa.Column("proposed_at", TZ, nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", TZ, nullable=True),
        sa.Column("decision_note", sa.String(500), nullable=True),
        sa.CheckConstraint(_in("app", ("customer", "partner")), name=op.f("ck_app_version_proposals_app_valid")),
        sa.CheckConstraint(_in("platform", ("android", "ios")), name=op.f("ck_app_version_proposals_platform_valid")),
        sa.CheckConstraint(_in("state", ("pending", "approved", "rejected")),
                           name=op.f("ck_app_version_proposals_state_valid")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by",
                           name=op.f("ck_app_version_proposals_two_different_people")),
        sa.CheckConstraint("(state = 'pending') = (decided_by IS NULL)",
                           name=op.f("ck_app_version_proposals_decided_iff_closed")),
    )
    op.create_index("uq_app_version_proposals_open", "app_version_proposals", ["app", "platform"], unique=True,
                    postgresql_where=sa.text("state = 'pending'"), sqlite_where=sa.text("state = 'pending'"))
    op.create_index("ix_app_version_proposals_policy", "app_version_proposals",
                    ["app", "platform", "state", "decided_at"])
    op.create_table(
        "announcements",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("audience", sa.String(10), nullable=False),
        sa.Column("language", sa.String(2), nullable=False),
        sa.Column("title", sa.String(80), nullable=False),
        sa.Column("body", sa.String(1000), nullable=False),
        sa.Column("starts_at", TZ, nullable=False),
        sa.Column("ends_at", TZ, nullable=True),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("proposed_by", sa.String(64), nullable=False),
        sa.Column("proposed_at", TZ, nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", TZ, nullable=True),
        sa.Column("decision_note", sa.String(500), nullable=True),
        sa.Column("unpublished_by", sa.String(64), nullable=True),
        sa.Column("unpublished_at", TZ, nullable=True),
        sa.Column("unpublish_reason_code", sa.String(64), nullable=True),
        sa.CheckConstraint(_in("audience", ("customers", "partners", "both")),
                           name=op.f("ck_announcements_audience_valid")),
        sa.CheckConstraint(_in("language", ("en", "te", "hi")), name=op.f("ck_announcements_language_valid")),
        sa.CheckConstraint(_in("state", ("pending", "published", "rejected", "unpublished")),
                           name=op.f("ck_announcements_state_valid")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by",
                           name=op.f("ck_announcements_two_different_people")),
        sa.CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name=op.f("ck_announcements_window_valid")),
    )
    op.create_index("ix_announcements_state_window", "announcements", ["state", "audience", "starts_at"])
    op.create_table(
        "staff_access_proposals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("staff_id", sa.String(64), sa.ForeignKey(
            "staff_members.id", ondelete="RESTRICT", name=op.f("fk_staff_access_proposals_staff_id_staff_members")),
            nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("role", sa.String(32), nullable=True),
        sa.Column("department", sa.String(4), nullable=True),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("proposed_by", sa.String(64), nullable=False),
        sa.Column("proposed_at", TZ, nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", TZ, nullable=True),
        sa.Column("decision_note", sa.String(500), nullable=True),
        sa.CheckConstraint(_in("action", ACTIONS), name=op.f("ck_staff_access_proposals_action_valid")),
        sa.CheckConstraint(_in("state", ("pending", "approved", "rejected")),
                           name=op.f("ck_staff_access_proposals_state_valid")),
        sa.CheckConstraint("decided_by IS NULL OR (decided_by <> proposed_by AND decided_by <> staff_id)",
                           name=op.f("ck_staff_access_proposals_two_different_people")),
        sa.CheckConstraint("proposed_by <> staff_id", name=op.f("ck_staff_access_proposals_not_own_access")),
        sa.CheckConstraint("(state = 'pending') = (decided_by IS NULL)",
                           name=op.f("ck_staff_access_proposals_decided_iff_closed")),
        sa.CheckConstraint("(action IN ('grant_role', 'revoke_role')) = (role IS NOT NULL)",
                           name=op.f("ck_staff_access_proposals_role_pair")),
        sa.CheckConstraint("(action IN ('join_department', 'leave_department')) = (department IS NOT NULL)",
                           name=op.f("ck_staff_access_proposals_department_pair")),
    )
    op.create_index("uq_staff_access_proposals_open", "staff_access_proposals", ["staff_id"], unique=True,
                    postgresql_where=sa.text("state = 'pending'"), sqlite_where=sa.text("state = 'pending'"))
    op.create_index("ix_staff_access_proposals_state", "staff_access_proposals", ["state", "id"])
    op.create_table(
        "export_requests",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("dataset", sa.String(20), nullable=False),
        sa.Column("filter_code", sa.String(32), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("purpose_code", sa.String(64), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("requested_by", sa.String(64), nullable=False),
        sa.Column("requested_at", TZ, nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", TZ, nullable=True),
        sa.Column("decision_note", sa.String(500), nullable=True),
        sa.Column("expires_at", TZ, nullable=True),
        sa.Column("downloads", sa.Integer(), nullable=False),
        sa.CheckConstraint(_in("dataset", DATASETS), name=op.f("ck_export_requests_dataset_valid")),
        sa.CheckConstraint(_in("state", ("pending", "ready", "rejected")), name=op.f("ck_export_requests_state_valid")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> requested_by",
                           name=op.f("ck_export_requests_two_different_people")),
        sa.CheckConstraint("row_count >= 0", name=op.f("ck_export_requests_row_count_valid")),
        sa.CheckConstraint("downloads >= 0", name=op.f("ck_export_requests_downloads_valid")),
        sa.CheckConstraint("(state = 'ready') = (expires_at IS NOT NULL)",
                           name=op.f("ck_export_requests_ready_has_expiry")),
        sa.CheckConstraint("row_count <= 100 OR state <> 'ready' OR decided_by IS NOT NULL",
                           name=op.f("ck_export_requests_second_approver_over_limit")),
    )
    op.create_index("ix_export_requests_requester", "export_requests", ["requested_by", "requested_at"])
    op.create_index("ix_export_requests_state", "export_requests", ["state", "id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0051 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0051: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    for table in reversed(TABLES):
        op.drop_table(table)
