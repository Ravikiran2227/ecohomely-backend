from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Double, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, in_values
from app.jobs.enums import JobPriority, JobStatus
from app.workers.models import Worker


class Job(TimestampMixin, Base):
    """Mirrors the Worker App's `Job` model field-for-field (see
    `JobResponse`). Job events/history are not stored yet."""

    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in JobStatus]), name="status_valid"),
        CheckConstraint(
            in_values("priority", [p.value for p in JobPriority]), name="priority_valid"
        ),
        CheckConstraint("estimated_duration_minutes > 0", name="duration_positive"),
        # Phase 8B-1: a package-based job has all three package fields; a
        # legacy job has none.
        CheckConstraint("(package_id IS NULL) = (package_version IS NULL) AND "
                        "(package_id IS NULL) = (quantity IS NULL)", name="package_fields_complete"),
        CheckConstraint("quantity IS NULL OR quantity >= 1", name="quantity_positive"),
        # Worker-owned job queries: "my jobs, by schedule".
        Index("ix_jobs_assigned_worker_id_scheduled_at", "assigned_worker_id", "scheduled_at"),
        Index("ix_jobs_territory_id", "territory_id"),
        # T-M1a: the Pilot daily cap counts a pincode's bookings per day.
        Index("ix_jobs_service_pincode_created_at", "service_pincode", "created_at"),
        # Module 54: "a customer's jobs, newest first".
        Index("ix_jobs_customer_id_created_at", "customer_id", "created_at"),
        # Module 54 idempotency: one job per customer + Idempotency-Key, enforced
        # by the database (concurrent duplicates included).
        Index(
            "uq_jobs_customer_id_idempotency_key",
            "customer_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
        # Phase 2.4C re-clean link: both or neither, never to itself; an
        # issue produces at most one follow-up, ever (idempotency and races).
        CheckConstraint("(re_clean_of_job_id IS NULL) = (re_clean_issue_id IS NULL)",
                        name="re_clean_link_complete"),
        CheckConstraint("re_clean_of_job_id IS NULL OR re_clean_of_job_id <> id", name="re_clean_not_self"),
        Index(
            "uq_jobs_re_clean_issue_id",
            "re_clean_issue_id",
            unique=True,
            postgresql_where=text("re_clean_issue_id IS NOT NULL"),
            sqlite_where=text("re_clean_issue_id IS NOT NULL"),
        ),
        Index("ix_jobs_re_clean_of_job_id", "re_clean_of_job_id"),
        # Instant Cycle 2 (Migration Batch A) — frozen price: all or none, and
        # internally consistent; never recomputed after creation.
        CheckConstraint(
            "(price_book_version IS NULL) = (price_status IS NULL) AND "
            "(price_book_version IS NULL) = (subtotal_minor IS NULL) AND "
            "(price_book_version IS NULL) = (gst_rate_bps IS NULL) AND "
            "(price_book_version IS NULL) = (gst_minor IS NULL) AND "
            "(price_book_version IS NULL) = (total_minor IS NULL) AND "
            "(price_book_version IS NULL) = (price_currency IS NULL)", name="price_fields_complete"),
        CheckConstraint("total_minor IS NULL OR (subtotal_minor >= 0 AND gst_minor >= 0 AND "
                        "total_minor = subtotal_minor + gst_minor)", name="price_total_consistent"),
        # T-M1b: the frozen advance/balance split adds up to the total (both set, or neither).
        # Contract 17.2 (C2, migration 0061): with a coupon the split adds up to the total minus the discount.
        CheckConstraint("(advance_minor IS NULL) = (balance_minor IS NULL) AND (advance_minor IS NULL OR "
                        "(total_minor IS NOT NULL AND advance_minor >= 0 AND balance_minor >= 0 AND "
                        "advance_minor + balance_minor = total_minor - COALESCE(discount_minor, 0)))",
                        name="price_split_consistent"),
        CheckConstraint("discount_minor IS NULL OR (total_minor IS NOT NULL AND advance_minor IS NOT NULL AND "
                        "discount_minor > 0 AND discount_minor < total_minor)", name="discount_valid"),
        CheckConstraint("gst_rate_bps IS NULL OR (gst_rate_bps >= 0 AND gst_rate_bps <= 10000)",
                        name="price_gst_rate_valid"),
        CheckConstraint("price_status IS NULL OR price_status IN ('provisional', 'final')",
                        name="price_status_valid"),
        # Cancellation: recorded exactly when cancelled; no-show likewise.
        CheckConstraint("(status = 'cancelled') = (cancelled_at IS NOT NULL)", name="cancellation_recorded"),
        CheckConstraint("(cancelled_at IS NULL) = (cancellation_reason IS NULL) AND "
                        "(cancelled_at IS NULL) = (cancelled_by_type IS NULL)", name="cancellation_complete"),
        CheckConstraint("cancelled_by_type IS NULL OR cancelled_by_type IN ('customer', 'operations', 'system')",
                        name="cancelled_by_type_valid"),
        CheckConstraint("cancellation_fee_minor IS NULL OR cancellation_fee_minor >= 0",
                        name="cancellation_fee_non_negative"),
        CheckConstraint("(cancellation_policy_version IS NULL) = (cancel_free_until IS NULL)",
                        name="cancellation_policy_complete"),
        CheckConstraint("(status = 'no_show') = (no_show_at IS NOT NULL)", name="no_show_recorded"),
        # S1-T2 (migration 0042): how the customer booked it; null = an earlier job (ASAP).
        CheckConstraint("booking_timing IS NULL OR booking_timing IN ('asap', 'scheduled')",
                        name="booking_timing_valid"),
        Index("ix_jobs_status_booking_timing_scheduled_at", "status", "booking_timing", "scheduled_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    assigned_worker_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=True
    )
    customer_name: Mapped[str] = mapped_column(String(200), nullable=False)
    service_category: Mapped[str] = mapped_column(String(100), nullable=False)
    # The job title shown in the app (Flutter `Job.packageName`).
    package_name: Mapped[str] = mapped_column(String(200), nullable=False)
    instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    address: Mapped[str] = mapped_column(String(300), nullable=False)
    area: Mapped[str] = mapped_column(String(100), nullable=False)
    latitude: Mapped[float] = mapped_column(Double, nullable=False)
    longitude: Mapped[float] = mapped_column(Double, nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    estimated_duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    priority: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    # Dispatch territory (Module 30). Null: no territory filter (legacy/dev
    # jobs). Operations-only; not part of the app's `Job` payload.
    territory_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("service_territories.id", ondelete="RESTRICT"), nullable=True
    )
    # Module 54 customer intake. The owning customer account (null: legacy /
    # dev-seeded jobs, which no customer owns), set from the authenticated
    # customer, never from a request body. `idempotency_key` /
    # `request_fingerprint`: the creating request's key and the hash of its
    # normalised body. Not part of the app's `Job` payload.
    customer_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("customers.id", ondelete="RESTRICT"), nullable=True
    )
    # T-M1a: the service-area pincode the booking was accepted for (SERVICE_AREA_STATUS_ENFORCEMENT_ENABLED); else None.
    service_pincode: Mapped[str | None] = mapped_column(String(6), nullable=True)
    # S1-T2: `asap` / `scheduled` (customer package bookings); null for earlier and non-customer jobs (= ASAP rules).
    booking_timing: Mapped[str | None] = mapped_column(String(16), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Phase 8B-1: the catalog package version a package-based booking was made
    # with, and its unit count (`app/packages/catalog.py`). Null for every
    # legacy job, whose `package_name` / duration came from the request.
    # `package_name` and `estimated_duration_minutes` stay the snapshot.
    package_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    package_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Phase 2.4C: a follow-up re-clean job names the job it re-cleans (its
    # parent: the original, or the previous follow-up of a chain) and the
    # parent's quality issue it answers (`app/reclean/`). Null for every
    # other job. `use_alter`: jobs <-> quality_issues reference each other.
    re_clean_of_job_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=True
    )
    re_clean_issue_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("quality_issues.id", ondelete="RESTRICT", use_alter=True), nullable=True
    )

    # Recorded by the mark-arrived transition: the device location the app
    # used for its arrival check, and when it was accepted by the server.
    arrived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    arrival_latitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    arrival_longitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    arrival_accuracy_meters: Mapped[float | None] = mapped_column(Double, nullable=True)
    # Recorded by the confirm-scope transition (the app's scope flow is a
    # confirmation only; it carries no other data).
    scope_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Recorded by the worker's checklist and evidence submissions (Module 23).
    checklist_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    evidence_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Instant Cycle 2 (Migration Batch A) — the price FROZEN at creation from
    # the price book (`app/pricing/`), never recomputed: the book's identity,
    # the entry's status (`provisional` placeholder or Owner-`final`), the
    # GST rate applied and the integer minor-unit amounts. All null for a job
    # booked without pricing (every legacy / four-service job).
    price_book_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    price_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    subtotal_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gst_rate_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gst_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # T-M1b (split rule 50_50_v1): the advance paid at booking and the balance paid after scope confirmation.
    advance_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    balance_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Contract 17.2 (C2): a coupon's discount on the total (the quoted subtotal, GST and total stay as frozen; the
    # partner fee is unchanged). Null = no coupon.
    discount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    price_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    # Cancellation (`app/cancellations/`). The policy is frozen at booking:
    # its version and the end of the free-cancellation window. The fee is
    # recorded at cancellation (0 while no fee is approved).
    cancellation_policy_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cancel_free_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(String(50), nullable=True)
    cancelled_by_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cancellation_fee_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    no_show_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    assigned_worker: Mapped[Worker | None] = relationship(lazy="joined", foreign_keys=[assigned_worker_id])
