"""Job enums. Values are the Worker App's Dart enum names in snake_case,
one-to-one — there is exactly one interpretation of each status. The app
maps them explicitly (`job_api_mapping.dart`); keep both lists in sync."""

from enum import StrEnum


class JobStatus(StrEnum):
    # Instant Cycle 2 (Migration Batch A): a priced customer booking waits
    # here for its payment (INSTANT_PAYMENTS_ENABLED); capture moves it to
    # REQUESTED. Never visible to workers (it is never offered).
    PAYMENT_PENDING = "payment_pending"
    REQUESTED = "requested"
    VALIDATED = "validated"
    READY_FOR_DISPATCH = "ready_for_dispatch"
    OFFERED = "offered"
    ASSIGNED = "assigned"
    ACCEPTED = "accepted"
    EN_ROUTE = "en_route"
    ARRIVED = "arrived"
    SCOPE_CONFIRMED = "scope_confirmed"
    IN_PROGRESS = "in_progress"
    CHECKLIST_COMPLETED = "checklist_completed"
    EVIDENCE_SUBMITTED = "evidence_submitted"
    CUSTOMER_CONFIRMATION = "customer_confirmation"
    QUALITY_REVIEW = "quality_review"
    RE_CLEAN_REQUIRED = "re_clean_required"
    QUALITY_PASSED = "quality_passed"
    COMPLETED = "completed"
    # Instant Cycle 2 terminal statuses: cancelled before the visit started
    # (customer or Operations, `app/cancellations/`), or a visit the customer
    # missed (EN_ROUTE / ARRIVED, Operations-confirmed).
    CANCELLED = "cancelled"
    NO_SHOW = "no_show"


# No further transition leaves these.
TERMINAL_STATUSES: frozenset[JobStatus] = frozenset({JobStatus.COMPLETED, JobStatus.CANCELLED, JobStatus.NO_SHOW})


class JobPriority(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


# --- Completion flow (Module 23). Same one-to-one rule as JobStatus: these
# are the app's Dart enum names in snake_case.


class EvidenceType(StrEnum):
    BEFORE = "before"
    AFTER = "after"
    OTHER = "other"


class CustomerConfirmationStatus(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    DECLINED = "declined"


class QualityReviewStatus(StrEnum):
    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"


class QualityIssueType(StrEnum):
    QUALITY_FAILURE = "quality_failure"
    CUSTOMER_COMPLAINT = "customer_complaint"
    INCOMPLETE_WORK = "incomplete_work"
    RE_CLEAN_REQUIRED = "re_clean_required"
    DAMAGE_OR_SAFETY = "damage_or_safety"


class QualityIssueStatus(StrEnum):
    OPEN = "open"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    CLOSED = "closed"
