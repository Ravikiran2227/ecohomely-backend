"""Marketing step 2 (handover 10N, contract 17.5, GRW-SOC-001) - the agency access register.

- `marketing_agencies`: agency, contract start/end, contact (masked in lists).
- `agency_people`: name, Postiz username, channels, from/to, status (no_access .. revoked); never a credential.
- `agency_access_grants`: MK proposes, a different person (the head of D8) decides; one pending per person.
- `agency_access_reviews`: the monthly offboarding checklist.
- `agency_access_notices`: each reminder / alert recorded once per subject, kind and day (mock notifier).

Downgrade is refused while any row exists, and always offline.

Revision ID: 0055_t_agency_register
Revises: 0054_t_marketing_roles
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0055_t_agency_register"
down_revision: Union[str, None] = "0054_t_marketing_roles"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("marketing_agencies", "agency_people", "agency_access_grants", "agency_access_reviews",
          "agency_access_notices")
STATUSES = ("no_access", "grant_pending", "grant_approved", "active", "revoke_pending", "expired_revoke_pending",
            "revoked")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "marketing_agencies",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("contract_start", sa.Date(), nullable=False),
        sa.Column("contract_end", sa.Date(), nullable=False),
        sa.Column("contact_name", sa.String(200), nullable=False),
        sa.Column("contact_email", sa.String(254), nullable=True),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("revoked_all_at", TZ, nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint("contract_end >= contract_start", name=op.f("ck_marketing_agencies_contract_valid")),
    )
    op.create_table(
        "agency_people",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("agency_id", sa.String(40), sa.ForeignKey(
            "marketing_agencies.id", ondelete="RESTRICT", name=op.f("fk_agency_people_agency_id_marketing_agencies")),
            nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("postiz_username", sa.String(100), nullable=False),
        sa.Column("channels", sa.JSON(), nullable=False),
        sa.Column("from_date", sa.Date(), nullable=False),
        sa.Column("to_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("revoke_reason", sa.String(16), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint(_in("status", STATUSES), name=op.f("ck_agency_people_status_valid")),
        sa.CheckConstraint("to_date >= from_date", name=op.f("ck_agency_people_dates_valid")),
        sa.CheckConstraint("revoke_reason IS NULL OR " + _in("revoke_reason", (
            "offboarded", "contract_ended", "security", "other")), name=op.f("ck_agency_people_revoke_reason_valid")),
    )
    op.create_index("ix_agency_people_agency", "agency_people", ["agency_id"])
    op.create_index("ix_agency_people_status_to", "agency_people", ["status", "to_date"])
    op.create_table(
        "agency_access_grants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("person_id", sa.String(40), sa.ForeignKey(
            "agency_people.id", ondelete="RESTRICT", name=op.f("fk_agency_access_grants_person_id_agency_people")),
            nullable=False),
        sa.Column("channels", sa.JSON(), nullable=False),
        sa.Column("from_date", sa.Date(), nullable=False),
        sa.Column("to_date", sa.Date(), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("proposed_by", sa.String(64), nullable=False),
        sa.Column("proposed_at", TZ, nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", TZ, nullable=True),
        sa.Column("decision_note", sa.String(64), nullable=True),
        sa.CheckConstraint(_in("state", ("pending", "approved", "rejected", "withdrawn")),
                           name=op.f("ck_agency_access_grants_state_valid")),
        sa.CheckConstraint("to_date >= from_date", name=op.f("ck_agency_access_grants_dates_valid")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by",
                           name=op.f("ck_agency_access_grants_two_different_people")),
        sa.CheckConstraint("(state = 'pending') = (decided_at IS NULL)",
                           name=op.f("ck_agency_access_grants_decided_iff_closed")),
    )
    op.create_index("uq_agency_access_grants_pending", "agency_access_grants", ["person_id"], unique=True,
                    postgresql_where=sa.text("state = 'pending'"), sqlite_where=sa.text("state = 'pending'"))
    op.create_table(
        "agency_access_reviews",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("period", sa.String(7), nullable=False),
        sa.Column("checked_people", sa.JSON(), nullable=False),
        sa.Column("note", sa.String(500), nullable=False),
        sa.Column("reviewed_by", sa.String(64), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
    )
    op.create_index("ix_agency_access_reviews_period", "agency_access_reviews", ["period"])
    op.create_table(
        "agency_access_notices",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("subject", sa.String(40), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("due_on", sa.Date(), nullable=False),
        sa.Column("recipients", sa.String(64), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.CheckConstraint(_in("kind", ("end_7d", "end_1d", "expired", "revoke_alert", "review_missing")),
                           name=op.f("ck_agency_access_notices_kind_valid")),
    )
    op.create_index("uq_agency_access_notices_once", "agency_access_notices", ["subject", "kind", "due_on"],
                    unique=True)


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0055 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0055: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    for table in reversed(TABLES):
        op.drop_table(table)
