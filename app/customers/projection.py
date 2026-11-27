"""Customer-safe booking projection (Module 55C).

The backend interprets the job for the customer; the Customer App only
presents. Three rules, all here:

- Stage: every `JobStatus` maps to one customer-facing stage. Steps a
  customer has no part in (validation, the dispatch queue, offers,
  pre-assignment) share one neutral stage, so dispatch is not observable.
  A label never claims more than the status means: EVIDENCE_SUBMITTED is the
  status with a PENDING customer confirmation (Module 23), so it is
  "Awaiting your confirmation"; CUSTOMER_CONFIRMATION is the customer having
  confirmed, immediately followed by QUALITY_REVIEW in the same transaction.
  Statuses without a safe customer meaning (`quality_passed`, never reached;
  `re_clean_required`, an internal quality outcome) are "Processing".
- Professional: only from ACCEPTED onward (a job never returns to dispatch
  after acceptance), and only the first name and service category. An
  offered or pre-assigned worker is never revealed.
- Timeline: a whitelist of job events with fixed customer wording. Every
  other event is suppressed. No event id, actor, status pair or metadata
  leaves this module. Order is the event history's own
  (`created_at`, then insertion id) — never the client's clock.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy.orm import Session

from app.jobs.enums import JobStatus
from app.jobs.events import JobEventType, events_for
from app.jobs.models import Job


class CustomerStage(StrEnum):
    AWAITING_PAYMENT = "awaiting_payment"  # Instant Cycle 2
    REQUEST_RECEIVED = "request_received"
    FINDING_PROFESSIONAL = "finding_professional"
    PROFESSIONAL_CONFIRMED = "professional_confirmed"
    ON_THE_WAY = "on_the_way"
    ARRIVED = "arrived"
    IN_PROGRESS = "in_progress"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    QUALITY_CHECK = "quality_check"
    COMPLETED = "completed"
    PROCESSING = "processing"
    CANCELLED = "cancelled"  # Instant Cycle 2
    MISSED = "missed"  # Instant Cycle 2: NO_SHOW


@dataclass(frozen=True)
class StageText:
    label: str
    description: str


STAGE_TEXT: dict[CustomerStage, StageText] = {
    CustomerStage.AWAITING_PAYMENT: StageText(
        "Awaiting payment", "Complete the payment to confirm your booking."),
    CustomerStage.REQUEST_RECEIVED: StageText(
        "Request received", "We have received your booking request and will review it shortly."),
    CustomerStage.FINDING_PROFESSIONAL: StageText(
        "Finding your professional", "Your request has been reviewed. We are arranging a professional."),
    CustomerStage.PROFESSIONAL_CONFIRMED: StageText(
        "Professional confirmed", "A professional has confirmed your booking."),
    CustomerStage.ON_THE_WAY: StageText(
        "On the way", "Your professional is on the way."),
    CustomerStage.ARRIVED: StageText(
        "Arrived", "Your professional has arrived."),
    CustomerStage.IN_PROGRESS: StageText(
        "Service in progress", "Your service is in progress."),
    CustomerStage.AWAITING_CONFIRMATION: StageText(
        "Awaiting your confirmation", "The service is complete and awaiting your confirmation."),
    CustomerStage.QUALITY_CHECK: StageText(
        "Final quality check", "We are completing a final quality check."),
    CustomerStage.COMPLETED: StageText(
        "Completed", "Your service is complete."),
    CustomerStage.PROCESSING: StageText(
        "Processing", "We are processing your booking."),
    CustomerStage.CANCELLED: StageText(
        "Cancelled", "This booking was cancelled."),
    CustomerStage.MISSED: StageText(
        "Visit missed", "Your professional could not meet you at the scheduled time."),
}

STAGE_BY_STATUS: dict[JobStatus, CustomerStage] = {
    JobStatus.PAYMENT_PENDING: CustomerStage.AWAITING_PAYMENT,
    JobStatus.CANCELLED: CustomerStage.CANCELLED,
    JobStatus.NO_SHOW: CustomerStage.MISSED,
    JobStatus.REQUESTED: CustomerStage.REQUEST_RECEIVED,
    JobStatus.VALIDATED: CustomerStage.FINDING_PROFESSIONAL,
    JobStatus.READY_FOR_DISPATCH: CustomerStage.FINDING_PROFESSIONAL,
    JobStatus.OFFERED: CustomerStage.FINDING_PROFESSIONAL,
    JobStatus.ASSIGNED: CustomerStage.FINDING_PROFESSIONAL,
    JobStatus.ACCEPTED: CustomerStage.PROFESSIONAL_CONFIRMED,
    JobStatus.EN_ROUTE: CustomerStage.ON_THE_WAY,
    JobStatus.ARRIVED: CustomerStage.ARRIVED,
    JobStatus.SCOPE_CONFIRMED: CustomerStage.IN_PROGRESS,
    JobStatus.IN_PROGRESS: CustomerStage.IN_PROGRESS,
    # The worker is still on site finishing up (evidence not yet submitted).
    JobStatus.CHECKLIST_COMPLETED: CustomerStage.IN_PROGRESS,
    JobStatus.EVIDENCE_SUBMITTED: CustomerStage.AWAITING_CONFIRMATION,
    JobStatus.CUSTOMER_CONFIRMATION: CustomerStage.QUALITY_CHECK,
    JobStatus.QUALITY_REVIEW: CustomerStage.QUALITY_CHECK,
    JobStatus.COMPLETED: CustomerStage.COMPLETED,
    JobStatus.QUALITY_PASSED: CustomerStage.PROCESSING,
    JobStatus.RE_CLEAN_REQUIRED: CustomerStage.PROCESSING,
}

# ACCEPTED and every status reachable after it.
PROFESSIONAL_VISIBLE: frozenset[JobStatus] = frozenset({
    JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED, JobStatus.SCOPE_CONFIRMED, JobStatus.IN_PROGRESS,
    JobStatus.CHECKLIST_COMPLETED, JobStatus.EVIDENCE_SUBMITTED, JobStatus.CUSTOMER_CONFIRMATION,
    JobStatus.QUALITY_REVIEW, JobStatus.QUALITY_PASSED, JobStatus.COMPLETED, JobStatus.RE_CLEAN_REQUIRED,
    JobStatus.NO_SHOW,  # Instant Cycle 2: the visit was made (the customer was absent)
})


@dataclass(frozen=True)
class Milestone:
    code: str
    label: str
    description: str | None = None


TIMELINE_MILESTONES: dict[JobEventType, Milestone] = {
    JobEventType.REQUESTED: Milestone("request_received", "Booking request received"),
    JobEventType.VALIDATED: Milestone("request_reviewed", "Booking request reviewed"),
    JobEventType.DISPATCH_READY: Milestone("finding_professional", "Finding your professional"),
    JobEventType.ACCEPTED: Milestone("professional_confirmed", "Professional confirmed"),
    JobEventType.JOURNEY_STARTED: Milestone("on_the_way", "Professional is on the way"),
    JobEventType.ARRIVED: Milestone("arrived", "Professional arrived"),
    JobEventType.STARTED: Milestone("service_started", "Service started"),
    JobEventType.EVIDENCE_SUBMITTED: Milestone("service_completed", "Service completed",
                                               "Service evidence was submitted for your review."),
    JobEventType.CUSTOMER_CONFIRMED: Milestone("you_confirmed", "You confirmed the service"),
    JobEventType.QUALITY_REVIEW_STARTED: Milestone("quality_check", "Final quality check"),
    JobEventType.QUALITY_PASSED: Milestone("completed", "Completed"),
    # Instant Cycle 2.
    JobEventType.PAYMENT_PENDING: Milestone("booking_created", "Booking created", "Awaiting your payment."),
    JobEventType.PAYMENT_CAPTURED: Milestone("payment_received", "Payment received"),
    JobEventType.CANCELLED: Milestone("cancelled", "Booking cancelled"),
    JobEventType.NO_SHOW: Milestone("missed", "Visit missed"),
}

# Operational or internal: offers and their outcomes, dispatch re-queues,
# on-site worker steps, quality failures and the customer's decline (M55D),
# and the re-clean audit events (Phase 2.4C: the customer sees a follow-up
# through the linked booking, never the internal chain events — D17/D18).
SUPPRESSED_EVENTS: frozenset[JobEventType] = frozenset({
    JobEventType.OFFERED, JobEventType.OFFER_REJECTED, JobEventType.DISPATCH_REOPENED,
    JobEventType.ASSIGNED,  # T-M2 (E-93): staff assigned the job; the customer keeps seeing "finding a professional" until it is accepted
    JobEventType.SCOPE_CONFIRMED, JobEventType.CHECKLIST_COMPLETED, JobEventType.QUALITY_FAILED,
    JobEventType.CUSTOMER_DECLINED,
    JobEventType.RE_CLEAN_CREATED, JobEventType.RE_CLEAN_FAILED, JobEventType.RE_CLEAN_RESOLVED,
})


@dataclass(frozen=True)
class Professional:
    first_name: str
    service_category: str
    verified: bool = False  # T-M2b (E-56): an approved KYC application
    photo_upload_id: str | None = None  # T-M2b (E-56): the verified KYC photo file, if any


@dataclass(frozen=True)
class TimelineItem:
    milestone: Milestone
    occurred_at: datetime


def booking_reference(job_id: str) -> str:
    """A short display reference, e.g. `job-3f9c…a1b2c3d4` -> `EH-A1B2C3D4`.
    Display only; the job id stays the address."""
    return f"EH-{job_id.removeprefix('job-')[-8:].upper()}"


def stage_for(status: str) -> CustomerStage:
    try:
        return STAGE_BY_STATUS[JobStatus(status)]
    except ValueError:
        return CustomerStage.PROCESSING


def professional_for(job: Job) -> Professional | None:
    worker = job.assigned_worker
    if worker is None or JobStatus(job.status) not in PROFESSIONAL_VISIBLE:
        return None
    first_name = worker.name.strip().split()[0] if worker.name.strip() else ""
    if not first_name:
        return None
    from sqlalchemy.orm import object_session

    from app.gates.professional import verification_of

    session = object_session(job)
    verified, photo_upload_id = verification_of(session, worker.id) if session is not None else (False, None)
    return Professional(first_name=first_name, service_category=worker.service_category, verified=verified,
                        photo_upload_id=photo_upload_id)


def timeline_for(db: Session, job_id: str) -> list[TimelineItem]:
    items = []
    for event in events_for(db, job_id):
        try:
            milestone = TIMELINE_MILESTONES.get(JobEventType(event.event_type))
        except ValueError:
            milestone = None
        if milestone is not None:
            items.append(TimelineItem(milestone=milestone, occurred_at=event.created_at))
    return items
