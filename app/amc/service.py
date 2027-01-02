"""Stage 3 AMC (contract 16.1, E-380). Pay per visit (C7): a subscription only decides WHEN visits happen.

    POST subscription ──► active ──pause{until}──► paused ──(until reached: scheduler)──► active
                            │                        │
                            └──────cancel{reason}────┴──► cancelled (final; stops future visits)

Visits: `run_visits` (scheduler task `amc_visit_create`) creates visit n as a normal SCHEDULED Instant job
AMC_VISIT_CREATE_DAYS_AHEAD (7) days before it, through `create_package_job` with the key `amc-<sub>-<n>`, so every
E-42 rule applies unchanged: >= 4 h notice, <= 30 days ahead, the service area and the Pilot cap of the visit day, the
price book's per-visit price frozen on the job, PAYMENT_PENDING with the 50% advance order. An unpaid visit is
cancelled by the existing payment expiry; nothing is ever charged automatically. A visit the booking rules refuse is
recorded as `skipped` (with the reason) and audited; the subscription moves on to the next visit. A provider failure
(503) writes nothing and is retried at the next run.

Already-created visit jobs are ordinary bookings: pausing or cancelling the subscription does not touch them; the
customer cancels one through the normal cancel rules (D6). Refund rules: OPEN (owner + legal); nothing is prepaid."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.amc import plans as amc_plans
from app.amc.models import CustomerSubscription, CustomerSubscriptionVisit
from app.amc.models import SubscriptionStatus as S
from app.audit.service import record as audit
from app.core.errors import ApiError, ErrorCode
from app.customers.models import Customer
from app.customers.service import BookingExtras, create_package_job
from app.jobs.models import Job
from app.payments.provider import PaymentProvider
from app.schedule.service import SCHEDULE_TIMEZONE
from app.service_area.check import require_serviceable
from app.service_area.config import ServiceAreaConfig

# IST start of each preferred window (decided, T-168; a UI detail). The visit's end must stay on the same IST date.
WINDOW_START: dict[str, time] = {"morning": time(9, 0), "afternoon": time(13, 0), "evening": time(16, 0)}
FIRST_VISIT_MIN_LEAD = timedelta(hours=24)  # visit 1 is the first preferred weekday at least 24 h away
SYSTEM_ACTOR = "system"
# A refusal of these codes (the booking rules) skips the visit; any other error (503 provider, 500) is retried.
SKIP_CODES = (ErrorCode.VALIDATION, ErrorCode.CONFLICT, ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND)


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def ist_today(now: datetime) -> date:
    return now.astimezone(SCHEDULE_TIMEZONE).date()


def _refuse(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def address_key(pincode: str, latitude: float, longitude: float) -> str:
    """"Same address" for 409 `subscription_exists`: the pincode and the pin rounded to 4 decimals (about 11 m)."""
    return f"{pincode}:{latitude:.4f}:{longitude:.4f}"


def _at(day: date, window: str) -> datetime:
    return datetime.combine(day, WINDOW_START[window], tzinfo=SCHEDULE_TIMEZONE).astimezone(UTC)


def _on_weekday(day: date, weekday: int) -> date:
    return day + timedelta(days=(weekday - day.weekday()) % 7)


def first_visit_on(now: datetime, weekday: int, window: str) -> date:
    day = _on_weekday(ist_today(now), weekday)
    while _at(day, window) < now + FIRST_VISIT_MIN_LEAD:
        day += timedelta(days=7)
    return day


def visit_at(sub: CustomerSubscription, number: int) -> datetime:
    """Visit `number` (from 1): first_visit_on + (number - 1) x interval, moved forward to the preferred weekday. Always
    computed from visit 1, so the weekday shift never accumulates."""
    day = _on_weekday(sub.first_visit_on + timedelta(days=(number - 1) * sub.interval_days), sub.preferred_weekday)
    return _at(day, sub.preferred_window)


def upcoming(sub: CustomerSubscription, count: int = 3) -> list[datetime]:
    """The next visits not yet created (none once cancelled)."""
    if sub.status == S.CANCELLED.value:
        return []
    return [visit_at(sub, sub.visits_done + i) for i in range(1, count + 1)]


# --- plans (E-380a) ----------------------------------------------------------------------------------------------


def plan_view(plan: amc_plans.AmcPlan, gst_rate_bps: int) -> dict[str, Any]:
    quote = amc_plans.per_visit_quote(plan, gst_rate_bps)
    return {"plan_code": plan.plan_code, "service": plan.service_id, "package": plan.package_id,
            "quantity": plan.quantity, "visits_per_period": plan.visits_per_period, "period": plan.period,
            "per_visit_price_minor": None if quote is None else quote.total_minor,
            "per_visit_advance_minor": None if quote is None else quote.advance_minor,
            "currency": None if quote is None else quote.currency,
            "price_status": "unpriced" if quote is None else quote.price_status, "plan_status": plan.status}


def offered_plans(launched: Mapping[str, str]) -> list[amc_plans.AmcPlan]:
    """Plans of a launched package service only (the same gate as the catalog)."""
    return [p for p in amc_plans.all_plans() if p.service_id in launched]


# --- customer commands (E-380b/d) ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class NewSubscription:
    plan_code: str
    latitude: float
    longitude: float
    pincode: str
    preferred_weekday: int
    preferred_window: str
    address: str
    area: str
    instructions: str


def create_subscription(db: Session, customer: Customer, body: NewSubscription, now: datetime, *,
                        launched: Mapping[str, str], gst_rate_bps: int,
                        service_area: ServiceAreaConfig | None) -> CustomerSubscription:
    plan = amc_plans.plan_for(body.plan_code)
    if plan is None or plan.service_id not in launched:
        raise _refuse(ErrorCode.VALIDATION, "Unknown plan.", "plan_unknown", field="plan_code")
    if amc_plans.per_visit_quote(plan, gst_rate_bps) is None:
        raise _refuse(ErrorCode.VALIDATION, "This plan has no price yet.", "plan_not_priced", field="plan_code")
    if service_area is not None:
        require_serviceable(db, service_area, body.latitude, body.longitude)  # the visits would all be refused
    key = address_key(body.pincode, body.latitude, body.longitude)
    if _live(db, customer.id, plan.plan_code, key) is not None:
        raise _refuse(ErrorCode.CONFLICT, "You already have this plan at this address.", "subscription_exists")
    first = first_visit_on(now, body.preferred_weekday, body.preferred_window)
    sub = CustomerSubscription(
        id=f"cs-{uuid4().hex[:20]}", customer_id=customer.id, plan_code=plan.plan_code, service_id=plan.service_id,
        package_id=plan.package_id, quantity=plan.quantity, visits_per_period=plan.visits_per_period,
        period=plan.period, interval_days=plan.interval_days, address=body.address, area=body.area,
        instructions=body.instructions, latitude=body.latitude, longitude=body.longitude, pincode=body.pincode,
        address_key=key, preferred_weekday=body.preferred_weekday, preferred_window=body.preferred_window,
        first_visit_on=first, status=S.ACTIVE.value, paused_until=None, visits_done=0,
        next_visit_at=_at(first, body.preferred_window), cancel_reason=None, cancelled_at=None, version=1,
        created_at=now, updated_at=now)
    try:
        with db.begin_nested():  # a concurrent duplicate fails on `uq_customer_subscriptions_live`
            db.add(sub)
            db.flush()
    except IntegrityError:
        raise _refuse(ErrorCode.CONFLICT, "You already have this plan at this address.",
                      "subscription_exists") from None
    _audit(db, "amc.created", f"customer:{customer.id}", sub, now, after={"plan_code": sub.plan_code,
                                                                        "first_visit_on": first.isoformat()})
    return sub


def _live(db: Session, customer_id: str, plan_code: str, key: str) -> CustomerSubscription | None:
    return db.scalar(select(CustomerSubscription).where(
        CustomerSubscription.customer_id == customer_id, CustomerSubscription.plan_code == plan_code,
        CustomerSubscription.address_key == key, CustomerSubscription.status != S.CANCELLED.value))


def owned(db: Session, customer_id: str, sub_id: str) -> CustomerSubscription:
    sub = db.get(CustomerSubscription, sub_id)
    if sub is None or sub.customer_id != customer_id:  # another customer's is "not found", never "forbidden"
        raise _refuse(ErrorCode.NOT_FOUND, "No such subscription.", "subscription_not_found")
    return sub


def _cas(db: Session, sub: CustomerSubscription, now: datetime, **values: Any) -> None:
    """Compare-and-set on `version`: a concurrent change makes this a 409 `state_changed` (nothing written)."""
    done = db.execute(update(CustomerSubscription).where(
        CustomerSubscription.id == sub.id, CustomerSubscription.version == sub.version).values(
        **values, version=sub.version + 1, updated_at=now)).rowcount
    if done != 1:
        raise _refuse(ErrorCode.CONFLICT, "The subscription changed; reload it.", "state_changed")
    db.refresh(sub)


def pause(db: Session, customer: Customer, sub_id: str, until: date, now: datetime, *,
          max_days: int) -> CustomerSubscription:
    """Visits dated before `until` (IST) are skipped (audited); the scheduler resumes the subscription on `until`.
    Pausing a paused subscription moves its `until`."""
    sub = owned(db, customer.id, sub_id)
    if sub.status == S.CANCELLED.value:
        raise _refuse(ErrorCode.CONFLICT, "This subscription is cancelled.", "already_cancelled")
    today = ist_today(now)
    if not today < until <= today + timedelta(days=max_days):
        raise _refuse(ErrorCode.VALIDATION, f"Pause until a date after today and at most {max_days} days ahead.",
                      "pause_until_invalid", field="until", max_days=max_days)
    before = {"status": sub.status, "paused_until": sub.paused_until.isoformat() if sub.paused_until else None}
    _cas(db, sub, now, status=S.PAUSED.value, paused_until=until)
    _audit(db, "amc.paused", f"customer:{customer.id}", sub, now, before=before,
           after={"paused_until": until.isoformat()})
    return sub


def cancel(db: Session, customer: Customer, sub_id: str, reason_code: str, now: datetime) -> CustomerSubscription:
    sub = owned(db, customer.id, sub_id)
    if sub.status == S.CANCELLED.value:
        raise _refuse(ErrorCode.CONFLICT, "This subscription is already cancelled.", "already_cancelled")
    before = {"status": sub.status}
    _cas(db, sub, now, status=S.CANCELLED.value, paused_until=None, cancel_reason=reason_code, cancelled_at=now)
    _audit(db, "amc.cancelled", f"customer:{customer.id}", sub, now, before=before, reason_code=reason_code)
    return sub


def _audit(db: Session, kind: str, actor: str, sub: CustomerSubscription, now: datetime, **extra: Any) -> None:
    audit(db, kind=kind, actor=actor[:128], subject=sub.id, now=now, roles=() if actor == SYSTEM_ACTOR else
          ("customer",), department="D4", **extra)


# --- reads (E-380c/e) ----------------------------------------------------------------------------------------------


def visits_of(db: Session, sub_id: str) -> list[CustomerSubscriptionVisit]:
    return list(db.scalars(select(CustomerSubscriptionVisit).where(
        CustomerSubscriptionVisit.subscription_id == sub_id).order_by(CustomerSubscriptionVisit.visit_number)))


def visit_view(db: Session, visit: CustomerSubscriptionVisit) -> dict[str, Any]:
    from app.payments.service import payment_for_job  # local: payments imports the job modules

    view: dict[str, Any] = {"visit_number": visit.visit_number, "scheduled_at": iso(visit.scheduled_at),
                            "outcome": visit.outcome, "skip_reason": visit.skip_reason, "job_id": visit.job_id,
                            "job_status": None, "payment_status": None}
    if visit.job_id is not None:
        job = db.get(Job, visit.job_id)
        payment = payment_for_job(db, visit.job_id)
        view["job_status"] = job.status if job is not None else None
        view["payment_status"] = payment.status if payment is not None else None
    return view


# --- the scheduler task (`amc_visit_create`) ---------------------------------------------------------------------


@dataclass(frozen=True)
class VisitContext:
    """What a customer booking request would have from the app: the launched services, the enforced service area and
    the booking extras (payments, pricing, scheduled rules), built from the settings by `context_from_settings`."""

    launched: Mapping[str, str]
    service_area: ServiceAreaConfig | None
    extras: BookingExtras
    days_ahead: int
    auto_territory: bool = False


def context_from_settings(settings: Any, provider: PaymentProvider | None,
                          service_area: ServiceAreaConfig | None) -> VisitContext:
    """The same BookingExtras as `POST /customer/jobs` (customer_router.create_job), except the payment window of an
    AMC visit: AMC_VISIT_PAYMENT_EXPIRY_MINUTES (OPEN; default = the normal 15 minutes)."""
    from app.packages.catalog import launched_package_services

    extras = BookingExtras(
        pricing_enabled=settings.instant_pricing_enabled, gst_rate_bps=settings.instant_gst_rate_bps,
        payment_provider=provider if settings.instant_payments_enabled else None,
        freeze_cancellation_policy=settings.instant_cancellation_enabled,
        payment_expiry_minutes=settings.amc_visit_payment_expiry_minutes,
        pilot_default_cap=(settings.service_area_pilot_daily_cap_default
                           if settings.service_area_status_enforcement_enabled else None),
        scheduled_booking_enabled=settings.instant_scheduled_booking_enabled,
        asap_lead_minutes=settings.instant_asap_lead_minutes,
        scheduled_min_notice_minutes=settings.instant_scheduled_min_notice_minutes,
        territory_from_pincode=settings.instant_territory_from_pincode)
    return VisitContext(launched=launched_package_services(settings.bathroom_cleaning_customer_enabled),
                        service_area=service_area, extras=extras, days_ahead=settings.amc_visit_create_days_ahead,
                        auto_territory=settings.instant_auto_territory)


def _reason_of(error: ApiError) -> str:
    details = error.details
    if isinstance(details, dict) and details.get("reason"):
        return str(details["reason"])[:64]
    if isinstance(details, list) and details and isinstance(details[0], dict) and details[0].get("type"):
        return str(details[0]["type"])[:64]
    return str(error.code.value)


def _record_visit(db: Session, sub: CustomerSubscription, number: int, at: datetime, now: datetime, *,
                  job_id: str | None, reason: str | None) -> None:
    db.add(CustomerSubscriptionVisit(subscription_id=sub.id, visit_number=number, scheduled_at=at,
                                     outcome="created" if job_id else "skipped", job_id=job_id, skip_reason=reason,
                                     created_at=now))
    db.flush()
    _cas(db, sub, now, visits_done=number, next_visit_at=visit_at(sub, number + 1))
    if job_id is not None:
        _audit(db, "amc.visit_created", SYSTEM_ACTOR, sub, now, after={"visit_number": number, "job_id": job_id})
    else:
        _audit(db, "amc.visit_skipped", SYSTEM_ACTOR, sub, now, reason_code=reason,
               after={"visit_number": number, "scheduled_at": iso(at)})


def visit_request(sub: CustomerSubscription, at: datetime) -> dict[str, Any]:
    """The booking a customer would send for this visit (E-42 scheduled package booking)."""
    return {"service_id": sub.service_id, "package_id": sub.package_id, "quantity": sub.quantity,
            "scheduled_at": at, "timing": "scheduled", "latitude": sub.latitude, "longitude": sub.longitude,
            "address": sub.address, "area": sub.area, "instructions": sub.instructions, "pincode": sub.pincode}


def process_one(db: Session, sub_id: str, now: datetime, ctx: VisitContext) -> tuple[str, str | None] | None:
    """The next visit of one subscription, if due: ("created", job_id) | ("skipped", reason) | None (not due).
    The caller commits; a non-booking error propagates (the caller rolls back; retried next run)."""
    sub = db.get(CustomerSubscription, sub_id)
    if sub is None or sub.status == S.CANCELLED.value:
        return None
    at = _aware(sub.next_visit_at)
    if at > now + timedelta(days=ctx.days_ahead):
        return None
    number = sub.visits_done + 1
    reason: str | None = None
    if sub.status == S.PAUSED.value and sub.paused_until is not None and at.astimezone(
            SCHEDULE_TIMEZONE).date() < sub.paused_until:
        reason = "paused"
    elif at < now + timedelta(minutes=ctx.extras.scheduled_min_notice_minutes):
        reason = "too_late"  # e.g. after downtime: never a visit with less than the scheduled notice
    customer = db.get(Customer, sub.customer_id)
    if reason is None and (customer is None or not customer.active):
        reason = "customer_inactive"
    if reason is not None:
        _record_visit(db, sub, number, at, now, job_id=None, reason=reason)
        return "skipped", reason
    assert customer is not None
    try:
        with db.begin_nested():
            job, _created = create_package_job(db, customer, f"amc-{sub.id}-{number}", visit_request(sub, at), now,
                                               ctx.launched, service_area=ctx.service_area,
                                               auto_territory=ctx.auto_territory, extras=ctx.extras)
    except ApiError as error:
        if error.code not in SKIP_CODES:
            raise
        reason = _reason_of(error)
        _record_visit(db, sub, number, at, now, job_id=None, reason=reason)
        return "skipped", reason
    _record_visit(db, sub, number, at, now, job_id=job.id, reason=None)
    return "created", job.id


def resume_due(db: Session, now: datetime) -> list[str]:
    """Paused subscriptions whose `paused_until` (IST) has come: active again (audited `amc.resumed`)."""
    today = ist_today(now)
    resumed = []
    for sub in list(db.scalars(select(CustomerSubscription).where(CustomerSubscription.status == S.PAUSED.value,
                                                                  CustomerSubscription.paused_until <= today))):
        _cas(db, sub, now, status=S.ACTIVE.value, paused_until=None)
        _audit(db, "amc.resumed", SYSTEM_ACTOR, sub, now, after={"status": "active"})
        resumed.append(sub.id)
    return resumed


def run_visits(database: Any, now: datetime, ctx: VisitContext, *, batch: int = 100) -> dict[str, Any]:
    """One scheduler run: resume what is due, then at most one visit per due subscription (each in its own
    transaction; a later run catches up). Idempotent: the visit row is unique per (subscription, number) and the job
    key `amc-<sub>-<n>` is unique per customer, so a concurrent or repeated run creates nothing twice."""
    created: list[str] = []
    skipped: list[dict[str, str]] = []
    failed: list[str] = []
    with database.session_factory() as session:
        resumed = resume_due(session, now)
        session.commit()
        due = list(session.scalars(select(CustomerSubscription.id).where(
            CustomerSubscription.status != S.CANCELLED.value,
            CustomerSubscription.next_visit_at <= now + timedelta(days=ctx.days_ahead)).order_by(
            CustomerSubscription.next_visit_at, CustomerSubscription.id).limit(batch)))
    for sub_id in due:
        with database.session_factory() as session:
            try:
                result = process_one(session, sub_id, now, ctx)
                session.commit()
            except Exception:  # noqa: BLE001 - rolled back; retried at the next run
                session.rollback()
                failed.append(sub_id)
                continue
        if result is None:
            continue
        if result[0] == "created":
            created.append(str(result[1]))
        else:
            skipped.append({"subscription_id": sub_id, "reason": str(result[1])})
    return {"resumed": resumed, "created": created, "skipped": skipped, "failed": failed}
