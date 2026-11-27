"""T-M1a - service-area routes, Pilot cap, waitlist, idempotency records, P4 staff roles. Additive only.

- `service_area_pincodes`: `area_names` (JSON, display) and `pilot_daily_cap` (nullable).
- `service_area_status_changes`: `daily_cap` (nullable; a proposal to Pilot carries its cap).
- `service_area_waitlist` (E-31) and `idempotency_records` (contract section 1) are new.
- `jobs.service_pincode` (nullable) with an index: the Pilot cap counts a pincode's bookings per IST day.
- `staff_role_grants.role` accepts the 15 P4 department roles besides the two legacy Entra roles.

Downgrade is refused while any new data exists (waitlist, idempotency, a job pincode, a cap, an area name,
a grant of a P4 role) and always offline.

Revision ID: 0028_service_area_routes
Revises: 0027_service_area_status
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0028_service_area_routes"
down_revision: Union[str, None] = "0027_service_area_status"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAMING = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
          "ck": "ck_%(table_name)s_%(constraint_name)s", "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
          "pk": "pk_%(table_name)s"}
LEGACY_ROLES = ("operations", "quality_reviewer")
P4_ROLES = ("cs", "cm", "pm", "bo", "io", "qr", "vo", "tr", "fo", "fa", "dh", "pa", "sa", "au", "oc")
PRODUCTS = ("regular", "instant")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _set_role_check(values: tuple[str, ...]) -> None:
    with op.batch_alter_table("staff_role_grants", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_staff_role_grants_role_valid"), type_="check")
        batch.create_check_constraint("role_valid", _in("role", values))


def upgrade() -> None:
    with op.batch_alter_table("service_area_pincodes", naming_convention=NAMING) as batch:
        batch.add_column(sa.Column("area_names", sa.JSON(), nullable=False, server_default=sa.text("'[]'")))
        batch.add_column(sa.Column("pilot_daily_cap", sa.Integer(), nullable=True))
        batch.create_check_constraint("pilot_daily_cap_positive", "pilot_daily_cap IS NULL OR pilot_daily_cap > 0")
    with op.batch_alter_table("service_area_status_changes", naming_convention=NAMING) as batch:
        batch.add_column(sa.Column("daily_cap", sa.Integer(), nullable=True))
        batch.create_check_constraint("daily_cap_positive", "daily_cap IS NULL OR daily_cap > 0")

    op.create_table(
        "service_area_waitlist",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("pincode", sa.String(6), nullable=False),
        sa.Column("product", sa.String(16), nullable=False),
        sa.Column("customer_id", sa.String(64), nullable=False),
        sa.Column("consent_channel", sa.String(24), nullable=False),
        sa.Column("consent_purpose", sa.String(64), nullable=False),
        sa.Column("consent_text_version", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("product", PRODUCTS), name=op.f("ck_service_area_waitlist_product_valid")),
        sa.ForeignKeyConstraint(["pincode"], ["service_area_pincodes.pincode"],
                                name=op.f("fk_service_area_waitlist_pincode_service_area_pincodes"),
                                ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"],
                                name=op.f("fk_service_area_waitlist_customer_id_customers"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_service_area_waitlist")),
        sa.UniqueConstraint("pincode", "product", "customer_id", name=op.f("uq_service_area_waitlist_member")),
    )
    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("scope", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("key", sa.String(128), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("response", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_idempotency_records")),
        sa.UniqueConstraint("scope", "actor", "key", name=op.f("uq_idempotency_records_scope_actor_key")),
    )
    op.add_column("jobs", sa.Column("service_pincode", sa.String(6), nullable=True))
    op.create_index("ix_jobs_service_pincode_created_at", "jobs", ["service_pincode", "created_at"])
    _set_role_check(LEGACY_ROLES + P4_ROLES)


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0028 is refused: its data cannot be checked offline.")
    bind = op.get_bind()

    def count(sql: str) -> int:
        return bind.execute(sa.text(sql)).scalar_one()

    found = {
        "service_area_waitlist rows": count("SELECT COUNT(*) FROM service_area_waitlist"),
        "idempotency_records rows": count("SELECT COUNT(*) FROM idempotency_records"),
        "jobs with a service_pincode": count("SELECT COUNT(*) FROM jobs WHERE service_pincode IS NOT NULL"),
        "pincodes with a cap or area names": count(
            "SELECT COUNT(*) FROM service_area_pincodes WHERE pilot_daily_cap IS NOT NULL "
            "OR CAST(area_names AS TEXT) NOT IN ('[]', '')"),
        "status changes with a daily_cap": count(
            "SELECT COUNT(*) FROM service_area_status_changes WHERE daily_cap IS NOT NULL"),
        "grants of a P4 role": count(
            f"SELECT COUNT(*) FROM staff_role_grants WHERE role NOT IN ({', '.join(repr(r) for r in LEGACY_ROLES)})"),
    }
    found = {k: v for k, v in found.items() if v}
    if found:
        raise RuntimeError("Refusing to downgrade 0028: " + ", ".join(f"{v} {k}" for k, v in found.items())
                           + " would be lost.")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    _set_role_check(LEGACY_ROLES)
    op.drop_index("ix_jobs_service_pincode_created_at", table_name="jobs")
    if op.get_context().dialect.name == "postgresql":
        op.drop_column("jobs", "service_pincode")
    else:  # native DROP COLUMN (SQLite >= 3.35): no table rebuild, so no CHECK constraint of jobs is lost
        op.execute("ALTER TABLE jobs DROP COLUMN service_pincode")
    op.drop_table("idempotency_records")
    op.drop_table("service_area_waitlist")
    with op.batch_alter_table("service_area_status_changes", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_service_area_status_changes_daily_cap_positive"), type_="check")
        batch.drop_column("daily_cap")
    with op.batch_alter_table("service_area_pincodes", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_service_area_pincodes_pilot_daily_cap_positive"), type_="check")
        batch.drop_column("pilot_daily_cap")
        batch.drop_column("area_names")
