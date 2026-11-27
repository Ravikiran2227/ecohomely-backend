"""T-I - support tickets (contract E-124/E-125). Two new tables, nothing else changes.

- `support_tickets`: a ticket raised by a customer or a partner (or by staff on a customer's behalf), with its SLA due times;
- `ticket_messages`: the conversation (the owner's and staff replies).

Downgrade is refused while any ticket exists (the conversation and its audit value would be lost) and always offline.

Revision ID: 0040_t_support_tickets
Revises: 0039_t_m3_extras_ratings_refunds
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0040_t_support_tickets"
down_revision: Union[str, None] = "0039_t_m3_extras_ratings_refunds"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CATEGORIES = ("booking", "payment", "refund", "safety", "partner_conduct", "customer_conduct", "account", "mpin_reset", "other")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "support_tickets",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("owner_type", sa.String(8), nullable=False),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), sa.ForeignKey(
            "jobs.id", ondelete="RESTRICT", name=op.f("fk_support_tickets_job_id_jobs")), nullable=True),
        sa.Column("category", sa.String(24), nullable=False),
        sa.Column("subject", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("assignee_id", sa.String(64), nullable=True),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("first_response_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolution_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_response_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_type", "owner_id", "idempotency_key", name="uq_support_tickets_owner_key"),
        sa.CheckConstraint(_in("category", CATEGORIES), name=op.f("ck_support_tickets_category_valid")),
        sa.CheckConstraint(_in("status", ("open", "pending", "resolved", "closed")),
                           name=op.f("ck_support_tickets_status_valid")),
        sa.CheckConstraint(_in("owner_type", ("customer", "partner")), name=op.f("ck_support_tickets_owner_type_valid")),
    )
    op.create_index("ix_support_tickets_status_created_at", "support_tickets", ["status", "created_at"])
    op.create_index("ix_support_tickets_owner", "support_tickets", ["owner_type", "owner_id"])

    op.create_table(
        "ticket_messages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey(
            "support_tickets.id", ondelete="RESTRICT", name=op.f("fk_ticket_messages_ticket_id_support_tickets")),
            nullable=False),
        sa.Column("author_type", sa.String(8), nullable=False),
        sa.Column("author_id", sa.String(64), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("author_type", ("customer", "partner", "staff")),
                           name=op.f("ck_ticket_messages_author_type_valid")),
    )
    op.create_index("ix_ticket_messages_ticket_id_id", "ticket_messages", ["ticket_id", "id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0040 is refused: its data cannot be checked offline.")
    count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM support_tickets")).scalar_one()
    if count:
        raise RuntimeError(f"Refusing to downgrade 0040: {count} support ticket(s) would be lost.")
    op.drop_index("ix_ticket_messages_ticket_id_id", table_name="ticket_messages")
    op.drop_table("ticket_messages")
    op.drop_index("ix_support_tickets_owner", table_name="support_tickets")
    op.drop_index("ix_support_tickets_status_created_at", table_name="support_tickets")
    op.drop_table("support_tickets")
