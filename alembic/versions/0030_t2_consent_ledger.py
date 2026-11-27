"""T2-M1 - consent ledger and notification channels. Additive only.

- `consent_records` (new): append-only consent decisions (COM-CNS-001; contract E-130, E-131). On PostgreSQL a
  trigger refuses every UPDATE (a decision is never edited; a change is a new row). DELETE stays possible for the
  future two-person customer deletion (erasure).
- Backfill: every existing `service_area_waitlist` row becomes an opt-in ledger row (`source = backfill`,
  `source_ref = waitlist:<id>`), so the ledger is complete from the start.
- `notifications`: `channel` (`push` default, `sms`), `recipient_last4` (SMS only); recipient types `staff` and
  `contact`; the contract section 5 categories; delivery status `suppressed` (no consent: never sent).

Downgrade is refused while any new data exists (a consent row that is not a backfill copy, an SMS row, a new
category, recipient type or status) and always offline.

Revision ID: 0030_t2_consent_ledger
Revises: 0029_payment_kinds_and_split
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0030_t2_consent_ledger"
down_revision: Union[str, None] = "0029_payment_kinds_and_split"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAMING = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
          "ck": "ck_%(table_name)s_%(constraint_name)s", "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
          "pk": "pk_%(table_name)s"}
OLD_RECIPIENTS = ("customer", "worker")
NEW_RECIPIENTS = OLD_RECIPIENTS + ("staff", "contact")
OLD_CATEGORIES = ("offer_new", "offer_expired", "booking_update", "booking_cancelled", "job_cancelled",
                  "extra_work_proposed", "extra_work_decided")
NEW_CATEGORIES = OLD_CATEGORIES + (
    "payment_received", "balance_due", "refund_processed", "partner_assigned", "partner_changed", "partner_arrived",
    "job_completed", "rating_request", "kyc_decision", "training_assigned", "assessment_result", "instant_activated",
    "trial_ending", "trial_expired", "payout_paid", "sos_alert", "stuck_job", "escalation", "sos_emergency_contact",
    "ticket_reply", "area_opened")
OLD_STATUSES = ("pending", "simulated", "sent", "failed", "no_device")
NEW_STATUSES = OLD_STATUSES + ("suppressed",)
CHANNELS = ("push", "sms")
SUBJECT_TYPES = ("customer", "worker")
SOURCES = ("app", "waitlist", "staff", "backfill")

APPEND_ONLY_FUNCTION = """
CREATE OR REPLACE FUNCTION consent_records_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'consent_records is append-only: record a new decision instead of editing one';
END;
$$ LANGUAGE plpgsql
"""
APPEND_ONLY_TRIGGER = ("CREATE TRIGGER trg_consent_records_append_only BEFORE UPDATE ON consent_records "
                       "FOR EACH ROW EXECUTE FUNCTION consent_records_append_only()")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _set_notification_checks(recipients: tuple[str, ...], categories: tuple[str, ...],
                             statuses: tuple[str, ...]) -> None:
    with op.batch_alter_table("notifications", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_notifications_recipient_type_valid"), type_="check")
        batch.drop_constraint(op.f("ck_notifications_category_valid"), type_="check")
        batch.drop_constraint(op.f("ck_notifications_delivery_status_valid"), type_="check")
        batch.create_check_constraint("recipient_type_valid", _in("recipient_type", recipients))
        batch.create_check_constraint("category_valid", _in("category", categories))
        batch.create_check_constraint("delivery_status_valid", _in("delivery_status", statuses))


def upgrade() -> None:
    op.create_table(
        "consent_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("subject_type", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("channel", sa.String(24), nullable=False),
        sa.Column("purpose", sa.String(64), nullable=False),
        sa.Column("opt_in", sa.Boolean(), nullable=False),
        sa.Column("text_version", sa.String(32), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("source_ref", sa.String(64), nullable=True),
        sa.Column("recorded_by", sa.String(128), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("subject_type", SUBJECT_TYPES), name=op.f("ck_consent_records_subject_type_valid")),
        sa.CheckConstraint(_in("source", SOURCES), name=op.f("ck_consent_records_source_valid")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_consent_records")),
    )
    op.create_index("ix_consent_records_subject_channel_purpose", "consent_records",
                    ["subject_type", "subject_id", "channel", "purpose", "id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute(APPEND_ONLY_FUNCTION)
        op.execute(APPEND_ONLY_TRIGGER)
    # The waitlist consent recorded before the ledger existed (contract CR-T6), oldest first.
    op.execute(
        "INSERT INTO consent_records (subject_type, subject_id, channel, purpose, opt_in, text_version, source, "
        "source_ref, recorded_by, recorded_at) "
        "SELECT 'customer', customer_id, LOWER(TRIM(consent_channel)), LOWER(TRIM(consent_purpose)), TRUE, "
        "TRIM(consent_text_version), 'backfill', 'waitlist:' || CAST(id AS VARCHAR(20)), 'customer:' || customer_id, "
        "created_at FROM service_area_waitlist ORDER BY id")

    with op.batch_alter_table("notifications", naming_convention=NAMING) as batch:
        batch.add_column(sa.Column("channel", sa.String(8), nullable=False, server_default="push"))
        batch.add_column(sa.Column("recipient_last4", sa.String(4), nullable=True))
        batch.create_check_constraint("channel_valid", _in("channel", CHANNELS))
    _set_notification_checks(NEW_RECIPIENTS, NEW_CATEGORIES, NEW_STATUSES)


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0030 is refused: its data cannot be checked offline.")
    bind = op.get_bind()

    def count(sql: str) -> int:
        return bind.execute(sa.text(sql)).scalar_one()

    found = {
        "consent decisions (other than the waitlist backfill)": count(
            "SELECT COUNT(*) FROM consent_records WHERE source <> 'backfill'"),
        "notifications on a new channel, recipient type, category or status": count(
            f"SELECT COUNT(*) FROM notifications WHERE channel <> 'push' OR recipient_last4 IS NOT NULL "
            f"OR NOT ({_in('recipient_type', OLD_RECIPIENTS)}) OR NOT ({_in('category', OLD_CATEGORIES)}) "
            f"OR NOT ({_in('delivery_status', OLD_STATUSES)})"),
    }
    found = {k: v for k, v in found.items() if v}
    if found:
        raise RuntimeError("Refusing to downgrade 0030: " + ", ".join(f"{v} {k}" for k, v in found.items())
                           + " would be lost.")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    _set_notification_checks(OLD_RECIPIENTS, OLD_CATEGORIES, OLD_STATUSES)
    with op.batch_alter_table("notifications", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_notifications_channel_valid"), type_="check")
        batch.drop_column("recipient_last4")
        batch.drop_column("channel")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_consent_records_append_only ON consent_records")
        op.execute("DROP FUNCTION IF EXISTS consent_records_append_only()")
    op.drop_index("ix_consent_records_subject_channel_purpose", table_name="consent_records")
    op.drop_table("consent_records")
