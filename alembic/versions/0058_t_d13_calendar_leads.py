"""Handover v1.32 10P item 3 (department 13; NEW / RECONSTRUCTED, CR-T80, CR-T81) - content calendar and leads.

- `social_calendar_entries`: posts approved in Postiz, entered by hand (title, channels, planned time, status, agency,
  Postiz reference); no post text, media or secret.
- `marketing_leads`: people who asked to be contacted (consent required by a CHECK); the phone may be erased later
  (`phone_erased_at`); converted = linked to the customer account.

Downgrade is refused while any row exists, and always offline.

Revision ID: 0058_t_d13_calendar_leads
Revises: 0057_t_departments_13_14
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0058_t_d13_calendar_leads"
down_revision: Union[str, None] = "0057_t_departments_13_14"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("social_calendar_entries", "marketing_leads")
SOURCES = ("facebook", "instagram", "youtube", "linkedin", "x", "google_business", "website", "event", "referral",
           "phone", "other")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "social_calendar_entries",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("channels", sa.JSON(), nullable=False),
        sa.Column("planned_at", TZ, nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("agency_id", sa.String(40), sa.ForeignKey(
            "marketing_agencies.id", ondelete="RESTRICT", name=op.f("fk_social_calendar_entries_agency")),
            nullable=True),
        sa.Column("postiz_ref", sa.String(200), nullable=True),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint(_in("status", ("planned", "published", "cancelled")),
                           name=op.f("ck_social_calendar_entries_status_valid")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_social_calendar_entries_version_valid")),
    )
    op.create_index("ix_social_calendar_entries_planned", "social_calendar_entries", ["planned_at"])
    ck = "ck_marketing_leads_"
    op.create_table(
        "marketing_leads",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("phone_e164", sa.String(16), nullable=True),
        sa.Column("phone_erased_at", TZ, nullable=True),
        sa.Column("pincode", sa.String(6), nullable=True),
        sa.Column("service_interest", sa.String(100), nullable=True),
        sa.Column("consent_contact", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("customer_id", sa.String(64), sa.ForeignKey(
            "customers.id", ondelete="RESTRICT", name=op.f("fk_marketing_leads_customer")), nullable=True),
        sa.Column("close_reason", sa.String(64), nullable=True),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint(_in("source", SOURCES), name=op.f(ck + "source_valid")),
        sa.CheckConstraint(_in("status", ("new", "contacted", "converted", "closed")), name=op.f(ck + "status_valid")),
        sa.CheckConstraint("consent_contact = TRUE", name=op.f(ck + "consent_given")),
        sa.CheckConstraint("(status = 'converted') = (customer_id IS NOT NULL)", name=op.f(ck + "converted_linked")),
        sa.CheckConstraint("(status = 'closed') = (close_reason IS NOT NULL)", name=op.f(ck + "closed_reason")),
        sa.CheckConstraint("phone_e164 IS NOT NULL OR phone_erased_at IS NOT NULL", name=op.f(ck + "phone_or_erased")),
        sa.CheckConstraint("version >= 1", name=op.f(ck + "version_valid")),
    )
    op.create_index("ix_marketing_leads_status_created", "marketing_leads", ["status", "created_at"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0058 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0058: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    for table in reversed(TABLES):
        op.drop_table(table)
