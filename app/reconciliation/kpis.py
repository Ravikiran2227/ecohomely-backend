"""S1-T5 (PROPOSED contract R1 section 6; ANL-KPI-001): KPI definitions (E-160), snapshots and reads (E-161).

    GET /operations/kpis/definitions                                              E-160 every staff role
    GET /operations/kpis?department=&kpi_code=&period=&from=&to=&pincode=&limit=&offset=     E-161

Rules (DECISIONS T-112..):
- The definitions are the P4 v0.14 KPI tables (`definition_version` "p4-v0.14"); every value carries the label note
  "baseline definition, to be tuned".
- Values are computed only by the daily scheduler task `kpi_snapshot` (after KPI_SNAPSHOT_HOUR_IST) into
  `kpi_snapshots`; a read never recomputes. A period ends at IST midnight of the snapshot day: `day` = the previous IST
  day, `week` = the previous 7 IST days, `month` = the previous 30 IST days.
- Only KPIs whose source data lives in 05 are computed. The rest answer `status: "not_available"` with a reason:
  `read_model_missing` (Regular bookings, ADR-27 read model not built), `source_not_in_05` (Firestore, Functions,
  uptime monitor, Firebase Auth), `not_built` (05 has the data but the formula is not built yet). Never an estimate.
- Scope (row 36): SA and AU see every department; PA every department except D7; a department head their own
  departments; other roles the department of their role. Finance KPIs (D7) only for FO, FA, DH(D7), SA, AU."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from statistics import median
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path as PathParam, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.core.clock import Now
from app.jobs.enums import JobStatus
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.onboarding.models import ApplicationStatus, WorkerApplication
from app.payments.models import Payment
from app.payouts.models import PayoutBatch
from app.reconciliation.models import KpiSnapshot, ReconciliationGap
from app.reconciliation.service import IST, _aware
from app.refunds.models import RefundRequest, RequestState
from app.sos.models import SosAlert
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.tolet.models import ToletOrder
from app.workers.dependencies import DbSession

DEFINITION_VERSION = "p4-v0.14"
LABEL_NOTE = "baseline definition, to be tuned"
PERIOD_DAYS = {"day": 1, "week": 7, "month": 30}
ASSIGN_TARGET = timedelta(minutes=10)  # decided target (P4 D4)
OVERDUE = timedelta(days=1)  # "open > 1 day" / "waiting > 1 business day" (calendar approximation)
KYC_OVERDUE = timedelta(hours=48)  # "waiting > 2 business days" (calendar approximation, as the work board)

Value = tuple[str | None, float | None, int | None, int | None]  # (pincode, value, numerator, denominator)


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime
    settings: Any


@dataclass(frozen=True)
class Kpi:
    code: str
    department: str
    label: str
    formula_text: str
    unit: str  # ratio | minutes | hours | count | minor
    period: str  # day | week | month
    source: str
    compute: Callable[[Session, Window], list[Value]] | None = None
    not_available_reason: str | None = None
    needs_rm: bool = False  # ANL-RM-001: `read_model_missing` while REGULAR_READ_MODEL_ENABLED is off


def _ratio(num: int, den: int) -> Value:
    return (None, round(num / den, 4) if den else None, num, den)


# --- the computed subset (05 data only) ---------------------------------------------------------------------------


def _waitlist(db: Session, w: Window) -> list[Value]:
    from app.reconciliation.reports import waitlist_entries

    counts: dict[str, int] = defaultdict(int)
    for row, status in waitlist_entries(db):
        if status == "active" and _aware(row.created_at) < w.end:
            counts[row.pincode] += 1
    return [(pin, float(n), n, None) for pin, n in sorted(counts.items())]


def _offer_acceptance(db: Session, w: Window) -> list[Value]:
    statuses = list(db.scalars(select(JobOffer.status).where(
        JobOffer.offered_at >= w.start, JobOffer.offered_at < w.end, JobOffer.status != "cancelled")))
    return [_ratio(statuses.count("accepted"), len(statuses))]


def _assignments(db: Session, w: Window) -> dict[str, timedelta | None]:
    """Jobs released to dispatch in the window -> time to the first acceptance (None: never accepted)."""
    ready: dict[str, datetime] = {}
    for job_id, at in db.execute(select(JobEvent.job_id, JobEvent.created_at).where(
            JobEvent.event_type == "dispatch_ready", JobEvent.created_at >= w.start, JobEvent.created_at < w.end)
            .order_by(JobEvent.created_at)):
        ready.setdefault(job_id, _aware(at))
    accepted: dict[str, datetime] = {}
    if ready:
        for job_id, at in db.execute(select(JobEvent.job_id, JobEvent.created_at).where(
                JobEvent.event_type == "accepted", JobEvent.job_id.in_(list(ready))).order_by(JobEvent.created_at)):
            if _aware(at) >= ready[job_id]:
                accepted.setdefault(job_id, _aware(at))
    return {j: (accepted[j] - ready[j]) if j in accepted else None for j in ready}


def _time_to_assign(db: Session, w: Window) -> list[Value]:
    deltas = [d for d in _assignments(db, w).values() if d is not None]
    if not deltas:
        return [(None, None, None, 0)]
    return [(None, round(median(d.total_seconds() for d in deltas) / 60, 1), None, len(deltas))]


def _within_target(db: Session, w: Window) -> list[Value]:
    found = _assignments(db, w)
    return [_ratio(sum(1 for d in found.values() if d is not None and d <= ASSIGN_TARGET), len(found))]


def _fill_rate(db: Session, w: Window) -> list[Value]:
    found = _assignments(db, w)
    if not found:
        return []
    pins = dict(db.execute(select(Job.id, Job.service_pincode).where(Job.id.in_(list(found)))).all())
    groups: dict[str | None, list[bool]] = defaultdict(list)
    for job_id, delta in found.items():
        groups[pins.get(job_id)].append(delta is not None)
    return [(pin, *_ratio(sum(v), len(v))[1:]) for pin, v in sorted(groups.items(), key=lambda i: i[0] or "")]


def _sos_ack(db: Session, w: Window) -> list[Value]:
    target = timedelta(minutes=w.settings.sos_ack_minutes)
    rows = list(db.execute(select(SosAlert.created_at, SosAlert.acknowledged_at).where(
        SosAlert.created_at >= w.start, SosAlert.created_at < w.end)))
    return [_ratio(sum(1 for made, ack in rows if ack is not None and _aware(ack) - _aware(made) <= target), len(rows))]


def _open_gaps(db: Session, w: Window) -> list[tuple[Any, ...]]:
    return list(db.execute(select(ReconciliationGap.provider_amount_minor, ReconciliationGap.ledger_amount_minor)
                           .where(ReconciliationGap.created_at <= w.end - OVERDUE,
                                  (ReconciliationGap.status == "open") | (ReconciliationGap.explained_at > w.end))))


def _gap_count(db: Session, w: Window) -> list[Value]:
    n = len(_open_gaps(db, w))
    return [(None, float(n), n, None)]


def _gap_sum(db: Session, w: Window) -> list[Value]:
    total = sum(abs((p or 0) - (led or 0)) for p, led in _open_gaps(db, w))
    return [(None, float(total), total, None)]


def _failed_payments(db: Session, w: Window) -> list[Value]:
    rows = list(db.execute(select(Payment.status, Payment.captured_at, Payment.expires_at).where(
        Payment.created_at >= w.start, Payment.created_at < w.end)))
    failed = sum(1 for status, captured, expires in rows
                 if captured is None and (status == "cancelled" or _aware(expires) < w.end))
    return [_ratio(failed, len(rows))]


def _failed_tolet(db: Session, w: Window) -> list[Value]:
    statuses = list(db.scalars(select(ToletOrder.status).where(ToletOrder.created_at >= w.start,
                                                               ToletOrder.created_at < w.end)))
    return [_ratio(sum(1 for s in statuses if s in ("failed", "expired")), len(statuses))]


def _approval_backlog(db: Session, w: Window) -> list[Value]:
    cut = w.end - OVERDUE
    refunds = db.scalar(select(func.count()).select_from(RefundRequest).where(
        RefundRequest.state == RequestState.PENDING.value, RefundRequest.requested_at <= cut)) or 0
    batches = db.scalar(select(func.count()).select_from(PayoutBatch).where(
        PayoutBatch.state == "pending", PayoutBatch.proposed_at <= cut)) or 0
    return [(None, float(refunds + batches), refunds + batches, None)]


def _rework(db: Session, w: Window) -> list[Value]:
    completed = set(db.scalars(select(JobEvent.job_id).where(
        JobEvent.to_status == JobStatus.COMPLETED.value, JobEvent.created_at >= w.start, JobEvent.created_at < w.end)))
    if not completed:
        return [_ratio(0, 0)]
    linked = set(db.scalars(select(Job.re_clean_of_job_id).where(Job.re_clean_of_job_id.in_(list(completed)))))
    return [_ratio(len(linked), len(completed))]


def _kyc_backlog(db: Session, w: Window) -> list[Value]:
    n = db.scalar(select(func.count()).select_from(WorkerApplication).where(
        WorkerApplication.status.in_((ApplicationStatus.SUBMITTED.value, ApplicationStatus.UNDER_REVIEW.value)),
        WorkerApplication.created_at <= w.end - KYC_OVERDUE)) or 0
    return [(None, float(n), n, None)]


def _verified_partners(db: Session, w: Window) -> list[Value]:
    from app.reconciliation.reports import partner_counts

    return [(pin, float(n), n, None) for (pin, service), n in sorted(
        (k, n) for k, n in partner_counts(db).items() if k[1] is None)]


# --- Regular read model (ANL-RM-001, T-134): event times from `regular_rm_events`, the snapshot from
# `regular_rm_bookings`. The read model has no pincode, so the Regular fill rate is one overall value.


def _rm_times(db: Session, actions: tuple[str, ...], ids: list[str] | None = None,
              w: Window | None = None) -> dict[str, datetime]:
    """booking -> the first event time among `actions` (optionally inside the window or for the given bookings)."""
    from app.regular_rm.models import RegularRmEvent as E

    query = select(E.booking_id, E.occurred_at).where(E.action.in_(actions))
    if w is not None:
        query = query.where(E.occurred_at >= w.start, E.occurred_at < w.end)
    if ids is not None:
        if not ids:
            return {}
        query = query.where(E.booking_id.in_(ids))
    found: dict[str, datetime] = {}
    for booking_id, at in db.execute(query.order_by(E.occurred_at, E.seq)):
        found.setdefault(booking_id, _aware(at))
    return found


def _rm_created(db: Session, w: Window) -> dict[str, datetime]:
    return _rm_times(db, ("create",), w=w)


def _rm_repeat(db: Session, w: Window) -> list[Value]:
    from app.regular_rm.models import RegularRmBooking as B

    done = list(_rm_times(db, ("complete",), w=w))
    per: dict[str, int] = defaultdict(int)
    if done:
        for uid in db.scalars(select(B.customer_uid).where(B.booking_id.in_(done), B.customer_uid.is_not(None))):
            per[uid] += 1
    return [_ratio(sum(1 for n in per.values() if n >= 2), len(per))]


def _rm_offer_acceptance(db: Session, w: Window) -> list[Value]:
    accepted, rejected = _rm_times(db, ("accept",), w=w), _rm_times(db, ("reject",), w=w)
    return [_ratio(len(accepted), len(set(accepted) | set(rejected)))]


def _rm_on_time(db: Session, w: Window) -> list[Value]:
    from app.regular_rm.models import RegularRmBooking as B

    done = list(_rm_times(db, ("complete",), w=w))
    arrived = _rm_times(db, ("arrived",), ids=done)
    on_time = 0
    for booking_id, scheduled, hour in db.execute(select(B.booking_id, B.scheduled_at, B.time_slot_hour).where(
            B.booking_id.in_(list(arrived)))) if arrived else []:
        if scheduled is None:
            continue
        start = _aware(scheduled)
        if hour is not None:  # the slot hour on the scheduled IST day
            start = datetime.combine(start.astimezone(IST).date(), time(hour, 0), tzinfo=IST).astimezone(UTC)
        on_time += arrived[booking_id] <= start
    return [_ratio(on_time, len(arrived))]


def _rm_cancellation(db: Session, w: Window) -> list[Value]:
    from app.regular_rm.models import RegularRmBooking as B

    created = list(_rm_created(db, w))
    cancelled = db.scalar(select(func.count()).select_from(B).where(
        B.booking_id.in_(created), B.status == "cancelled")) if created else 0
    return [_ratio(int(cancelled or 0), len(created))]


def _rm_assign_deltas(db: Session, w: Window) -> dict[str, timedelta | None]:
    created = _rm_created(db, w)
    accepted = _rm_times(db, ("accept",), ids=list(created))
    return {b: (accepted[b] - at) if b in accepted and accepted[b] >= at else None for b, at in created.items()}


def _rm_time_to_assign(db: Session, w: Window) -> list[Value]:
    deltas = [d for d in _rm_assign_deltas(db, w).values() if d is not None]
    if not deltas:
        return [(None, None, None, 0)]
    return [(None, round(median(d.total_seconds() for d in deltas) / 60, 1), None, len(deltas))]


def _rm_fill_rate(db: Session, w: Window) -> list[Value]:
    found = _rm_assign_deltas(db, w)
    return [_ratio(sum(1 for d in found.values() if d is not None), len(found))]


RM, NOT_05, NOT_BUILT = "read_model_missing", "source_not_in_05", "not_built"
# --- contract 17.4: marketing (D8) --------------------------------------------------------------------------------------


def _spent_redemptions(db: Session, w: Window) -> list[Any]:
    """Redemptions booked in the window whose discount was spent: redeemed (a fully refunded one returns to the
    budget, C2)."""
    from app.marketing.coupon_models import CouponRedemption

    return list(db.scalars(select(CouponRedemption).where(
        CouponRedemption.created_at >= w.start, CouponRedemption.created_at < w.end,
        CouponRedemption.status == "redeemed")))


def _first_paid(db: Session) -> dict[str, datetime]:
    """customer -> the first capture of any of their jobs."""
    rows = db.execute(select(Job.customer_id, func.min(Payment.captured_at)).join(Payment, Payment.job_id == Job.id)
                      .where(Payment.captured_at.is_not(None), Job.customer_id.is_not(None)).group_by(Job.customer_id))
    return {cid: _aware(at) for cid, at in rows}


def _mkt_coupon_cost(db: Session, w: Window) -> list[Value]:
    total = sum(r.discount_minor for r in _spent_redemptions(db, w))
    return [(None, float(total), total, None)]


def _mkt_cac(db: Session, w: Window) -> list[Value]:
    cost = sum(r.discount_minor for r in _spent_redemptions(db, w))
    new = sum(1 for at in _first_paid(db).values() if w.start <= at < w.end)
    return [(None, round(cost / new, 1) if new else None, cost, new)]


def _mkt_conversion(db: Session, w: Window) -> list[Value]:
    from app.customers.models import Customer

    joined = list(db.scalars(select(Customer.id).where(Customer.created_at >= w.start, Customer.created_at < w.end)))
    paid = _first_paid(db)
    return [_ratio(sum(1 for c in joined if c in paid and paid[c] < w.end), len(joined))]


def _mkt_redemption_rate(db: Session, w: Window) -> list[Value]:
    from app.marketing.coupon_models import CouponAttempt, CouponRedemption

    valid = db.scalar(select(func.count()).select_from(CouponAttempt).where(
        CouponAttempt.valid.is_(True), CouponAttempt.created_at >= w.start, CouponAttempt.created_at < w.end)) or 0
    booked = db.scalar(select(func.count()).select_from(CouponRedemption).where(
        CouponRedemption.created_at >= w.start, CouponRedemption.created_at < w.end)) or 0
    return [_ratio(min(booked, valid), valid)]


def _mkt_optout_rate(db: Session, w: Window) -> list[Value]:
    """Sends of the window shifted back 7 days, so every send counted had its full 7 days."""
    from app.marketing.campaign_models import CampaignRecipient, MarketingCampaign
    from app.marketing.campaigns import opted_out_within_7d

    week = timedelta(days=7)
    sent = list(db.execute(select(CampaignRecipient.customer_id, MarketingCampaign.channel,
                                  CampaignRecipient.created_at)
                           .join(MarketingCampaign, MarketingCampaign.id == CampaignRecipient.campaign_id)
                           .where(CampaignRecipient.status == "sent", CampaignRecipient.created_at >= w.start - week,
                                  CampaignRecipient.created_at < w.end - week)))
    return [_ratio(sum(1 for cid, channel, at in sent if opted_out_within_7d(db, cid, channel, at)), len(sent))]


KPIS: tuple[Kpi, ...] = (
    Kpi("d1.active_customers", "D1", "Active customers", "distinct customers with >= 1 booking or >= 1 sign-in in "
        "the window", "count", "month", "RM + 05 jobs + login audit", None, NOT_05),
    Kpi("d1.repeat_rate", "D1", "Repeat rate", "customers with >= 2 completed bookings / customers with >= 1",
        "ratio", "week", "RM", _rm_repeat, RM, True),
    Kpi("d1.deletion_turnaround", "D1", "Deletion turnaround", "median hours from deletion request to erasure",
        "hours", "month", "05 deletion requests", None, NOT_BUILT),
    Kpi("d1.waitlist_size", "D1", "Waitlist size by pincode", "active waitlist entries (consent valid, not "
        "withdrawn, not converted) per pincode at period end", "count", "week", "05 waitlist", _waitlist),
    Kpi("d2.active_partners", "D2", "Active partners", "approved and activated partners with >= 1 online session or "
        ">= 1 accepted job in the window", "count", "month", "FS profile + 05 + RM", None, NOT_05),
    Kpi("d2.offer_acceptance_instant", "D2", "Offer acceptance rate (Instant)", "offers accepted / offers sent, "
        "excluding offers withdrawn by the system", "ratio", "week", "05 offers", _offer_acceptance),
    Kpi("d2.offer_acceptance_regular", "D2", "Offer acceptance rate (Regular)", "offers accepted / offers sent",
        "ratio", "week", "RM booking events", _rm_offer_acceptance, RM, True),
    Kpi("d2.verified_partners", "D2", "Verified partners per pincode", "active partners with verification approved "
        "and the pincode among their service pincodes", "count", "week", "05 verification and pincodes",
        _verified_partners),
    Kpi("d2.partner_churn", "D2", "Partner churn", "partners active in the previous 30 days and not in the current "
        "30 days / partners active in the previous window", "ratio", "month", "as active partners", None, NOT_05),
    Kpi("d3.on_time_rate", "D3", "On-time rate", "completed Regular bookings with arrival <= scheduled start / "
        "completed Regular bookings with a recorded arrival", "ratio", "week", "RM", _rm_on_time, RM, True),
    Kpi("d3.cancellation_rate", "D3", "Cancellation rate", "Regular bookings cancelled / created", "ratio", "week",
        "RM", _rm_cancellation, RM, True),
    Kpi("d3.time_to_assign", "D3", "Time to assign (Regular)", "median minutes from booking created to partner "
        "accepted", "minutes", "week", "RM", _rm_time_to_assign, RM, True),
    Kpi("d3.fill_rate", "D3", "Regular fill rate by pincode", "bookings accepted / bookings created, per pincode",
        "ratio", "week", "RM (overall: the read model has no pincode)", _rm_fill_rate, RM, True),
    Kpi("d4.time_to_assign", "D4", "Time to assign (Instant)", "median minutes from release to dispatch to offer "
        "accepted", "minutes", "day", "05 job events", _time_to_assign),
    Kpi("d4.assigned_within_target", "D4", "Jobs assigned within 10 minutes", "jobs accepted <= 10 minutes after "
        "release / jobs released", "ratio", "day", "05 job events", _within_target),
    Kpi("d4.fill_rate", "D4", "Fill rate by pincode", "jobs with an accepted offer / jobs released to dispatch, per "
        "pincode", "ratio", "week", "05 job events", _fill_rate),
    Kpi("d4.sos_ack_within_target", "D4", "SOS acknowledgement", "SOS acknowledged within the target / SOS raised",
        "ratio", "month", "05 SOS", _sos_ack),
    Kpi("d4.stuck_jobs", "D4", "Stuck jobs", "jobs that crossed an alert threshold in the period", "count", "day",
        "05 alerts", None, NOT_BUILT),
    Kpi("d4.arrival_rejection_rate", "D4", "Arrival rejection rate", "arrival attempts refused by location "
        "validation / arrival attempts", "ratio", "week", "05 job events", None, NOT_BUILT),
    Kpi("d7.reconciliation_gaps", "D7", "Reconciliation gaps (count)", "gaps open > 1 day at period end", "count",
        "day", "05 reconciliation", _gap_count),
    Kpi("d7.reconciliation_gaps_minor", "D7", "Reconciliation gaps (amount)", "sum of |provider - ledger| of the gaps "
        "open > 1 day at period end", "minor", "day", "05 reconciliation", _gap_sum),
    Kpi("d7.refund_turnaround", "D7", "Refund turnaround", "median hours from refund request to provider accepted",
        "hours", "week", "05 refunds", None, NOT_BUILT),
    Kpi("d7.payout_cycle_time", "D7", "Payout cycle time", "hours from week close to the transfer reference",
        "hours", "week", "05 payout batches", None, NOT_BUILT),
    Kpi("d7.payment_failure_instant", "D7", "Payment failure rate (Instant)", "payment orders failed or expired / "
        "orders created", "ratio", "week", "05 payments", _failed_payments),
    Kpi("d7.payment_failure_tolet", "D7", "Payment failure rate (ToLet)", "ToLet orders failed or expired / orders "
        "created", "ratio", "week", "05 ToLet orders", _failed_tolet),
    Kpi("d7.approval_backlog", "D7", "Approval backlog", "refunds and payout batches waiting for a second approval "
        "> 1 day at period end", "count", "day", "05 approval records", _approval_backlog),
    Kpi("d9.first_response_time", "D9", "First response time", "median business minutes to the first staff reply",
        "minutes", "week", "05 tickets", None, NOT_BUILT),
    Kpi("d9.resolution_time", "D9", "Resolution time", "median hours from created to resolved", "hours", "week",
        "05 tickets", None, NOT_BUILT),
    Kpi("d9.sla_breach_rate", "D9", "SLA breach rate", "tickets that breached a target / tickets whose target fell "
        "due", "ratio", "week", "05 tickets", None, NOT_BUILT),
    Kpi("d9.safety_response", "D9", "Safety response", "safety tickets with first response <= 15 minutes / safety "
        "tickets", "ratio", "month", "05 tickets", None, NOT_BUILT),
    Kpi("d9.ticket_rate", "D9", "Ticket rate by category", "tickets / 100 completed jobs (Regular + Instant)",
        "ratio", "week", "05 tickets + 05 jobs + RM", None, NOT_BUILT),
    Kpi("d10.dispute_rate", "D10", "Dispute rate", "disputes opened / jobs completed", "ratio", "month",
        "05 disputes + 05 jobs + RM", None, NOT_BUILT),
    Kpi("d10.quality_pass_rate", "D10", "Quality pass rate", "Instant reviews passed at the first review / reviews "
        "completed", "ratio", "week", "05 quality reviews", None, NOT_BUILT),
    Kpi("d10.rework_rate", "D10", "Rework rate", "completed jobs with a linked re-clean job / completed jobs",
        "ratio", "week", "05 jobs", _rework),
    Kpi("d10.average_rating", "D10", "Average rating by service model", "mean of server-recorded ratings, Regular "
        "and Instant never merged", "ratio", "month", "FS + 05", None, NOT_BUILT),
    Kpi("d10.moderation_backlog", "D10", "Moderation backlog", "flagged reviews undecided > 2 business days",
        "count", "day", "FS / 05 moderation", None, NOT_05),
    Kpi("d11.verification_time", "D11", "Verification time", "median business hours from complete submission to "
        "decision", "hours", "week", "05 applications", None, NOT_BUILT),
    Kpi("d11.kyc_backlog", "D11", "KYC backlog", "applications waiting > 2 business days at period end", "count",
        "day", "05 applications", _kyc_backlog),
    Kpi("d11.rejection_rate", "D11", "Rejection rate", "documents rejected / documents decided, per type", "ratio",
        "month", "05 document reviews", None, NOT_BUILT),
    Kpi("d11.training_completion", "D11", "Training completion", "trainings completed by their due date / "
        "trainings due", "ratio", "month", "05 training", None, NOT_BUILT),
    Kpi("d12.api_availability", "D12", "API availability", "successful /health probes / all probes", "ratio",
        "month", "uptime monitor", None, NOT_05),
    Kpi("d12.error_rate", "D12", "Error rate", "5xx responses / all responses", "ratio", "day",
        "05 logs / error tracker", None, NOT_05),
    Kpi("d12.staff_mfa_coverage", "D12", "Staff MFA coverage", "active staff with MFA / active staff", "ratio",
        "week", "identity provider", None, NOT_05),
    Kpi("d12.second_approval_turnaround", "D12", "Second-approval turnaround", "median hours from approval request "
        "to decision", "hours", "week", "05 approval records", None, NOT_BUILT),
    Kpi("d12.restore_test_success", "D12", "Restore-test success", "restore tests that met the RTO / tests run",
        "ratio", "month", "restore-test records", None, NOT_05),
    # Contract 17.4 (ANL-RPT-001, marketing part; CR-T92): aggregates only, D8.
    Kpi("d8.mkt_cac", "D8", "Customer acquisition cost", "coupon cost of the window / new paying customers (first "
        "capture in the window); campaign send cost is not recorded in 05 yet", "minor", "month",
        "05 coupon redemptions + payments", _mkt_cac),
    Kpi("d8.mkt_conversion", "D8", "Sign-up to first paid job", "customers who signed up in the window and paid "
        "by its end / customers who signed up in the window", "ratio", "month", "05 customers + payments",
        _mkt_conversion),
    Kpi("d8.mkt_coupon_cost", "D8", "Coupon cost", "discounts of the window's redemptions that were redeemed (not "
        "cancelled or fully refunded)", "minor", "week", "05 coupon redemptions", _mkt_coupon_cost),
    Kpi("d8.mkt_coupon_redemption_rate", "D8", "Coupon redemption rate", "bookings with a coupon / successful coupon "
        "validations, in the window", "ratio", "week", "05 coupon attempts + redemptions", _mkt_redemption_rate),
    Kpi("d8.mkt_optout_rate", "D8", "Campaign opt-out rate", "recipients who withdrew marketing consent for the "
        "channel within 7 days / recipients sent (sends of the window shifted back 7 days)", "ratio", "month",
        "05 campaign recipients + consent ledger", _mkt_optout_rate),
)
BY_CODE = {k.code: k for k in KPIS}


def _ist_midnight(day: date) -> datetime:
    """00:00 IST of `day`, in UTC (stored and compared in UTC on every database)."""
    return datetime.combine(day, time(0, 0), tzinfo=IST).astimezone(UTC)


def snapshot(db: Session, settings: Any, day: date, now: datetime) -> int:
    """Every KPI for the periods ending at IST midnight of `day`. Returns rows written (0: already done)."""
    end = _ist_midnight(day)
    if db.scalar(select(func.count()).select_from(KpiSnapshot).where(KpiSnapshot.period_end == end)):
        return 0
    written = 0
    for kpi in KPIS:
        window = Window(end - timedelta(days=PERIOD_DAYS[kpi.period]), end, settings)
        base = {"kpi_code": kpi.code, "department": kpi.department, "period": kpi.period,
                "period_start": window.start, "period_end": end, "unit": kpi.unit,
                "definition_version": DEFINITION_VERSION, "computed_at": now}
        if kpi.compute is None or (kpi.needs_rm and not getattr(settings, "regular_read_model_enabled", False)):
            db.add(KpiSnapshot(**base, status="not_available", not_available_reason=kpi.not_available_reason))
            written += 1
            continue
        for pincode, value, num, den in kpi.compute(db, window) or [(None, None, 0, 0)]:
            db.add(KpiSnapshot(**base, pincode=pincode, value=value, numerator=num, denominator=den, status="ok"))
            written += 1
    db.flush()
    return written


def daily(database: Any, settings: Any, now: datetime) -> dict[str, Any]:
    """Scheduler task `kpi_snapshot`: once the IST clock is past KPI_SNAPSHOT_HOUR_IST, the periods ending today 00:00
    IST (idempotent)."""
    local = _aware(now).astimezone(IST)
    if local.hour < settings.kpi_snapshot_hour_ist:
        return {"skipped": "before_hour"}
    with database.session_factory() as session, session.begin():
        return {"period_end": local.date().isoformat(), "rows": snapshot(session, settings, local.date(), now)}


# --- reads ----------------------------------------------------------------------------------------------------------

ALL = frozenset(d.value for d in Department)
ROLE_DEPARTMENTS: dict[R, frozenset[str]] = {
    R.CM: frozenset({"D1"}), R.PM: frozenset({"D2"}), R.BO: frozenset({"D3"}), R.IO: frozenset({"D4"}),
    R.OC: frozenset({"D4"}), R.OPERATIONS: frozenset({"D4"}), R.FO: frozenset({"D7"}), R.FA: frozenset({"D7"}),
    R.CS: frozenset({"D9"}), R.QR: frozenset({"D10"}), R.QUALITY_REVIEWER: frozenset({"D10"}),
    R.VO: frozenset({"D11"}), R.TR: frozenset({"D11"}), R.PA: ALL - {"D7", "D8"}, R.SA: ALL, R.AU: ALL,
    R.MK: frozenset({"D8"}), R.SM: frozenset({"D13"}), R.CO: frozenset({"D14"}),  # 10N / 10P home departments
}


def visible_departments(actor: StaffActor) -> frozenset[str]:
    """Contract 17.4: the D8 (marketing) KPIs are for MK, DH(D8), FO, FA, DH(D7), SA and AU only (PA does not see
    them, as it does not see D7)."""
    seen: set[str] = set()
    for role in actor.roles:
        seen |= ROLE_DEPARTMENTS.get(role, frozenset())
    if R.DH in actor.roles:
        seen |= {d.value for d in Department if acts_as_head_of(actor, d)}
    if actor.roles & {R.FO, R.FA} or (R.DH in actor.roles and acts_as_head_of(actor, Department.D7)):
        seen.add("D8")
    return frozenset(seen)


router = APIRouter(prefix="/operations/kpis", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]


@router.get("/definitions")
def definitions(actor: AnyStaff, request: Request) -> dict[str, Any]:
    """E-160: every definition (labels only; no values)."""
    rm = bool(getattr(request.app.state.settings, "regular_read_model_enabled", False))

    def computed(k: Kpi) -> bool:
        return k.compute is not None and (rm or not k.needs_rm)
    return {"definition_version": DEFINITION_VERSION, "label_note": LABEL_NOTE, "items": [
        {"kpi_code": k.code, "department": k.department, "label": k.label, "formula_text": k.formula_text,
         "unit": k.unit, "period": k.period, "source": k.source, "definition_version": DEFINITION_VERSION,
         "computed": computed(k), "not_available_reason": None if computed(k) else k.not_available_reason}
        for k in KPIS]}


def snapshot_view(row: KpiSnapshot) -> dict[str, Any]:
    out = {"kpi_code": row.kpi_code, "department": row.department, "period": row.period, "value": row.value,
           "numerator": row.numerator, "denominator": row.denominator, "unit": row.unit,
           "period_start": _aware(row.period_start).isoformat(), "period_end": _aware(row.period_end).isoformat(),
           "status": row.status, "label_note": LABEL_NOTE, "computed_at": _aware(row.computed_at).isoformat()}
    if row.pincode is not None:
        out["pincode"] = row.pincode
    if row.not_available_reason is not None:
        out["not_available_reason"] = row.not_available_reason
    return out


def latest(db: Session, department: str, limit: int = 5) -> list[dict[str, Any]]:
    """The newest snapshot of the department's first `limit` KPIs (city-wide rows only), for the command centre."""
    end = db.scalar(select(func.max(KpiSnapshot.period_end)).where(KpiSnapshot.department == department))
    if end is None:
        return []
    rows = db.scalars(select(KpiSnapshot).where(KpiSnapshot.department == department, KpiSnapshot.period_end == end,
                                                KpiSnapshot.pincode.is_(None), KpiSnapshot.status == "ok")
                      .order_by(KpiSnapshot.id).limit(limit))
    return [snapshot_view(r) for r in rows]


