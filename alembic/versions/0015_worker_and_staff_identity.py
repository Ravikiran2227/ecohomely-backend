"""Worker and staff identity (Phase 2).

- `workers.auth_provider` / `workers.auth_subject`: the Firebase UID an
  Operations user explicitly linked to the worker; both NULL until then,
  unique when set, 'firebase' only, set together. Existing workers are
  untouched (both NULL): no identity is invented, and phones are never used
  to link one.
- `staff_members`: Microsoft Entra ID staff, unique by (tenant id, object id).
- `staff_role_grants`: explicit roles (`operations`, `quality_reviewer`), one
  row per staff member and role.

Downgrade limitation: linked worker identities and staff cannot be stored
under 0014. The downgrade refuses while any worker is linked or any staff
member exists, unless run with `-x discard_worker_and_staff_identity=true`,
which drops them (explicitly destructive; the workers themselves are kept).
Offline (--sql) the data can't be checked, so the flag is required there.

Revision ID: 0015_worker_and_staff_identity
Revises: 0014_job_package_fields
Create Date: 2026-10-13
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0015_worker_and_staff_identity"
down_revision: Union[str, None] = "0014_job_package_fields"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# `alembic -x discard_worker_and_staff_identity=true downgrade ...`
DISCARD_FLAG = "discard_worker_and_staff_identity"


def upgrade() -> None:
    with op.batch_alter_table("workers") as batch:
        batch.add_column(sa.Column("auth_provider", sa.String(32), nullable=True))
        batch.add_column(sa.Column("auth_subject", sa.String(128), nullable=True))
        batch.create_check_constraint(op.f("ck_workers_auth_provider_valid"),
                                      "auth_provider IS NULL OR auth_provider IN ('firebase')")
        batch.create_check_constraint(op.f("ck_workers_auth_identity_complete"),
                                      "(auth_provider IS NULL) = (auth_subject IS NULL)")
    op.create_index(
        "uq_workers_auth_provider_auth_subject", "workers", ["auth_provider", "auth_subject"], unique=True,
        postgresql_where=sa.text("auth_subject IS NOT NULL"), sqlite_where=sa.text("auth_subject IS NOT NULL"),
    )

    op.create_table(
        "staff_members",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("entra_tenant_id", sa.String(64), nullable=False),
        sa.Column("entra_object_id", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(200), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("entra_tenant_id", "entra_object_id", name="uq_staff_members_entra_identity"),
    )
    op.create_table(
        "staff_role_grants",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("staff_id", sa.String(64), sa.ForeignKey("staff_members.id", ondelete="CASCADE",
                                                            name=op.f("fk_staff_role_grants_staff_id_staff_members")),
                  nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("granted_by", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("staff_id", "role", name="uq_staff_role_grants_staff_id_role"),
        sa.CheckConstraint("role IN ('operations', 'quality_reviewer')", name=op.f("ck_staff_role_grants_role_valid")),
    )
    op.create_index("ix_staff_role_grants_staff_id", "staff_role_grants", ["staff_id"])


def _discard_identity_data_or_refuse() -> None:
    """Linked identities and staff are never dropped silently. Without the
    flag: online, refused before any change if any exist; offline, refused."""
    discard = context.get_x_argument(as_dictionary=True).get(DISCARD_FLAG, "").lower() == "true"
    if discard:
        return
    if context.is_offline_mode():
        raise RuntimeError(f"Offline downgrade of 0015 drops worker identity links and staff; pass `-x {DISCARD_FLAG}=true`.")
    bind = op.get_bind()
    linked = bind.execute(sa.text("SELECT COUNT(*) FROM workers WHERE auth_subject IS NOT NULL")).scalar_one()
    staff = bind.execute(sa.text("SELECT COUNT(*) FROM staff_members")).scalar_one()
    if linked or staff:
        raise RuntimeError(
            f"Refusing to downgrade 0015: {linked} linked worker identit(ies) and {staff} staff member(s) cannot be "
            f"stored under the 0014 schema and would be lost (they could no longer sign in). Back them up, then rerun "
            f"with `-x {DISCARD_FLAG}=true`."
        )


def downgrade() -> None:
    _discard_identity_data_or_refuse()  # first: a refusal changes nothing
    op.drop_index("ix_staff_role_grants_staff_id", table_name="staff_role_grants")
    op.drop_table("staff_role_grants")
    op.drop_table("staff_members")
    op.drop_index("uq_workers_auth_provider_auth_subject", table_name="workers")
    with op.batch_alter_table("workers") as batch:
        batch.drop_constraint(op.f("ck_workers_auth_identity_complete"), type_="check")
        batch.drop_constraint(op.f("ck_workers_auth_provider_valid"), type_="check")
        batch.drop_column("auth_subject")
        batch.drop_column("auth_provider")
