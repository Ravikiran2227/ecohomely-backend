"""Evidence storage core (Phase 2.5B). Additive only.

- `evidence_uploads`: server-controlled upload lifecycle and metadata
  (status, storage key, size, dimensions, SHA-256 of the stored JPEG and of
  the uploaded bytes). Unique client upload id per job and worker; at most
  one VERIFIED upload per job with the same processed content (U3).
- `evidence_access_log`: append-only audit of upload outcomes and signed
  reads, separate from `job_events` (whose event types are unchanged).
- `evidence_legal_holds`: schema only; no API or deletion job exists.
- `job_evidence.evidence_upload_id`: nullable link to a verified upload
  (unique), with a CHECK that a linked item's reference is exactly
  `evidence:<upload id>`. Existing rows keep their references (NULL link);
  nothing is backfilled or rewritten.

Downgrade refuses while any upload, audit row, legal hold or linked
evidence exists: removing them would lose evidence or its audit trail.
Offline (--sql) the data can't be checked, so an offline downgrade is
refused.

Revision ID: 0017_evidence_storage
Revises: 0016_re_clean_follow_up
Create Date: 2026-10-14
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0017_evidence_storage"
down_revision: Union[str, None] = "0016_re_clean_follow_up"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
EVIDENCE_TYPES = ("before", "after", "other")
UPLOAD_STATUSES = ("pending", "verified", "rejected", "expired", "deleting", "deleted")
CONTENT_TYPES = ("image/jpeg", "image/png")
AUDIT_ACTIONS = ("upload_intent_issued", "upload_verified", "upload_rejected", "upload_expired",
                 "signed_read_issued")
AUDIT_ACTOR_TYPES = ("worker", "quality_reviewer", "operations", "system")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "evidence_uploads",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("evidence_type", sa.String(16), nullable=False),
        sa.Column("client_upload_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("declared_content_type", sa.String(32), nullable=False),
        sa.Column("declared_size_bytes", sa.Integer(), nullable=False),
        sa.Column("incoming_key", sa.String(300), nullable=False),
        sa.Column("storage_key", sa.String(300), nullable=True),
        sa.Column("content_type", sa.String(32), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("width_px", sa.Integer(), nullable=True),
        sa.Column("height_px", sa.Integer(), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("source_sha256", sa.String(64), nullable=True),
        sa.Column("source_format", sa.String(8), nullable=True),
        sa.Column("rejected_reason", sa.String(32), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evidence_uploads")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_evidence_uploads_job_id_jobs"),
                                ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name=op.f("fk_evidence_uploads_worker_id_workers"),
                                ondelete="RESTRICT"),
        sa.CheckConstraint(_in("evidence_type", EVIDENCE_TYPES), name=op.f("ck_evidence_uploads_type_valid")),
        sa.CheckConstraint(_in("status", UPLOAD_STATUSES), name=op.f("ck_evidence_uploads_status_valid")),
        sa.CheckConstraint(_in("declared_content_type", CONTENT_TYPES),
                           name=op.f("ck_evidence_uploads_declared_content_type_valid")),
        sa.CheckConstraint("declared_size_bytes > 0", name=op.f("ck_evidence_uploads_declared_size_positive")),
        sa.CheckConstraint(
            "status <> 'verified' OR (storage_key IS NOT NULL AND content_type IS NOT NULL "
            "AND size_bytes IS NOT NULL AND width_px IS NOT NULL AND height_px IS NOT NULL "
            "AND sha256 IS NOT NULL AND source_sha256 IS NOT NULL AND verified_at IS NOT NULL)",
            name=op.f("ck_evidence_uploads_verified_complete")),
        sa.CheckConstraint("(status = 'rejected') = (rejected_reason IS NOT NULL)",
                           name=op.f("ck_evidence_uploads_rejected_has_reason")),
        sa.CheckConstraint("status NOT IN ('deleting', 'deleted') OR deleted_at IS NOT NULL",
                           name=op.f("ck_evidence_uploads_deleted_has_time")),
    )
    op.create_index("uq_evidence_uploads_client_upload_id", "evidence_uploads",
                    ["job_id", "worker_id", "client_upload_id"], unique=True)
    op.create_index("uq_evidence_uploads_job_id_sha256", "evidence_uploads", ["job_id", "sha256"], unique=True,
                    postgresql_where=sa.text("status = 'verified'"), sqlite_where=sa.text("status = 'verified'"))
    op.create_index("ix_evidence_uploads_job_id_status", "evidence_uploads", ["job_id", "status"])
    op.create_index("ix_evidence_uploads_job_id_source_sha256", "evidence_uploads", ["job_id", "source_sha256"])
    op.create_index("ix_evidence_uploads_status_expires_at", "evidence_uploads", ["status", "expires_at"])

    op.create_table(
        "evidence_access_log",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("upload_id", sa.String(64), nullable=True),
        sa.Column("evidence_id", sa.String(64), nullable=True),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("actor_type", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evidence_access_log")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_evidence_access_log_job_id_jobs"),
                                ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["upload_id"], ["evidence_uploads.id"],
                                name=op.f("fk_evidence_access_log_upload_id_evidence_uploads"), ondelete="RESTRICT"),
        sa.CheckConstraint(_in("action", AUDIT_ACTIONS), name=op.f("ck_evidence_access_log_action_valid")),
        sa.CheckConstraint(_in("actor_type", AUDIT_ACTOR_TYPES), name=op.f("ck_evidence_access_log_actor_type_valid")),
        sa.CheckConstraint("actor_type = 'system' OR actor_id IS NOT NULL",
                           name=op.f("ck_evidence_access_log_actor_identified")),
    )
    op.create_index("ix_evidence_access_log_job_id_created_at", "evidence_access_log", ["job_id", "created_at", "id"])
    op.create_index("ix_evidence_access_log_upload_id", "evidence_access_log", ["upload_id"])

    op.create_table(
        "evidence_legal_holds",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=True),
        sa.Column("customer_id", sa.String(64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("placed_by_staff_id", sa.String(64), nullable=False),
        sa.Column("placed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_by_staff_id", sa.String(64), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("release_reason", sa.Text(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evidence_legal_holds")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_evidence_legal_holds_job_id_jobs"),
                                ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"],
                                name=op.f("fk_evidence_legal_holds_customer_id_customers"), ondelete="RESTRICT"),
        sa.CheckConstraint("(job_id IS NULL) <> (customer_id IS NULL)", name=op.f("ck_evidence_legal_holds_one_scope")),
        sa.CheckConstraint("(released_at IS NULL) = (released_by_staff_id IS NULL)",
                           name=op.f("ck_evidence_legal_holds_release_recorded")),
        sa.CheckConstraint("released_at IS NULL OR release_reason IS NOT NULL",
                           name=op.f("ck_evidence_legal_holds_release_has_reason")),
    )
    op.create_index("ix_evidence_legal_holds_job_id", "evidence_legal_holds", ["job_id"])
    op.create_index("ix_evidence_legal_holds_customer_id", "evidence_legal_holds", ["customer_id"])

    with op.batch_alter_table("job_evidence") as batch:
        batch.add_column(sa.Column("evidence_upload_id", sa.String(64), nullable=True))
        batch.create_foreign_key(op.f("fk_job_evidence_evidence_upload_id_evidence_uploads"), "evidence_uploads",
                                 ["evidence_upload_id"], ["id"], ondelete="RESTRICT")
        batch.create_check_constraint(op.f("ck_job_evidence_upload_reference"),
                                      "evidence_upload_id IS NULL OR reference = 'evidence:' || evidence_upload_id")
    op.create_index("uq_job_evidence_evidence_upload_id", "job_evidence", ["evidence_upload_id"], unique=True)


def _refuse_if_evidence_data() -> None:
    """Uploads, their audit, holds and linked evidence are never dropped:
    refused before any change."""
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0017 is refused: evidence data cannot be checked offline.")
    bind = op.get_bind()
    counts = {
        "upload(s)": "SELECT COUNT(*) FROM evidence_uploads",
        "audit row(s)": "SELECT COUNT(*) FROM evidence_access_log",
        "legal hold(s)": "SELECT COUNT(*) FROM evidence_legal_holds",
        "linked evidence item(s)": "SELECT COUNT(*) FROM job_evidence WHERE evidence_upload_id IS NOT NULL",
    }
    found = {name: bind.execute(sa.text(sql)).scalar_one() for name, sql in counts.items()}
    if any(found.values()):
        summary = ", ".join(f"{n} {name}" for name, n in found.items() if n)
        raise RuntimeError(f"Refusing to downgrade 0017: {summary} exist; removing them would lose evidence "
                           f"or its audit trail.")


def downgrade() -> None:
    _refuse_if_evidence_data()  # first: a refusal changes nothing
    op.drop_index("uq_job_evidence_evidence_upload_id", table_name="job_evidence")
    with op.batch_alter_table("job_evidence") as batch:
        batch.drop_constraint(op.f("ck_job_evidence_upload_reference"), type_="check")
        batch.drop_constraint(op.f("fk_job_evidence_evidence_upload_id_evidence_uploads"), type_="foreignkey")
        batch.drop_column("evidence_upload_id")
    op.drop_index("ix_evidence_legal_holds_customer_id", table_name="evidence_legal_holds")
    op.drop_index("ix_evidence_legal_holds_job_id", table_name="evidence_legal_holds")
    op.drop_table("evidence_legal_holds")
    op.drop_index("ix_evidence_access_log_upload_id", table_name="evidence_access_log")
    op.drop_index("ix_evidence_access_log_job_id_created_at", table_name="evidence_access_log")
    op.drop_table("evidence_access_log")
    op.drop_index("ix_evidence_uploads_status_expires_at", table_name="evidence_uploads")
    op.drop_index("ix_evidence_uploads_job_id_source_sha256", table_name="evidence_uploads")
    op.drop_index("ix_evidence_uploads_job_id_status", table_name="evidence_uploads")
    op.drop_index("uq_evidence_uploads_job_id_sha256", table_name="evidence_uploads")
    op.drop_index("uq_evidence_uploads_client_upload_id", table_name="evidence_uploads")
    op.drop_table("evidence_uploads")