@router.get("")
def read(actor: AnyStaff, db: DbSession,
         department: Annotated[str | None, Query(pattern=r"^D(1|2|3|4|7|8|9|10|11|12)$")] = None,
         kpi_code: Annotated[str | None, Query(max_length=64)] = None,
         period: Literal["day", "week", "month"] | None = None,
         from_: Annotated[date | None, Query(alias="from")] = None,
         to: Annotated[date | None, Query()] = None,
         pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None,
         limit: Annotated[int, Query(ge=1, le=500)] = 100,
         offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """E-161: snapshots only, within the caller's departments. `from` / `to` filter the period end (IST dates)."""
    from app.core.errors import ApiError, ErrorCode

    allowed = visible_departments(actor)
    if department is not None and department not in allowed:
        raise ApiError(ErrorCode.FORBIDDEN, "You may read only your own departments.",
                       details={"reason": "department_scope", "department": department})
    if kpi_code is not None and kpi_code in BY_CODE and BY_CODE[kpi_code].department not in allowed:
        raise ApiError(ErrorCode.FORBIDDEN, "You may read only your own departments.",
                       details={"reason": "department_scope", "department": BY_CODE[kpi_code].department})
    query = select(KpiSnapshot).where(KpiSnapshot.department.in_(sorted(allowed)))
    if department is not None:
        query = query.where(KpiSnapshot.department == department)
    if kpi_code is not None:
        query = query.where(KpiSnapshot.kpi_code == kpi_code)
    if period is not None:
        query = query.where(KpiSnapshot.period == period)
    if pincode is not None:
        query = query.where(KpiSnapshot.pincode == pincode)
    if from_ is not None:
        query = query.where(KpiSnapshot.period_end >= _ist_midnight(from_))
    if to is not None:
        query = query.where(KpiSnapshot.period_end <= _ist_midnight(to))
    rows = list(db.scalars(query.order_by(KpiSnapshot.period_end.desc(), KpiSnapshot.id).offset(offset)
                           .limit(limit + 1)))
    return {"items": [snapshot_view(r) for r in rows[:limit]], "limit": limit, "offset": offset,
            "has_more": len(rows) > limit, "departments": sorted(allowed, key=lambda d: int(d[1:]))}


@router.get("/{kpi_id}/series")
def series(kpi_id: Annotated[str, PathParam(max_length=64)], actor: AnyStaff, db: DbSession, now: Now,
           days: Annotated[int, Query(ge=7, le=30)] = 7,
           pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None) -> dict[str, Any]:
    """Console request (T-140): one point per IST day (the stored daily snapshot whose period ends at that day's IST
    midnight), oldest first, ending today. A day without a snapshot is `status: "missing"`; a `not_available` day
    keeps `value: null` with its reason. Never estimated. Same department rules as E-161."""
    from app.core.errors import ApiError, ErrorCode

    if days not in (7, 30):
        raise ApiError(ErrorCode.VALIDATION, "`days` is 7 or 30.", details={"reason": "days_invalid"})
    kpi = BY_CODE.get(kpi_id)
    if kpi is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No such KPI.", details={"reason": "kpi_unknown"})
    if kpi.department not in visible_departments(actor):
        raise ApiError(ErrorCode.FORBIDDEN, "You may read only your own departments.",
                       details={"reason": "department_scope", "department": kpi.department})
    today = _aware(now).astimezone(IST).date()
    dates = [today - timedelta(days=n) for n in range(days - 1, -1, -1)]
    ends = {_ist_midnight(d): d for d in dates}
    query = select(KpiSnapshot).where(KpiSnapshot.kpi_code == kpi.code,
                                      KpiSnapshot.period_end >= _ist_midnight(dates[0]),
                                      KpiSnapshot.period_end <= _ist_midnight(today))
    query = query.where(KpiSnapshot.pincode == pincode) if pincode else query.where(KpiSnapshot.pincode.is_(None))
    found: dict[date, KpiSnapshot] = {}
    for row in db.scalars(query.order_by(KpiSnapshot.id)):
        day = ends.get(_aware(row.period_end).astimezone(UTC))
        if day is not None:
            found.setdefault(day, row)
    points = []
    for d in dates:
        row = found.get(d)
        points.append({"date": d.isoformat(), "value": None if row is None else row.value,
                       "numerator": None if row is None else row.numerator,
                       "denominator": None if row is None else row.denominator,
                       "status": "missing" if row is None else row.status,
                       "not_available_reason": None if row is None else row.not_available_reason})
    return {"kpi_code": kpi.code, "department": kpi.department, "unit": kpi.unit, "period": kpi.period,
            "days": days, "pincode": pincode, "label_note": LABEL_NOTE, "points": points}