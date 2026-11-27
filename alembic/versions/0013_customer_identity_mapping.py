"""Customer identity mapping (Module 55E-2): `customers.auth_provider`,
`customers.auth_subject` (the Firebase UID — the authoritative external
identity) and `customers.phone_e164` (the verified phone at account
creation), all nullable.

- (`auth_provider`, `auth_subject`) unique where `auth_subject` is set;
- `phone_e164` unique where set;
- `auth_provider` is NULL or 'firebase', and set exactly when `auth_subject` is.

Existing customers (the Module 54 dev accounts) are untouched: all three stay
NULL. No identity is invented or migrated.

Downgrade limitation: a mapped identity cannot be stored under 0012. The
downgrade refuses while any customer has an auth subject or a phone, unless
run with `-x discard_customer_identity_mapping=true`, which drops the columns
and their data (explicitly destructive; the customers themselves are kept).
Offline (--sql) the data can't be checked, so the flag is required there.

Revision ID: 0013_customer_identity_mapping
Revises: 0012_customer_job_intake
Create Date: 2026-10-09
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0013_customer_identity_mapping"
down_revision: Union[str, None] = "0012_customer_job_intake"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# `alembic -x discard_customer_identity_mapping=true downgrade ...`
DISCARD_FLAG = "discard_customer_identity_mapping"


def upgrade() -> None:
    with op.batch_alter_table("customers") as batch:
        batch.add_column(sa.Column("auth_provider", sa.String(32), nullable=True))
        batch.add_column(sa.Column("auth_subject", sa.String(128), nullable=True))
        batch.add_column(sa.Column("phone_e164", sa.String(16), nullable=True))
        batch.create_check_constraint(op.f("ck_customers_auth_provider_valid"),
                                      "auth_provider IS NULL OR auth_provider IN ('firebase')")
        batch.create_check_constraint(op.f("ck_customers_auth_identity_complete"),
                                      "(auth_provider IS NULL) = (auth_subject IS NULL)")
    op.create_index(
        "uq_customers_auth_provider_auth_subject", "customers", ["auth_provider", "auth_subject"], unique=True,
        postgresql_where=sa.text("auth_subject IS NOT NULL"), sqlite_where=sa.text("auth_subject IS NOT NULL"),
    )
    op.create_index(
        "uq_customers_phone_e164", "customers", ["phone_e164"], unique=True,
        postgresql_where=sa.text("phone_e164 IS NOT NULL"), sqlite_where=sa.text("phone_e164 IS NOT NULL"),
    )


def _discard_identity_data_or_refuse() -> None:
    """Mapped identities are never dropped silently. Without the flag:
    online, refused before any change if any customer has an auth subject or
    a phone; offline, refused outright."""
    discard = context.get_x_argument(as_dictionary=True).get(DISCARD_FLAG, "").lower() == "true"
    if discard:
        return
    if context.is_offline_mode():
        raise RuntimeError(f"Offline downgrade of 0013 drops customer identity mappings; pass `-x {DISCARD_FLAG}=true`.")
    mapped = op.get_bind().execute(sa.text(
        "SELECT COUNT(*) FROM customers WHERE auth_subject IS NOT NULL OR phone_e164 IS NOT NULL")).scalar_one()
    if mapped:
        raise RuntimeError(
            f"Refusing to downgrade 0013: {mapped} customer(s) have a mapped identity or phone that cannot be "
            f"stored under the 0012 schema and would be lost (they could no longer sign in). Back up customers, "
            f"then rerun with `-x {DISCARD_FLAG}=true`."
        )


def downgrade() -> None:
    _discard_identity_data_or_refuse()  # first: a refusal changes nothing
    op.drop_index("uq_customers_phone_e164", table_name="customers")
    op.drop_index("uq_customers_auth_provider_auth_subject", table_name="customers")
    with op.batch_alter_table("customers") as batch:
        batch.drop_constraint(op.f("ck_customers_auth_identity_complete"), type_="check")
        batch.drop_constraint(op.f("ck_customers_auth_provider_valid"), type_="check")
        batch.drop_column("phone_e164")
        batch.drop_column("auth_subject")
        batch.drop_column("auth_provider")
