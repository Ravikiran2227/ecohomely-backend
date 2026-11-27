from sqlalchemy import Boolean, CheckConstraint, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

# Module 55E-2: the only external identity provider for customers.
AUTH_PROVIDER_FIREBASE = "firebase"


class Customer(TimestampMixin, Base):
    """A customer account (Module 54): the stable owner of customer-created
    jobs (`Job.customer_id`). No credentials are stored. Deactivated, never
    deleted, while jobs reference it.

    Module 55E-2 identity mapping. `id` stays the internal identity and the
    jobs' foreign key. A production customer is mapped from its verified
    external identity:

    - `auth_provider` + `auth_subject`: `firebase` + the Firebase UID — the
      AUTHORITATIVE identity, unique when present;
    - `phone_e164`: the verified phone at account creation, unique when
      present. An attribute, never the identity: it is never used to look a
      customer up and never links an existing account.

    Module 54 dev customers keep all three NULL; they are reachable only
    through the dev customer-account principal."""

    __tablename__ = "customers"
    __table_args__ = (
        CheckConstraint(f"auth_provider IS NULL OR auth_provider IN ('{AUTH_PROVIDER_FIREBASE}')",
                        name="auth_provider_valid"),
        # A provider without a subject (or the reverse) identifies nobody.
        CheckConstraint("(auth_provider IS NULL) = (auth_subject IS NULL)", name="auth_identity_complete"),
        Index(
            "uq_customers_auth_provider_auth_subject",
            "auth_provider",
            "auth_subject",
            unique=True,
            postgresql_where=text("auth_subject IS NOT NULL"),
            sqlite_where=text("auth_subject IS NOT NULL"),
        ),
        Index(
            "uq_customers_phone_e164",
            "phone_e164",
            unique=True,
            postgresql_where=text("phone_e164 IS NOT NULL"),
            sqlite_where=text("phone_e164 IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    auth_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Firebase UIDs are at most 128 characters.
    auth_subject: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # E.164: '+' and at most 15 digits.
    phone_e164: Mapped[str | None] = mapped_column(String(16), nullable=True)
