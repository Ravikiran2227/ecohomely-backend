"""S1-T6 - scoped reveals, the Instant re-block kind, staff tools (PROPOSED contract R1 sections 7-8; CR-B-F1-4, 14, 15).

- `reveal_grants`: E-165 grants outside an SOS-on-a-job (and those too); the phone is never stored.
- `service_area_status_changes.kind` also allows `reblock_instant` (E-167; no trigger on that table).
- `staff_saved_views` (CR-B-F1-14), `staff_presence` (CR-B-F1-15, short-lived rows), `system_incident_acks` (CR-B-F1-4).

Downgrade is refused while any new row (or any re-block change) exists, and always offline.

Revision ID: 0047_t_reveals_staff_tools
Revises: 0046_t_reconciliation_kpis
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0047_t_reveals_staff_tools"
down_revision: Union[str, None] = "0046_t_reconciliation_kpis"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("reveal_grants", "staff_saved_views", "staff_presence", "system_incident_acks")
NAMING = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
          "ck": "ck_%(table_name)s_%(constraint_name)s", "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
          "pk": "pk_%(table_name)s"}  # as 0028 (the same batch on the same table)
KINDS_BEFORE = ("status_change", "unblock_instant", "emergency_suspension")
CONTEXTS = ("sos", "job", "booking", "deletion_case", "verification_case")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _kinds(values: Sequence[str]) -> None:
    with op.batch_alter_table("service_area_status_changes", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_service_area_status_changes_kind_valid"), type_="check")
        batch.create_check_constraint("kind_valid", _in("kind", values))


def upgrade() -> None:
    _kinds((*KINDS_BEFORE, "reblock_instant"))
    op.create_table(
        "reveal_grants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("party", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("context_kind", sa.String(24), nullable=False),
        sa.Column("context_ref", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=True),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("granted_at", TZ, nullable=False),
        sa.Column("expires_at", TZ, nullable=False),
        sa.CheckConstraint("party IN ('customer', 'partner')", name=op.f("ck_reveal_grants_party_valid")),
        sa.CheckConstraint(_in("context_kind", CONTEXTS), name=op.f("ck_reveal_grants_context_valid")),
        sa.CheckConstraint("expires_at > granted_at", name=op.f("ck_reveal_grants_expires_after_start")),
        sa.CheckConstraint("length(trim(reason_code)) > 0", name=op.f("ck_reveal_grants_reason_not_blank")),
    )
    op.create_index("ix_reveal_grants_lookup", "reveal_grants",
                    ["actor", "party", "subject_id", "context_kind", "context_ref", "expires_at"])
    op.create_table(
        "staff_saved_views",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("staff_id", sa.String(128), nullable=False),
        sa.Column("screen", sa.String(64), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("name_key", sa.String(64), nullable=False),
        sa.Column("filters", sa.JSON(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.UniqueConstraint("staff_id", "screen", "name_key", name="uq_staff_saved_views_name"),
    )
    op.create_table(
        "staff_presence",
        sa.Column("staff_id", sa.String(128), primary_key=True),
        sa.Column("resource", sa.String(128), primary_key=True),
        sa.Column("display_name", sa.String(200), nullable=False),
        sa.Column("since", TZ, nullable=False),
        sa.Column("seen_at", TZ, nullable=False),
    )
    op.create_index("ix_staff_presence_resource_seen", "staff_presence", ["resource", "seen_at"])
    op.create_table(
        "system_incident_acks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("incident_id", sa.String(64), nullable=False),
        sa.Column("failures_at_ack", sa.Integer(), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("acknowledged_at", TZ, nullable=False),
    )
    op.create_index("ix_system_incident_acks_incident", "system_incident_acks", ["incident_id", "id"])


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0047 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    counts = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    counts["re-block changes"] = bind.execute(sa.text(
        "SELECT COUNT(*) FROM service_area_status_changes WHERE kind = 'reblock_instant'")).scalar_one()
    lost = {k: v for k, v in counts.items() if v}
    if lost:
        raise RuntimeError(f"Refusing to downgrade 0047: rows would be lost: {lost}.")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    op.drop_index("ix_system_incident_acks_incident", table_name="system_incident_acks")
    op.drop_table("system_incident_acks")
    op.drop_index("ix_staff_presence_resource_seen", table_name="staff_presence")
    op.drop_table("staff_presence")
    op.drop_table("staff_saved_views")
    op.drop_index("ix_reveal_grants_lookup", table_name="reveal_grants")
    op.drop_table("reveal_grants")
    _kinds(KINDS_BEFORE)
