from sqlalchemy import Boolean, CheckConstraint, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.identity import WorkforceType
from app.db.base import Base, TimestampMixin, in_values

# The only external identity provider a worker can be linked to (Phase 2).
WORKER_AUTH_PROVIDER_FIREBASE = "firebase"


class Worker(TimestampMixin, Base):
    """A worker account. `id` is a stable external id (e.g. ``w-1001``)
    shared with the Worker App and the auth identity.

    Phase 2 identity link (both NULL until Operations links one):
    - `auth_provider`: 'firebase' or NULL;
    - `auth_subject`: the verified Firebase UID — the AUTHORITATIVE identity
      of a production worker sign-in, unique when present. It is set only by
      an explicit Operations action, never from a phone number."""

    __tablename__ = "workers"
    __table_args__ = (
        CheckConstraint(
            in_values("workforce_type", [w.value for w in WorkforceType]),
            name="workforce_type_valid",
        ),
        CheckConstraint(f"auth_provider IS NULL OR auth_provider IN ('{WORKER_AUTH_PROVIDER_FIREBASE}')",
                        name="auth_provider_valid"),
        # A provider without a subject (or the reverse) identifies nobody.
        CheckConstraint("(auth_provider IS NULL) = (auth_subject IS NULL)", name="auth_identity_complete"),
        Index(
            "uq_workers_auth_provider_auth_subject",
            "auth_provider",
            "auth_subject",
            unique=True,
            postgresql_where=text("auth_subject IS NOT NULL"),
            sqlite_where=text("auth_subject IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workforce_type: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    phone: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    # Required by the Worker App's existing WorkerProfile.serviceCategory.
    service_category: Mapped[str] = mapped_column(String(100), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    auth_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    auth_subject: Mapped[str | None] = mapped_column(String(128), nullable=True)
