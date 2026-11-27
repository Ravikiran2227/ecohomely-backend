"""Segments and campaigns (contract 17.1, GRW-SEG-001, GRW-CMP-001; handover 10N). Staff realm, MARKETING_ENABLED.

    POST/GET /operations/segments, GET /operations/segments/{id}/count?channel=&purpose=   E-350  MK, DH(D8); AU view
    POST /operations/campaigns  (Idempotency-Key)                                          E-351  MK
    POST /operations/campaigns/{id}/decision                                               E-352  DH(D8), never proposer
    POST /operations/campaigns/{id}/stop                                                   E-353  MK, DH(D8), SA
    GET  /operations/campaigns, /operations/campaigns/{id}/results                        E-355  MK, DH(D8), FO, FA, AU
    task `campaign_send` (MARKETING_CAMPAIGN_SEND_ENABLED)                                 E-354

Members are computed from 05 data at the time of asking: Instant customers (`customers` + `jobs`) and Regular customers
known to the read model (`regular_rm_bookings.customer_uid`) who have a 05 customer account (`customers.auth_subject`);
a Regular customer without one cannot be reached and is not a member. No member list, no export: counts and at most 5
masked samples. Sending: per recipient at send time the consent ledger (channel + `marketing`; fails closed), the cap
per person per 7 days, quiet hours (held to their end), a per-run rate limit and the audience alarm (the campaign is
stopped, never sent to an audience above the alarm). The sender is the mock: production refuses
MARKETING_CAMPAIGN_SEND_ENABLED until a real adapter exists."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, require_staff_role
from app.consent.models import ConsentPurpose, ConsentRecord, SubjectType
from app.consent.service import is_allowed
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.models import Customer
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.idempotency.service import run_once
from app.jobs.models import Job
from app.marketing.campaign_models import CampaignRecipient, MarketingCampaign, MarketingSegment
from app.marketing.campaign_models import CampaignStatus as CS
from app.marketing.templates import template_for
from app.schedule.service import SCHEDULE_TIMEZONE
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession
from app.workspace.router import heads

router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[a-z0-9_]+$")]
Pincode = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{5}$")]
DEPARTMENT = "D8"
SAMPLE_SIZE = 5


def _refuse(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _writer(actor: StaffActor) -> bool:
    return R.MK in actor.roles or heads(actor, DEPARTMENT)


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise _refuse(ErrorCode.FORBIDDEN, message, "department_scope", department=DEPARTMENT)


def _log(db: Session, kind: str, actor: StaffActor | str, subject: str, now: datetime, **extra: Any) -> None:
    who = actor if isinstance(actor, str) else actor.subject
    roles = () if isinstance(actor, str) else tuple(sorted(r.value for r in actor.roles))
    audit(db, kind=kind, actor=who, subject=subject, now=now, roles=roles, department=DEPARTMENT, **extra)


def _validated(model: type[BaseModel], raw: Any) -> Any:
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.",
                       details=[{"loc": ["body", *e["loc"]], "msg": e["msg"], "type": e["type"]}
                                for e in exc.errors()]) from None


def _masked(name: str) -> str:
    parts = name.split()
    return (parts[0] if parts else "Customer") + (f" {parts[-1][0]}." if len(parts) > 1 else "")


# --- segments (E-350) ------------------------------------------------------------------------------------------------


class SegmentRules(BaseModel):
    """Every rule is optional; all given rules must hold (AND). Amounts are paise (staff side only)."""

    model_config = ConfigDict(extra="forbid")
    product: Literal["instant", "regular", "any"] = "any"
    new_within_days: Annotated[int, Field(ge=1, le=365)] | None = None  # account created within N days
    lapsed_days: Annotated[int, Field(ge=1, le=730)] | None = None  # completed before, none in the last N days
    min_spend_minor: Annotated[int, Field(ge=0)] | None = None  # completed jobs/bookings, all time
    max_spend_minor: Annotated[int, Field(ge=0)] | None = None
    pincodes: Annotated[list[Pincode], Field(max_length=200)] | None = None
    zones: Annotated[list[Annotated[str, StringConstraints(max_length=64)]], Field(max_length=50)] | None = None
    services: Annotated[list[Annotated[str, StringConstraints(max_length=100)]], Field(max_length=20)] | None = None


class SegmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    rules: SegmentRules


def members(db: Session, rules: dict[str, Any], now: datetime) -> list[Customer]:
    """The active customers matching `rules`, ordered by id. Computed, never stored."""
    from app.regular_rm.models import RegularRmBooking
    from app.service_area.status_models import ServiceAreaPincode

    r = SegmentRules.model_validate(rules)
    customers = {c.id: c for c in db.scalars(select(Customer).where(Customer.active.is_(True)))}
    facts: dict[str, dict[str, Any]] = {cid: {"instant": False, "regular": False, "spend": 0, "last": None,
                                              "pincodes": set(), "services": set()} for cid in customers}
    for job in db.scalars(select(Job).where(Job.customer_id.in_(list(customers)))):
        f = facts[job.customer_id]
        f["instant"] = True
        if job.service_pincode:
            f["pincodes"].add(job.service_pincode)
        f["services"].update(v.lower() for v in (job.service_category, job.package_id) if v)
        if job.status == "completed":
            f["spend"] += job.total_minor or 0
            at = _aware(job.scheduled_at)
            f["last"] = at if f["last"] is None or at > f["last"] else f["last"]
    by_uid = {c.auth_subject: c.id for c in customers.values() if c.auth_subject}
    if by_uid:
        for row in db.scalars(select(RegularRmBooking).where(RegularRmBooking.customer_uid.in_(list(by_uid)))):
            f = facts[by_uid[row.customer_uid]]
            f["regular"] = True
            if row.profession:
                f["services"].add(row.profession.lower())
            if row.status == "completed":
                f["spend"] += row.total_minor or 0
                at = _aware(row.occurred_at)
                f["last"] = at if f["last"] is None or at > f["last"] else f["last"]
    pincodes = set(r.pincodes or [])
    if r.zones:
        pincodes |= set(db.scalars(select(ServiceAreaPincode.pincode).where(ServiceAreaPincode.zone.in_(r.zones))))
    wanted_services = {s.lower() for s in r.services or []}
    out = []
    for cid in sorted(customers):
        f, c = facts[cid], customers[cid]
        if r.product == "instant" and not f["instant"] or r.product == "regular" and not f["regular"]:
            continue
        if r.new_within_days is not None and (c.created_at is None or _aware(c.created_at) < now - timedelta(
                days=r.new_within_days)):
            continue
        if r.lapsed_days is not None and (f["last"] is None or f["last"] >= now - timedelta(days=r.lapsed_days)):
            continue
        if r.min_spend_minor is not None and f["spend"] < r.min_spend_minor:
            continue
        if r.max_spend_minor is not None and f["spend"] > r.max_spend_minor:
            continue
        if (r.pincodes or r.zones) and not f["pincodes"] & pincodes:
            continue
        if wanted_services and not f["services"] & wanted_services:
            continue
        out.append(c)
    return out


def _segment(db: Session, segment_id: str) -> MarketingSegment:
    row = db.get(MarketingSegment, segment_id)
    if row is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such segment.", "segment_not_found")
    return row


def _segment_view(db: Session, row: MarketingSegment, now: datetime) -> dict[str, Any]:
    found = members(db, row.rules, now)
    return {"id": row.id, "name": row.name, "rules": row.rules, "count": len(found),
            "masked_samples": [_masked(c.name) for c in found[:SAMPLE_SIZE]], "created_by": row.created_by,
            "created_at": _iso(row.created_at)}


@router.post("/segments", status_code=201)
def create_segment(raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """E-350: 201 `{id: "sg-...", name, rules, count, masked_samples[<= 5]}`."""
    _need(_writer(actor), "Marketing (MK) and the head of D8 build segments.")
    body: SegmentBody = _validated(SegmentBody, raw)
    row = MarketingSegment(id=f"sg-{uuid4().hex[:16]}", name=body.name,
                           rules=body.rules.model_dump(exclude_none=True), created_by=actor.subject, created_at=now)
    db.add(row)
    db.flush()
    _log(db, "marketing.segment_created", actor, row.id, now, after={"rules": row.rules})
    return _segment_view(db, row, now)


@router.get("/segments")
def list_segments(actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    _need(_writer(actor) or R.AU in actor.roles, "Marketing, the head of D8 and AU see segments.")
    rows = db.scalars(select(MarketingSegment).order_by(MarketingSegment.created_at.desc(), MarketingSegment.id))
    return {"items": [_segment_view(db, r, now) for r in rows]}


@router.get("/segments/{segment_id}/count")
def segment_count(segment_id: str, actor: AnyStaff, db: DbSession, now: Now,
                  channel: Literal["push", "sms"] = "push",
                  purpose: Literal["marketing"] = "marketing") -> dict[str, Any]:
    """E-350: `{count, reachable}`: members, and members with a current opt-in for `channel` + `purpose`."""
    _need(_writer(actor) or R.AU in actor.roles, "Marketing, the head of D8 and AU see segments.")
    found = members(db, _segment(db, segment_id).rules, now)
    reachable = sum(1 for c in found if is_allowed(db, SubjectType.CUSTOMER, c.id, channel, purpose))
    return {"segment_id": segment_id, "channel": channel, "purpose": purpose, "count": len(found),
            "reachable": reachable}


# --- campaigns (E-351 .. E-355) --------------------------------------------------------------------------------------


class CampaignBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segment_id: Annotated[str, StringConstraints(max_length=40)]
    channel: Annotated[str, StringConstraints(max_length=16)]
    template_id: Annotated[str, StringConstraints(max_length=64)]
    purpose: Literal["marketing"]
    schedule_at: datetime


def in_quiet_hours(at: datetime, start_hour: int, end_hour: int) -> bool:
    hour = at.astimezone(SCHEDULE_TIMEZONE).hour
    return hour >= start_hour or hour < end_hour if start_hour > end_hour else start_hour <= hour < end_hour


def sent_in_7_days(db: Session, customer_id: str, now: datetime) -> int:
    return int(db.scalar(select(func.count()).select_from(CampaignRecipient).where(
        CampaignRecipient.customer_id == customer_id, CampaignRecipient.status == "sent",
        CampaignRecipient.created_at >= now - timedelta(days=7))) or 0)


def _campaign(db: Session, campaign_id: str) -> MarketingCampaign:
    row = db.get(MarketingCampaign, campaign_id)
    if row is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such campaign.", "campaign_not_found")
    return row


def _campaign_view(row: MarketingCampaign) -> dict[str, Any]:
    return {"id": row.id, "segment_id": row.segment_id, "channel": row.channel, "template_id": row.template_id,
            "purpose": row.purpose, "schedule_at": _iso(row.schedule_at), "status": row.status,
            "audience_estimate": row.audience_estimate, "proposed_by": row.proposed_by,
            "decided_by": row.decided_by, "decided_at": _iso(row.decided_at), "decision_reason": row.decision_reason,
            "stopped_by": row.stopped_by, "stopped_at": _iso(row.stopped_at), "stop_reason": row.stop_reason,
            "completed_at": _iso(row.completed_at), "created_at": _iso(row.created_at)}


def _cas(db: Session, row: MarketingCampaign, now: datetime, expected: set[str], **values: Any) -> None:
    done = db.execute(update(MarketingCampaign).where(
        MarketingCampaign.id == row.id, MarketingCampaign.version == row.version,
        MarketingCampaign.status.in_(expected)).values(**values, version=row.version + 1, updated_at=now)).rowcount
    if done != 1:
        raise _refuse(ErrorCode.CONFLICT, "This campaign changed; reload.", "state_changed")
    db.refresh(row)


@router.post("/campaigns", status_code=201)
def propose_campaign(raw: Annotated[Any, Body()], key: IdempotencyKey, actor: AnyStaff, db: DbSession, now: Now,
                     request: Request, response: Response) -> dict[str, Any]:
    """E-351 (MK): 201 `{id: "cm-...", status: "proposed", audience_estimate, blocked_by_caps, blocked_by_quiet_hours}`;
    422 `channel_not_enabled` (whatsapp, email, anything but push/sms), `template_missing` (unknown, wrong channel, or
    SMS without an approved DLT id), `segment_empty`, `schedule_in_past`; 404 `segment_not_found`."""
    _need(R.MK in actor.roles, "Only Marketing (MK) proposes campaigns.")
    body: CampaignBody = _validated(CampaignBody, raw)
    settings = request.app.state.settings
    if body.channel not in ("push", "sms"):
        raise _refuse(ErrorCode.VALIDATION, "Campaigns are push or SMS only.", "channel_not_enabled",
                      channel=body.channel)
    template = template_for(body.template_id)
    if template is None or template.channel != body.channel or not template.usable:
        raise _refuse(ErrorCode.VALIDATION, "No usable template for this channel.", "template_missing")
    schedule_at = _aware(body.schedule_at)
    if schedule_at < now - timedelta(minutes=5):
        raise _refuse(ErrorCode.VALIDATION, "The schedule is in the past.", "schedule_in_past")
    segment = _segment(db, body.segment_id)

    def produce() -> tuple[int, Any]:
        found = members(db, segment.rules, now)
        if not found:
            raise _refuse(ErrorCode.VALIDATION, "The segment has no members.", "segment_empty")
        reachable = [c for c in found if is_allowed(db, SubjectType.CUSTOMER, c.id, body.channel,
                                                    ConsentPurpose.MARKETING.value)]
        capped = sum(1 for c in reachable if sent_in_7_days(db, c.id, now) >= settings.marketing_max_per_person_per_7d)
        row = MarketingCampaign(id=f"cm-{uuid4().hex[:16]}", segment_id=segment.id, channel=body.channel,
                                template_id=template.template_id, purpose="marketing", schedule_at=schedule_at,
                                status=CS.PROPOSED.value, audience_estimate=len(reachable) - capped,
                                proposed_by=actor.subject, version=1, created_at=now, updated_at=now)
        db.add(row)
        db.flush()
        _log(db, "marketing.campaign_proposed", actor, row.id, now,
             after={"segment_id": segment.id, "channel": row.channel, "audience_estimate": row.audience_estimate})
        return 201, {**_campaign_view(row), "blocked_by_caps": capped,
                     "blocked_by_quiet_hours": in_quiet_hours(schedule_at, settings.marketing_quiet_start_hour,
                                                              settings.marketing_quiet_end_hour)}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="marketing.campaign", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    reason_code: ReasonCode | None = None


@router.post("/campaigns/{campaign_id}/decision")
def decide_campaign(campaign_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
                    now: Now) -> dict[str, Any]:
    """E-352 (kind `campaign`): the head of D8, never the proposer. approve -> `scheduled`; reject -> `rejected`
    (reason required). 409 `separation_of_duties`, `already_decided`, `state_changed`."""
    _need(heads(actor, DEPARTMENT), "Only the head of D8 approves campaigns.")
    body: DecisionBody = _validated(DecisionBody, raw)
    row = _campaign(db, campaign_id)
    if row.proposed_by == actor.subject:
        raise _refuse(ErrorCode.CONFLICT, "The proposer never approves their own campaign.", "separation_of_duties")
    if row.status != CS.PROPOSED.value:
        raise _refuse(ErrorCode.CONFLICT, "This campaign was already decided.", "already_decided")
    if body.decision == "reject" and body.reason_code is None:
        raise _refuse(ErrorCode.VALIDATION, "A rejection needs a reason code.", "reason_required")
    target = CS.SCHEDULED.value if body.decision == "approve" else CS.REJECTED.value
    with _refusals_roll_back(db):
        _cas(db, row, now, {CS.PROPOSED.value}, status=target, decided_by=actor.subject, decided_at=now,
             decision_reason=body.reason_code)
        _log(db, f"marketing.campaign_{'approved' if target == CS.SCHEDULED.value else 'rejected'}", actor, row.id,
             now, reason_code=body.reason_code)
    return _campaign_view(row)


class StopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: ReasonCode


@router.post("/campaigns/{campaign_id}/stop")
def stop_campaign(campaign_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
                  now: Now) -> dict[str, Any]:
    """E-353 (MK, DH(D8), SA; one person, immediate): remaining sends stopped. 409 `state_changed` once finished."""
    _need(_writer(actor) or R.SA in actor.roles, "Marketing, the head of D8 or SA stops campaigns.")
    body: StopBody = _validated(StopBody, raw)
    row = _campaign(db, campaign_id)
    with _refusals_roll_back(db):
        _cas(db, row, now, {CS.PROPOSED.value, CS.SCHEDULED.value, CS.SENDING.value}, status=CS.STOPPED.value,
             stopped_by=actor.subject, stopped_at=now, stop_reason=body.reason_code)
        _log(db, "marketing.campaign_stopped", actor, row.id, now, reason_code=body.reason_code)
    return _campaign_view(row)


def _viewer(actor: StaffActor) -> bool:
    return _writer(actor) or bool(actor.roles & {R.FO, R.FA, R.AU})


@router.get("/campaigns")
def list_campaigns(actor: AnyStaff, db: DbSession,
                   status: Annotated[str | None, Query(max_length=16)] = None) -> dict[str, Any]:
    _need(_viewer(actor), "Marketing, the head of D8, Finance and AU see campaigns.")
    query = select(MarketingCampaign)
    if status is not None:
        query = query.where(MarketingCampaign.status == status)
    return {"items": [_campaign_view(r) for r in db.scalars(query.order_by(MarketingCampaign.created_at.desc(),
                                                                           MarketingCampaign.id))]}


def opted_out_within_7d(db: Session, customer_id: str, channel: str, sent_at: datetime) -> bool:
    """E-355 / 17.4: the recipient withdrew marketing consent for the channel within 7 days after the send."""
    at = _aware(sent_at)
    return db.scalar(select(ConsentRecord.id).where(
        ConsentRecord.subject_type == SubjectType.CUSTOMER.value, ConsentRecord.subject_id == customer_id,
        ConsentRecord.channel == channel, ConsentRecord.purpose == ConsentPurpose.MARKETING.value,
        ConsentRecord.opt_in.is_(False), ConsentRecord.recorded_at >= at,
        ConsentRecord.recorded_at <= at + timedelta(days=7)).limit(1)) is not None


def _coupon_figures(db: Session, campaign_id: str) -> dict[str, int | None]:
    from app.marketing.coupon_models import MarketingCoupon
    from app.marketing.coupons import coupons_for_campaign

    if db.scalar(select(MarketingCoupon.id).where(MarketingCoupon.campaign_id == campaign_id).limit(1)) is None:
        return {"coupon_redemptions": None, "cost_minor": None}
    count, cost = coupons_for_campaign(db, campaign_id)
    return {"coupon_redemptions": count, "cost_minor": cost}


@router.get("/campaigns/{campaign_id}/results")
def campaign_results(campaign_id: str, actor: AnyStaff, db: DbSession) -> dict[str, Any]:
    """E-355: counts only. Opt-outs = recipients sent to whose marketing consent for the channel was withdrawn within 7
    days after the send. Coupon redemptions (reserved + redeemed) and cost (discounts of redeemed ones) of the
    campaign's coupons (17.2); null when the campaign has no coupon. Attribution is HOLD (GRW-ATR-001)."""
    _need(_viewer(actor), "Marketing, the head of D8, Finance and AU see campaigns.")
    row = _campaign(db, campaign_id)
    rows = list(db.scalars(select(CampaignRecipient).where(CampaignRecipient.campaign_id == row.id)))
    sent = [r for r in rows if r.status == "sent"]
    opt_outs = sum(1 for r in sent if opted_out_within_7d(db, r.customer_id, row.channel, r.created_at))
    suppressed = Counter(r.reason for r in rows if r.status == "suppressed")
    return {"campaign_id": row.id, "status": row.status, "sent": len(sent),
            "suppressed": dict(sorted(suppressed.items())), "failed": sum(1 for r in rows if r.status == "failed"),
            "opt_outs_7d": opt_outs, **_coupon_figures(db, row.id),
            "attributed_jobs": None, "attribution": "not_enabled"}


