"""Instant Cycle 3 — operational features (Owner-approved). Additive only.

`docs/instant_cycle3_contract.md`: OTP (§2), device tokens and the
notification outbox (§3), priced extra work with customer approval (§4),
the automated-dispatch audit (§5), worker onboarding / KYC (§6).

New tables only. No existing table, column or constraint changes, so every
existing row, response and Regular Services path is untouched:
`job_otps`, `device_tokens`, `notifications`, `extra_work_items`,
`extra_work_events` (append-only), `dispatch_attempts` (append-only),
`worker_applications`, `worker_kyc_documents`,
`worker_application_events` (append-only).

Append-only tables use the 0023 trigger function on PostgreSQL and
BEFORE UPDATE/DELETE triggers on SQLite.

Downgrade is refused while any Cycle 3 table holds a row (OTP audit,
notifications, money proposals, dispatch audit and KYC review history would
be lost), and always offline (that can't be checked).

Revision ID: 0025_instant_cycle3
Revises: 0024_instant_batch_a
Create Date: 2026-11-11
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0025_instant_cycle3"
down_revision: Union[str, None] = "0024_instant_batch_a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PG_FUNCTION = "ecohomely_refuse_audit_change"  # created by 0023
APPEND_ONLY = ("extra_work_events", "dispatch_attempts", "worker_application_events")
# Children first: the order tables are dropped in (and checked for rows).
TABLES = ("job_otps", "notifications", "device_tokens", "extra_work_events", "extra_work_items",
          "dispatch_attempts", "worker_application_events", "worker_kyc_documents", "worker_applications")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _append_only(table: str) -> None:
    if _is_postgresql():
        op.execute(f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {PG_FUNCTION}()")
        op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {PG_FUNCTION}()")
    else:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER trg_{table}_no_{action.lower()} BEFORE {action} ON {table} "
                       f"BEGIN SELECT RAISE(ABORT, '{table} is append-only: {action} is not allowed'); END")


def _drop_append_only(table: str) -> None:
    if _is_postgresql():
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}")
    else:
        for action in ("update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_{action}")


def _ts(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "job_otps",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("issued_by_customer_id", sa.String(64), nullable=False),
        _ts("expires_at"), _ts("verified_at", True),
        sa.Column("verified_by_worker_id", sa.String(64), nullable=True),
        _ts("created_at"), _ts("updated_at"),
        sa.CheckConstraint(_in("purpose", ("start", "completion")), name=op.f("ck_job_otps_purpose_valid")),
        sa.CheckConstraint(_in("status", ("active", "verified", "superseded", "locked")),
                           name=op.f("ck_job_otps_status_valid")),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_job_otps_attempts_non_negative")),
        sa.CheckConstraint("(status = 'verified') = (verified_at IS NOT NULL)",
                           name=op.f("ck_job_otps_verification_recorded")),
        sa.CheckConstraint("status != 'verified' OR verified_by_worker_id IS NOT NULL",
                           name=op.f("ck_job_otps_verifier_identified")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_job_otps_job_id_jobs"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_otps")),
    )
    op.create_index("ix_job_otps_job_id_purpose_created_at", "job_otps", ["job_id", "purpose", "created_at"])
    op.create_index("uq_job_otps_active", "job_otps", ["job_id", "purpose"], unique=True,
                    postgresql_where=sa.text("status = 'active'"), sqlite_where=sa.text("status = 'active'"))

    op.create_table(
        "device_tokens",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("owner_type", sa.String(16), nullable=False),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("platform", sa.String(8), nullable=False),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        _ts("last_seen_at"), _ts("created_at"), _ts("updated_at"),
        sa.CheckConstraint(_in("owner_type", ("customer", "worker")), name=op.f("ck_device_tokens_owner_type_valid")),
        sa.CheckConstraint(_in("platform", ("android", "ios", "web")), name=op.f("ck_device_tokens_platform_valid")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_device_tokens")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_device_tokens_token_hash")),
    )
    op.create_index("ix_device_tokens_owner", "device_tokens", ["owner_type", "owner_id", "active"])

    op.create_table(
        "notifications",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("recipient_type", sa.String(16), nullable=False),
        sa.Column("recipient_id", sa.String(64), nullable=False),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("body", sa.String(500), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=True),
        sa.Column("offer_id", sa.String(64), nullable=True),
        sa.Column("data", sa.JSON(), nullable=True),
        sa.Column("delivery_status", sa.String(16), nullable=False),
        sa.Column("delivery_provider", sa.String(16), nullable=True),
        sa.Column("delivery_attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(200), nullable=True),
        _ts("delivered_at", True), _ts("read_at", True), _ts("created_at"), _ts("updated_at"),
        sa.CheckConstraint(_in("recipient_type", ("customer", "worker")),
                           name=op.f("ck_notifications_recipient_type_valid")),
        sa.CheckConstraint(_in("category", ("offer_new", "offer_expired", "booking_update", "booking_cancelled",
                                            "job_cancelled", "extra_work_proposed", "extra_work_decided")),
                           name=op.f("ck_notifications_category_valid")),
        sa.CheckConstraint(_in("delivery_status", ("pending", "simulated", "sent", "failed", "no_device")),
                           name=op.f("ck_notifications_delivery_status_valid")),
        sa.CheckConstraint("delivery_attempts >= 0", name=op.f("ck_notifications_delivery_attempts_non_negative")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_notifications_job_id_jobs"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notifications")),
    )
    op.create_index("ix_notifications_recipient_created_at", "notifications",
                    ["recipient_type", "recipient_id", "created_at"])
    op.create_index("ix_notifications_delivery_status_created_at", "notifications", ["delivery_status", "created_at"])

    op.create_table(
        "extra_work_items",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("gst_rate_bps", sa.Integer(), nullable=False),
        sa.Column("gst_minor", sa.BigInteger(), nullable=False),
        sa.Column("total_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("charge_status", sa.String(16), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        _ts("decided_at", True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        _ts("created_at"), _ts("updated_at"),
        sa.CheckConstraint(_in("status", ("proposed", "approved", "declined", "withdrawn")),
                           name=op.f("ck_extra_work_items_status_valid")),
        sa.CheckConstraint(_in("charge_status", ("not_collected",)), name=op.f("ck_extra_work_items_charge_status_valid")),
        sa.CheckConstraint("amount_minor > 0 AND gst_minor >= 0 AND total_minor = amount_minor + gst_minor",
                           name=op.f("ck_extra_work_items_amounts_consistent")),
        sa.CheckConstraint("gst_rate_bps >= 0 AND gst_rate_bps <= 10000", name=op.f("ck_extra_work_items_gst_rate_valid")),
        sa.CheckConstraint("(status IN ('approved', 'declined')) = (decided_at IS NOT NULL)",
                           name=op.f("ck_extra_work_items_decision_recorded")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_extra_work_items_job_id_jobs"),
                                ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name=op.f("fk_extra_work_items_worker_id_workers"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_extra_work_items")),
        sa.UniqueConstraint("worker_id", "idempotency_key", name="uq_extra_work_items_worker_id_idempotency_key"),
    )
    op.create_index("ix_extra_work_items_job_id", "extra_work_items", ["job_id"])
    op.create_index("ix_extra_work_items_status_created_at", "extra_work_items", ["status", "created_at"])
    op.create_index("uq_extra_work_items_one_proposed", "extra_work_items", ["job_id"], unique=True,
                    postgresql_where=sa.text("status = 'proposed'"), sqlite_where=sa.text("status = 'proposed'"))

    op.create_table(
        "extra_work_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("item_id", sa.String(64), nullable=False),
        sa.Column("event_type", sa.String(16), nullable=False),
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("details", sa.JSON(), nullable=True),
        _ts("created_at"),
        sa.CheckConstraint(_in("event_type", ("proposed", "approved", "declined", "withdrawn")),
                           name=op.f("ck_extra_work_events_event_type_valid")),
        sa.CheckConstraint(_in("actor_type", ("worker", "customer")), name=op.f("ck_extra_work_events_actor_type_valid")),
        sa.ForeignKeyConstraint(["item_id"], ["extra_work_items.id"],
                                name=op.f("fk_extra_work_events_item_id_extra_work_items"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_extra_work_events")),
    )
    op.create_index("ix_extra_work_events_item_id_id", "extra_work_events", ["item_id", "id"])

    op.create_table(
        "dispatch_attempts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=True),
        sa.Column("offer_id", sa.String(64), nullable=True),
        sa.Column("reason", sa.String(64), nullable=True),
        _ts("created_at"),
        sa.CheckConstraint(_in("outcome", ("offered", "no_candidate", "skipped", "failed")),
                           name=op.f("ck_dispatch_attempts_outcome_valid")),
        sa.CheckConstraint("outcome != 'offered' OR (worker_id IS NOT NULL AND offer_id IS NOT NULL)",
                           name=op.f("ck_dispatch_attempts_offer_recorded")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_dispatch_attempts_job_id_jobs"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dispatch_attempts")),
    )
    op.create_index("ix_dispatch_attempts_job_id_id", "dispatch_attempts", ["job_id", "id"])
    op.create_index("ix_dispatch_attempts_outcome_created_at", "dispatch_attempts", ["outcome", "created_at"])

    op.create_table(
        "worker_applications",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("auth_subject", sa.String(128), nullable=False),
        sa.Column("phone", sa.String(32), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("service_categories", sa.JSON(), nullable=False),
        sa.Column("preferred_area", sa.String(100), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.String(64), nullable=True),
        _ts("reviewed_at", True),
        sa.Column("worker_id", sa.String(64), nullable=True),
        _ts("created_at"), _ts("updated_at"),
        sa.CheckConstraint(_in("status", ("submitted", "under_review", "approved", "rejected")),
                           name=op.f("ck_worker_applications_status_valid")),
        sa.CheckConstraint("status != 'rejected' OR decision_reason IS NOT NULL",
                           name=op.f("ck_worker_applications_rejection_has_reason")),
        sa.CheckConstraint("(status = 'approved') = (worker_id IS NOT NULL)",
                           name=op.f("ck_worker_applications_approval_creates_worker")),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name=op.f("fk_worker_applications_worker_id_workers"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_applications")),
    )
    op.create_index("ix_worker_applications_status_created_at", "worker_applications", ["status", "created_at"])
    op.create_index("uq_worker_applications_open_subject", "worker_applications", ["auth_subject"], unique=True,
                    postgresql_where=sa.text("status IN ('submitted', 'under_review')"),
                    sqlite_where=sa.text("status IN ('submitted', 'under_review')"))

    op.create_table(
        "worker_kyc_documents",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("application_id", sa.String(64), nullable=False),
        sa.Column("doc_type", sa.String(16), nullable=False),
        sa.Column("number_last4", sa.String(4), nullable=True),
        sa.Column("declaration", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("verified_by", sa.String(64), nullable=True),
        _ts("verified_at", True), _ts("created_at"), _ts("updated_at"),
        sa.CheckConstraint(_in("doc_type", ("aadhaar", "pan", "bank", "photo")),
                           name=op.f("ck_worker_kyc_documents_doc_type_valid")),
        sa.CheckConstraint(_in("status", ("submitted", "verified", "rejected")),
                           name=op.f("ck_worker_kyc_documents_status_valid")),
        sa.CheckConstraint("number_last4 IS NULL OR length(number_last4) = 4",
                           name=op.f("ck_worker_kyc_documents_last4_only")),
        sa.CheckConstraint("status != 'rejected' OR decision_reason IS NOT NULL",
                           name=op.f("ck_worker_kyc_documents_rejection_has_reason")),
        sa.ForeignKeyConstraint(["application_id"], ["worker_applications.id"],
                                name=op.f("fk_worker_kyc_documents_application_id_worker_applications"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_kyc_documents")),
        sa.UniqueConstraint("application_id", "doc_type", name="uq_worker_kyc_documents_application_id_doc_type"),
    )

    op.create_table(
        "worker_application_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("application_id", sa.String(64), nullable=False),
        sa.Column("event_type", sa.String(24), nullable=False),
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(128), nullable=False),
        sa.Column("details", sa.JSON(), nullable=True),
        _ts("created_at"),
        sa.CheckConstraint(_in("event_type", ("submitted", "document_submitted", "review_started", "document_verified",
                                              "document_rejected", "approved", "rejected")),
                           name=op.f("ck_worker_application_events_event_type_valid")),
        sa.CheckConstraint(_in("actor_type", ("applicant", "operations")),
                           name=op.f("ck_worker_application_events_actor_type_valid")),
        sa.ForeignKeyConstraint(["application_id"], ["worker_applications.id"],
                                name=op.f("fk_worker_application_events_application_id_worker_applications"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_application_events")),
    )
    op.create_index("ix_worker_application_events_application_id_id", "worker_application_events",
                    ["application_id", "id"])

    for table in APPEND_ONLY:
        _append_only(table)


def _refuse_if_cycle3_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0025 is refused: Cycle 3 data cannot be checked offline.")
    bind = op.get_bind()
    found = {t: n for t in TABLES if (n := bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one())}
    if found:
        listed = ", ".join(f"{n} row(s) in {t}" for t, n in found.items())
        raise RuntimeError(f"Refusing to downgrade 0025: {listed} would be lost (OTP, notification, extra-work, "
                           f"dispatch and KYC audit records).")


def downgrade() -> None:
    _refuse_if_cycle3_data()  # first: a refusal changes nothing
    for table in APPEND_ONLY:
        _drop_append_only(table)
    for table in TABLES:
        op.drop_table(table)  # indexes and constraints go with the table
