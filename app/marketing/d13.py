"""Department 13 content calendar and leads (handover v1.32 10P item 3; NEW / RECONSTRUCTED, CR-T80, CR-T81). Staff
realm, MARKETING_ENABLED.

    POST /operations/social-calendar                      SM, DH(D13)
    GET  /operations/social-calendar?from=&to=&status=    SM, DH(D13); MK, DH(D8), SA, AU view
    PATCH /operations/social-calendar/{id}                SM, DH(D13)  (`version` compare-and-set)
    POST /operations/leads                                SM, DH(D13); CS (a caller asks to be contacted)
    GET  /operations/leads?status=&mine=                  SM, DH(D13); SA, AU view (phone always masked)
    GET  /operations/leads/{id}                           as the list; the full phone only for the assignee (audited)
    claim / release / reassign                            the workspace routes `/operations/work-items/lead/{id}/...`
                                                          (SM claims; DH(D13) reassigns with a reason)
    POST /operations/leads/{id}/status                   the assignee or DH(D13): contacted | closed (reason)
    POST /operations/leads/{id}/convert                   the assignee or DH(D13): {customer_id}; the phone must match
    task `lead_retention` (daily)                         erases the phone of closed / converted leads after
                                                          LEAD_RETENTION_DAYS

Queue kind `lead` (D13, claim SM): new and contacted leads; first contact due LEAD_FIRST_CONTACT_HOURS after capture.
Every action is audited (department D13)."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ErrorCode
from app.customers.models import Customer
from app.marketing.agencies import _body, _iso, _log, _need, _refuse, _writer
from app.marketing.agency_models import CHANNELS, MarketingAgency
from app.marketing.d13_models import LEAD_SOURCES, MarketingLead, SocialCalendarEntry
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession
from app.workspace.models import WorkItemAssignment
from app.workspace.router import heads

router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
DEPARTMENT = "D13"
Text200 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Channel = Literal["facebook", "instagram", "youtube", "linkedin", "x", "google_business"]
Channels = Annotated[list[Channel], Field(min_length=1, max_length=len(CHANNELS))]
Ref = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[a-z0-9_]+$")]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\+91[6-9][0-9]{9}$")]
Pincode = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[1-9][0-9]{5}$")]


def _calendar_viewer(actor: StaffActor) -> bool:
    return _writer(actor) or R.MK in actor.roles or heads(actor, "D8") or bool(actor.roles & {R.SA, R.AU})


def _cas(db: Session, model: Any, row: Any, version: int, now: datetime, **values: Any) -> None:
    done = db.execute(update(model).where(model.id == row.id, model.version == version).values(
        **values, version=version + 1, updated_at=now)).rowcount
    if done != 1:
        raise _refuse(ErrorCode.CONFLICT, "This record changed; reload.", "state_changed")
    db.refresh(row)


# --- content calendar ---------------------------------------------------------------------------------------------


class CalendarBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Text200
    channels: Channels
    planned_at: AwareDatetime
    agency_id: Annotated[str, StringConstraints(max_length=40)] | None = None
    postiz_ref: Ref | None = None
    note: Note | None = None


class CalendarPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Annotated[int, Field(ge=1)]
    title: Text200 | None = None
    channels: Channels | None = None
    planned_at: AwareDatetime | None = None
    status: Literal["planned", "published", "cancelled"] | None = None
    postiz_ref: Ref | None = None
    note: Note | None = None


def _calendar_view(row: SocialCalendarEntry) -> dict[str, Any]:
    return {"id": row.id, "title": row.title, "channels": row.channels, "planned_at": _iso(row.planned_at),
            "status": row.status, "agency_id": row.agency_id, "postiz_ref": row.postiz_ref, "note": row.note,
            "version": row.version, "created_by": row.created_by, "updated_by": row.updated_by,
            "created_at": _iso(row.created_at), "updated_at": _iso(row.updated_at)}


def _check_agency(db: Session, agency_id: str | None) -> None:
    if agency_id is not None and db.get(MarketingAgency, agency_id) is None:
        raise _refuse(ErrorCode.VALIDATION, "No such agency.", "agency_unknown")


@router.post("/social-calendar", status_code=201)
def create_calendar_entry(raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """A post approved in Postiz, entered by hand (no post text, no media, no secret: 422 `secret_not_allowed`)."""
    _need(_writer(actor), "Social media (SM) and the head of D13 keep the content calendar.")
    body: CalendarBody = _body(CalendarBody, raw)
    _check_agency(db, body.agency_id)
    row = SocialCalendarEntry(id=f"cal-{uuid4().hex[:16]}", title=body.title, channels=sorted(set(body.channels)),
                              planned_at=body.planned_at, status="planned", agency_id=body.agency_id,
                              postiz_ref=body.postiz_ref, note=body.note, created_by=actor.subject,
                              updated_by=actor.subject, version=1, created_at=now, updated_at=now)
    db.add(row)
    db.flush()
    _log(db, "d13.calendar_created", actor, row.id, now, after={"channels": row.channels, "planned_at": _iso(
        row.planned_at)})
    return _calendar_view(row)


@router.get("/social-calendar")
def list_calendar(actor: AnyStaff, db: DbSession, start: Annotated[datetime | None, Query(alias="from")] = None,
                  end: Annotated[datetime | None, Query(alias="to")] = None,
                  status: Literal["planned", "published", "cancelled"] | None = None) -> dict[str, Any]:
    _need(_calendar_viewer(actor), "Marketing, social media, SA and AU see the content calendar.")
    query = select(SocialCalendarEntry)
    if start is not None:
        query = query.where(SocialCalendarEntry.planned_at >= start)
    if end is not None:
        query = query.where(SocialCalendarEntry.planned_at < end)
    if status is not None:
        query = query.where(SocialCalendarEntry.status == status)
    rows = db.scalars(query.order_by(SocialCalendarEntry.planned_at, SocialCalendarEntry.id).limit(500))
    return {"items": [_calendar_view(r) for r in rows]}


@router.patch("/social-calendar/{entry_id}")
def update_calendar_entry(entry_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
                          now: Now) -> dict[str, Any]:
    """Change an entry (compare-and-set on `version`: 409 `state_changed`). A cancelled entry stays cancelled."""
    _need(_writer(actor), "Social media (SM) and the head of D13 keep the content calendar.")
    body: CalendarPatch = _body(CalendarPatch, raw)
    row = db.get(SocialCalendarEntry, entry_id)
    if row is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such calendar entry.", "calendar_entry_not_found")
    if row.status == "cancelled":
        raise _refuse(ErrorCode.CONFLICT, "A cancelled entry is final.", "state_changed")
    values = body.model_dump(exclude_unset=True, exclude={"version"})
    if "channels" in values:
        values["channels"] = sorted(set(values["channels"]))
    before = _calendar_view(row)
    with _refusals_roll_back(db):
        _cas(db, SocialCalendarEntry, row, body.version, now, updated_by=actor.subject, **values)
        _log(db, "d13.calendar_updated", actor, row.id, now, before={k: before[k] for k in values},
             after={k: _calendar_view(row)[k] for k in values})
    return _calendar_view(row)


# --- leads ------------------------------------------------------------------------------------------------------------


class LeadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal[LEAD_SOURCES]  # type: ignore[valid-type]
    name: Text200
    phone: Phone
    consent_contact: bool
    pincode: Pincode | None = None
    service_interest: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = None
    note: Note | None = None


def _masked_phone(phone: str | None) -> str | None:
    return None if phone is None else f"{phone[:3]}******{phone[-4:]}"


def _lead(db: Session, lead_id: str) -> MarketingLead:
    row = db.get(MarketingLead, lead_id)
    if row is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such lead.", "lead_not_found")
    return row


def _assignees(db: Session, ids: list[str]) -> dict[str, str | None]:
    if not ids:
        return {}
    return dict(db.execute(select(WorkItemAssignment.item_ref, WorkItemAssignment.assignee_id).where(
        WorkItemAssignment.item_kind == "lead", WorkItemAssignment.item_ref.in_(ids))).all())


def _assignee(db: Session, row: MarketingLead) -> str | None:
    return _assignees(db, [row.id]).get(row.id)


def _lead_view(row: MarketingLead, assignee: str | None, *, full_phone: bool = False) -> dict[str, Any]:
    return {"id": row.id, "source": row.source, "name": row.name,
            "phone": row.phone_e164 if full_phone else _masked_phone(row.phone_e164),
            "phone_erased": row.phone_erased_at is not None, "pincode": row.pincode,
            "service_interest": row.service_interest, "status": row.status, "assignee_id": assignee,
            "customer_id": row.customer_id, "close_reason": row.close_reason, "note": row.note,
            "version": row.version, "created_by": row.created_by, "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at)}


def _lead_capturer(actor: StaffActor) -> bool:
    return _writer(actor) or R.CS in actor.roles


def _lead_viewer(actor: StaffActor) -> bool:
    return _writer(actor) or bool(actor.roles & {R.SA, R.AU})


def _works_lead(db: Session, actor: StaffActor, row: MarketingLead) -> bool:
    return _assignee(db, row) == actor.subject or heads(actor, DEPARTMENT)


@router.post("/leads", status_code=201)
def capture_lead(raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """A person who asked to be contacted. 422 `consent_required` without their consent (nothing is stored)."""
    _need(_lead_capturer(actor), "Social media (SM), the head of D13 and Support capture leads.")
    body: LeadBody = _body(LeadBody, raw)
    if not body.consent_contact:
        raise _refuse(ErrorCode.VALIDATION, "A lead is stored only when the person asked to be contacted.",
                      "consent_required")
    row = MarketingLead(id=f"ld-{uuid4().hex[:16]}", source=body.source, name=body.name, phone_e164=body.phone,
                        pincode=body.pincode, service_interest=body.service_interest, consent_contact=True,
                        status="new", note=body.note, created_by=actor.subject, version=1, created_at=now,
                        updated_at=now)
    db.add(row)
    db.flush()
    _log(db, "d13.lead_captured", actor, row.id, now, after={"source": row.source})
    return _lead_view(row, None)


@router.get("/leads")
def list_leads(actor: AnyStaff, db: DbSession,
               status: Literal["new", "contacted", "converted", "closed"] | None = None,
               mine: bool = False) -> dict[str, Any]:
    _need(_lead_viewer(actor), "Social media (SM), the head of D13, SA and AU see leads.")
    query = select(MarketingLead)
    if status is not None:
        query = query.where(MarketingLead.status == status)
    if mine:
        query = query.where(MarketingLead.id.in_(select(WorkItemAssignment.item_ref).where(
            WorkItemAssignment.item_kind == "lead", WorkItemAssignment.assignee_id == actor.subject)))
    rows = list(db.scalars(query.order_by(MarketingLead.created_at.desc(), MarketingLead.id).limit(500)))
    assignees = _assignees(db, [r.id for r in rows])
    return {"items": [_lead_view(r, assignees.get(r.id)) for r in rows]}


@router.get("/leads/{lead_id}")
def get_lead(lead_id: str, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """The full phone only for the person working the lead (the workspace assignee), while it is open; each such
    view is audited. Everyone else (the head included) sees it masked: the head assigns the lead to call it."""
    _need(_lead_viewer(actor), "Social media (SM), the head of D13, SA and AU see leads.")
    row = _lead(db, lead_id)
    assignee = _assignee(db, row)
    full = assignee == actor.subject and row.status in ("new", "contacted") and row.phone_e164 is not None
    if full:
        _log(db, "d13.lead_phone_viewed", actor, row.id, now)
    return _lead_view(row, assignee, full_phone=full)


class LeadStatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["contacted", "closed"]
    reason_code: ReasonCode | None = None
    note: Note | None = None


@router.post("/leads/{lead_id}/status")
def lead_status(lead_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
                now: Now) -> dict[str, Any]:
    """contacted, or closed with a reason (422 `reason_required`). Only the assignee or the head of D13."""
    body: LeadStatusBody = _body(LeadStatusBody, raw)
    row = _lead(db, lead_id)
    _need(_works_lead(db, actor, row), "Only the person working the lead or the head of D13 changes it.")
    if row.status not in ("new", "contacted"):
        raise _refuse(ErrorCode.CONFLICT, "This lead is finished.", "state_changed")
    if body.status == "closed" and body.reason_code is None:
        raise _refuse(ErrorCode.VALIDATION, "Closing a lead needs a reason code.", "reason_required")
    values: dict[str, Any] = {"status": body.status}
    if body.status == "closed":
        values["close_reason"] = body.reason_code
    if body.note is not None:
        values["note"] = body.note
    with _refusals_roll_back(db):
        before = row.status
        _cas(db, MarketingLead, row, row.version, now, **values)
        _log(db, f"d13.lead_{body.status}", actor, row.id, now, reason_code=body.reason_code,
             before={"status": before}, after={"status": row.status})
    return _lead_view(row, _assignee(db, row))


class ConvertBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    customer_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]


@router.post("/leads/{lead_id}/convert")
def convert_lead(lead_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
                 now: Now) -> dict[str, Any]:
    """Links the lead to the customer account the person created themselves. 404 `customer_not_found`; 409
    `phone_mismatch` when the account's phone is not the lead's (no lead is linked to someone else's account)."""
    body: ConvertBody = _body(ConvertBody, raw)
    row = _lead(db, lead_id)
    _need(_works_lead(db, actor, row), "Only the person working the lead or the head of D13 converts it.")
    if row.status not in ("new", "contacted"):
        raise _refuse(ErrorCode.CONFLICT, "This lead is finished.", "state_changed")
    customer = db.get(Customer, body.customer_id)
    if customer is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such customer.", "customer_not_found")
    if not customer.phone_e164 or customer.phone_e164 != row.phone_e164:
        raise _refuse(ErrorCode.CONFLICT, "The customer's phone is not the lead's.", "phone_mismatch")
    with _refusals_roll_back(db):
        _cas(db, MarketingLead, row, row.version, now, status="converted", customer_id=customer.id)
        _log(db, "d13.lead_converted", actor, row.id, now, after={"customer_id": customer.id})
    return _lead_view(row, _assignee(db, row))


def run_lead_retention(database: Any, settings: Any, now: datetime) -> dict[str, Any]:
    """Erase the phone of leads closed or converted more than LEAD_RETENTION_DAYS ago (the row stays, without it)."""
    cutoff = now - timedelta(days=settings.lead_retention_days)
    with database.session_factory() as db:
        rows = list(db.scalars(select(MarketingLead).where(
            MarketingLead.status.in_(("closed", "converted")), MarketingLead.phone_e164.is_not(None),
            MarketingLead.updated_at < cutoff)))
        for row in rows:
            row.phone_e164 = None
            row.phone_erased_at = now
            row.version += 1
            _log(db, "d13.lead_phone_erased", "system", row.id, now)
        db.commit()
    return {"erased": len(rows)}


def first_contact_due(row: MarketingLead, settings: Any) -> datetime:
    created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
    return created + timedelta(hours=settings.lead_first_contact_hours)