# --- the send task (E-354) -------------------------------------------------------------------------------------------


class MockMarketingSender:
    """Local only: records (campaign, customer, channel); never contacts anyone. Production refuses it (Settings)."""

    name = "mock"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send(self, campaign_id: str, customer: Customer, channel: str, template_id: str) -> None:
        self.sent.append((campaign_id, customer.id, channel))


SENDER = MockMarketingSender()


def _result(db: Session, campaign: MarketingCampaign, customer_id: str, status: str, reason: str | None,
            now: datetime) -> bool:
    try:
        with db.begin_nested():
            db.add(CampaignRecipient(campaign_id=campaign.id, customer_id=customer_id, status=status, reason=reason,
                                     created_at=now))
            db.flush()
    except IntegrityError:
        return False  # already handled by an earlier or concurrent run
    return True


def run_sends(database: Any, settings: Any, now: datetime, sender: Any = None) -> dict[str, Any]:
    """One run: every due campaign (scheduled or sending, `schedule_at` passed, not in quiet hours), at most
    MARKETING_SENDS_PER_MINUTE recipients in total. Idempotent: one result row per campaign and customer."""
    sender = sender or SENDER
    budget = settings.marketing_sends_per_minute
    report: dict[str, Any] = {"held_quiet_hours": False, "campaigns": {}, "stopped_alarm": []}
    if in_quiet_hours(now, settings.marketing_quiet_start_hour, settings.marketing_quiet_end_hour):
        report["held_quiet_hours"] = True
        return report
    with database.session_factory() as db:
        due = list(db.scalars(select(MarketingCampaign).where(
            MarketingCampaign.status.in_([CS.SCHEDULED.value, CS.SENDING.value]),
            MarketingCampaign.schedule_at <= now).order_by(MarketingCampaign.schedule_at, MarketingCampaign.id)))
        for campaign in due:
            found = members(db, db.get(MarketingSegment, campaign.segment_id).rules, now)
            if len(found) > settings.marketing_audience_alarm:
                _cas(db, campaign, now, {CS.SCHEDULED.value, CS.SENDING.value}, status=CS.STOPPED.value,
                     stopped_by="system", stopped_at=now, stop_reason="audience_alarm")
                _log(db, "marketing.audience_alarm", "system", campaign.id, now,
                     after={"members": len(found), "alarm": settings.marketing_audience_alarm})
                db.commit()
                report["stopped_alarm"].append(campaign.id)
                continue
            if campaign.status == CS.SCHEDULED.value:
                try:
                    _cas(db, campaign, now, {CS.SCHEDULED.value}, status=CS.SENDING.value)
                except ApiError:  # stopped meanwhile: nothing was written
                    continue
            done = set(db.scalars(select(CampaignRecipient.customer_id).where(
                CampaignRecipient.campaign_id == campaign.id)))
            counts: Counter[str] = Counter()
            for customer in found:
                if customer.id in done:
                    continue
                if budget <= 0:
                    break
                if not is_allowed(db, SubjectType.CUSTOMER, customer.id, campaign.channel,
                                  ConsentPurpose.MARKETING.value):
                    status, reason = "suppressed", "no_consent"
                elif sent_in_7_days(db, customer.id, now) >= settings.marketing_max_per_person_per_7d:
                    status, reason = "suppressed", "cap"
                elif campaign.channel == "sms" and not customer.phone_e164:
                    status, reason = "suppressed", "no_phone"
                else:
                    try:
                        sender.send(campaign.id, customer, campaign.channel, campaign.template_id)
                        status, reason = "sent", None
                        budget -= 1
                    except Exception:  # noqa: BLE001 - recorded as failed; never retried automatically
                        status, reason = "failed", "provider_error"
                if _result(db, campaign, customer.id, status, reason, now):
                    counts[f"{status}:{reason}" if reason else status] += 1
            finished = db.scalar(select(func.count()).select_from(CampaignRecipient).where(
                CampaignRecipient.campaign_id == campaign.id)) >= len(found)
            if finished:
                try:
                    _cas(db, campaign, now, {CS.SENDING.value}, status=CS.COMPLETED.value, completed_at=now)
                    _log(db, "marketing.campaign_completed", "system", campaign.id, now)
                except ApiError:  # stopped meanwhile: it stays stopped
                    finished = False
            if counts:
                _log(db, "marketing.send_run", "system", campaign.id, now, after=dict(counts))
            db.commit()
            report["campaigns"][campaign.id] = {"results": dict(counts), "completed": finished}
    return report
