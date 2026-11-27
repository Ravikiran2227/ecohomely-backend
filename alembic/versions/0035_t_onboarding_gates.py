"""T-M2b - onboarding gates, the KYC upload store records, the minimal trial record and approved service pincodes.

New tables (no data change to existing ones except one nullable column):

- `kyc_uploads` (E-04): metadata of the partner's KYC files (the files live in the KYC storage port, never here), with the
  retention date;
- `worker_gate_decisions` (contract S1): who decided gates 1, 3, 5, 6 for a partner (the latest row of a gate is its
  result); the three-person rule for gates 3, 5, 6 is enforced in the service;
- `worker_subscriptions` (E-10/E-11): the Solo trial record gate 4 needs (billing is after the MVP);
- `worker_service_pincodes` (E-03): the pincodes Operations approved for a partner; read by the activation gate and by
  dispatch;
- `worker_kyc_documents.upload_id` (nullable): the verified upload a document is bound to.

Downgrade is refused while any of these tables holds rows or any document is bound to an upload (that audit information
would be lost), and always offline.

Revision ID: 0035_t_onboarding_gates
Revises: 0034_t_partner_pincodes
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0035_t_onboarding_gates"
down_revision: Union[str, None] = "0034_t_partner_pincodes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("worker_service_pincodes", "worker_subscriptions", "worker_gate_decisions", "kyc_uploads")
UPLOAD_STATUSES = ("pending", "verified", "rejected", "deleted")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "kyc_uploads",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("application_id", sa.String(64), sa.ForeignKey(
            "worker_applications.id", ondelete="RESTRICT",
            name=op.f("fk_kyc_uploads_application_id_worker_applications")), nullable=False),
        sa.Column("doc_type", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("declared_content_type", sa.String(32), nullable=False),
        sa.Column("declared_size_bytes", sa.Integer(), nullable=False),
        sa.Column("content_type", sa.String(32), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("storage_key", sa.String(300), nullable=False),
        sa.Column("encrypted", sa.Boolean(), nullable=False),
        sa.Column("rejected_reason", sa.String(40), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retain_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_in("status", UPLOAD_STATUSES), name=op.f("ck_kyc_uploads_status_valid")),
        sa.CheckConstraint("declared_size_bytes > 0", name=op.f("ck_kyc_uploads_declared_size_positive")),
        sa.CheckConstraint("status != 'verified' OR (sha256 IS NOT NULL AND size_bytes IS NOT NULL "
                           "AND retain_until IS NOT NULL)", name=op.f("ck_kyc_uploads_verified_has_proof")),
    )
    op.create_index("ix_kyc_uploads_application_id", "kyc_uploads", ["application_id"])
    op.create_index("ix_kyc_uploads_retain_until", "kyc_uploads", ["retain_until"])

    op.create_table(
        "worker_gate_decisions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("auth_subject", sa.String(128), nullable=False),
        sa.Column("gate", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(8), nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=False),
        sa.Column("role", sa.String(8), nullable=False),
        sa.Column("reason_code", sa.String(100), nullable=True),
        sa.Column("reference", sa.String(128), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("gate IN (1, 3, 5, 6)", name=op.f("ck_worker_gate_decisions_gate_valid")),
        sa.CheckConstraint(_in("outcome", ("passed", "failed")), name=op.f("ck_worker_gate_decisions_outcome_valid")),
    )
    op.create_index("ix_worker_gate_decisions_subject_gate_id", "worker_gate_decisions",
                    ["auth_subject", "gate", "id"])

    op.create_table(
        "worker_subscriptions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("auth_subject", sa.String(128), nullable=False),
        sa.Column("worker_id", sa.String(64), sa.ForeignKey(
            "workers.id", ondelete="RESTRICT", name=op.f("fk_worker_subscriptions_worker_id_workers")), nullable=True),
        sa.Column("plan", sa.String(8), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("trial_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("trial_ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("auth_subject", name=op.f("uq_worker_subscriptions_auth_subject")),
        sa.CheckConstraint(_in("plan", ("solo", "team")), name=op.f("ck_worker_subscriptions_plan_valid")),
        sa.CheckConstraint(_in("status", ("trial", "active", "expired")),
                           name=op.f("ck_worker_subscriptions_status_valid")),
    )

    op.create_table(
        "worker_service_pincodes",
        sa.Column("worker_id", sa.String(64), sa.ForeignKey(
            "workers.id", ondelete="RESTRICT", name=op.f("fk_worker_service_pincodes_worker_id_workers")),
            nullable=False),
        sa.Column("pincode", sa.String(6), sa.ForeignKey(
            "service_area_pincodes.pincode", ondelete="RESTRICT",
            name=op.f("fk_worker_service_pincodes_pincode_service_area_pincodes")), nullable=False),
        sa.Column("approved_by", sa.String(64), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("worker_id", "pincode", name=op.f("pk_worker_service_pincodes")),
    )
    op.create_index("ix_worker_service_pincodes_pincode", "worker_service_pincodes", ["pincode"])

    op.add_column("worker_kyc_documents", sa.Column("upload_id", sa.String(64), nullable=True))


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0035 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    held = {table: bind.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one() for table in TABLES}
    bound = bind.execute(sa.text("SELECT COUNT(*) FROM worker_kyc_documents WHERE upload_id IS NOT NULL")).scalar_one()
    if bound or any(held.values()):
        raise RuntimeError(f"Refusing to downgrade 0035: {held} rows and {bound} bound documents would be lost.")
    with op.batch_alter_table("worker_kyc_documents") as batch:
        batch.drop_column("upload_id")
    op.drop_index("ix_worker_service_pincodes_pincode", table_name="worker_service_pincodes")
    op.drop_table("worker_service_pincodes")
    op.drop_table("worker_subscriptions")
    op.drop_index("ix_worker_gate_decisions_subject_gate_id", table_name="worker_gate_decisions")
    op.drop_table("worker_gate_decisions")
    op.drop_index("ix_kyc_uploads_retain_until", table_name="kyc_uploads")
    op.drop_index("ix_kyc_uploads_application_id", table_name="kyc_uploads")
    op.drop_table("kyc_uploads")
