"""Agency access register and Social Media tile (contract 17.5 / 17.6, GRW-SOC-001; handover 10N). Staff realm only.

    POST/GET /operations/agencies, GET/PATCH /operations/agencies/{id}            E-390  SM, DH(D13) write; SA, AU view
    POST/GET /operations/agencies/{id}/people                                     E-391  SM, DH(D13) (SA, AU view)
    POST /operations/agency-people/{id}/grant-proposals                           E-392  SM
    GET  /operations/agency-grants?state=                                         queue  SM, DH(D13), SA, AU
    POST /operations/agency-grants/{id}/decision                                  E-393  DH(D13), never the proposer
    POST /operations/agency-people/{id}/applied                                   E-394  SM, DH(D13), SA
    POST /operations/agency-people/{id}/revoke, /operations/agencies/{id}/revoke-all  E-395  SM, DH(D13), SA (one person)
    GET  /operations/agency-access?status=&ends_before=, POST .../reviews        E-396  SM, DH(D13), SA, AU (AU reads)
    task `agency_access_reminders`                                                E-397  (run_reminders)
    GET  /operations/settings/social-media-tile                                   E-398  SM, DH(D13), SA

No secret is ever accepted: a body with a credential-like key or value is 422 `secret_not_allowed` (nothing stored).
Agency people are not staff and get no console access. Every action is audited (department D13)."""

import re
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.marketing.agency_models import (
    CHANNELS, AgencyAccessGrant, AgencyAccessNotice, AgencyAccessReview, AgencyPerson, MarketingAgency,
)
from app.marketing.agency_models import PersonStatus as P
from app.schedule.service import SCHEDULE_TIMEZONE
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession
from app.workspace.router import heads

router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
Text200 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Channel = Literal["facebook", "instagram", "youtube", "linkedin", "x", "google_business"]
Channels = Annotated[list[Channel], Field(min_length=1, max_length=len(CHANNELS))]
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100,
                                            pattern=r"^[A-Za-z0-9._@-]+$")]
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[a-z0-9_]+$")]
DEPARTMENT = "D13"
REMINDER_DAYS = (7, 1)  # contract 17.5 E-397

# --- the no-secret rule (contract 17.5) ---------------------------------------------------------------------------

SECRET_WORDS = ("password", "passwd", "pwd", "secret", "token", "apikey", "api_key", "otp", "pin_code", "credential",
                "cookie", "session", "2fa", "mfa_code", "recovery")
SECRET_VALUE = re.compile(r"(?i)(password|passwd|secret|token|api[_ -]?key|bearer\s)|[A-Za-z0-9_\-+/=]{32,}")


def _walk(value: Any, key: str = "") -> str | None:
    """The first key or value of the body that looks like a credential, or None."""
    if any(w in key.lower() for w in SECRET_WORDS):
        return key
    if isinstance(value, dict):
        return next((hit for k, v in value.items() if (hit := _walk(v, str(k)))), None)
    if isinstance(value, list):
        return next((hit for v in value if (hit := _walk(v, key))), None)
    if isinstance(value, str) and SECRET_VALUE.search(value):
        return key or "value"
    return None


def _body(model: type[BaseModel], raw: Any) -> Any:
    if not isinstance(raw, dict):
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details={"reason": "body_not_object"})
    hit = _walk(raw)
    if hit is not None:
        raise ApiError(ErrorCode.VALIDATION, "Never send passwords, tokens or other secrets to the register.",
                       details={"reason": "secret_not_allowed", "field": hit})
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.",
                       details=[{"loc": ["body", *e["loc"]], "msg": e["msg"], "type": e["type"]}
                                for e in exc.errors()]) from None


# --- helpers -------------------------------------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def today(now: datetime) -> date:
    return now.astimezone(SCHEDULE_TIMEZONE).date()


def _refuse(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _writer(actor: StaffActor) -> bool:
    return R.SM in actor.roles or heads(actor, DEPARTMENT)


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise _refuse(ErrorCode.FORBIDDEN, message, "department_scope", department=DEPARTMENT)


def _may_view(actor: StaffActor) -> bool:
    return _writer(actor) or bool(actor.roles & {R.SA, R.AU})


def _log(db: Session, kind: str, actor: StaffActor | str, subject: str, now: datetime, **extra: Any) -> None:
    who = actor if isinstance(actor, str) else actor.subject
    roles = () if isinstance(actor, str) else tuple(sorted(r.value for r in actor.roles))
    audit(db, kind=kind, actor=who, subject=subject, now=now, roles=roles, department=DEPARTMENT, **extra)


def _masked_name(name: str) -> str:
    parts = name.split()
    return (parts[0] if parts else "Contact") + (f" {parts[-1][0]}." if len(parts) > 1 else "")


def _masked_email(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    local, domain = email.split("@", 1)
    return f"{local[:1]}***@{domain}"


def _agency(db: Session, agency_id: str) -> MarketingAgency:
    row = db.get(MarketingAgency, agency_id)
    if row is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such agency.", "agency_not_found")
    return row


def _person(db: Session, person_id: str) -> AgencyPerson:
    row = db.get(AgencyPerson, person_id)
    if row is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such agency person.", "person_not_found")
    return row


def _set_person(db: Session, person: AgencyPerson, now: datetime, expected: set[str], **values: Any) -> None:
    """Compare-and-set on `version` and the expected statuses (409 `state_changed` otherwise)."""
    done = db.execute(update(AgencyPerson).where(
        AgencyPerson.id == person.id, AgencyPerson.version == person.version, AgencyPerson.status.in_(expected)).values(
        **values, version=person.version + 1, updated_at=now)).rowcount
    if done != 1:
        raise _refuse(ErrorCode.CONFLICT, "This person changed; reload.", "state_changed")
    db.refresh(person)


def agency_status(row: MarketingAgency, now: datetime) -> str:
    return "ended" if row.contract_end < today(now) else "active"


def _agency_view(row: MarketingAgency, now: datetime, *, masked: bool) -> dict[str, Any]:
    return {"id": row.id, "name": row.name, "contract_start": row.contract_start.isoformat(),
            "contract_end": row.contract_end.isoformat(), "status": agency_status(row, now),
            "contact_name": _masked_name(row.contact_name) if masked else row.contact_name,
            "contact_email": _masked_email(row.contact_email) if masked else row.contact_email,
            "revoked_all_at": _iso(row.revoked_all_at), "created_at": _iso(row.created_at)}


def _person_view(row: AgencyPerson) -> dict[str, Any]:
    return {"id": row.id, "agency_id": row.agency_id, "name": row.name, "postiz_username": row.postiz_username,
            "channels": list(row.channels), "from": row.from_date.isoformat(), "to": row.to_date.isoformat(),
            "status": row.status, "revoke_reason": row.revoke_reason, "updated_at": _iso(row.updated_at)}


def _grant_view(row: AgencyAccessGrant) -> dict[str, Any]:
    return {"id": f"ag-grant-{row.id}", "person_id": row.person_id, "channels": list(row.channels),
            "from": row.from_date.isoformat(), "to": row.to_date.isoformat(), "reason_code": row.reason_code,
            "state": row.state, "proposed_by": row.proposed_by, "proposed_at": _iso(row.proposed_at),
            "decided_by": row.decided_by, "decided_at": _iso(row.decided_at), "decision_note": row.decision_note}


def _notice(db: Session, subject: str, kind: str, due_on: date, recipients: str, now: datetime) -> bool:
    """Records one notice (mock notifier) unless already sent for this subject, kind and day. True = new."""
    try:
        with db.begin_nested():
            db.add(AgencyAccessNotice(subject=subject, kind=kind, due_on=due_on, recipients=recipients,
                                      created_at=now))
            db.flush()
    except IntegrityError:
        return False
    return True


# --- E-390 agencies ------------------------------------------------------------------------------------------------


class AgencyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Text200
    contract_start: date
    contract_end: date
    contact_name: Text200
    contact_email: Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=254,
                                                           pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] = None


class AgencyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Text200 | None = None
    contract_end: date | None = None
    contact_name: Text200 | None = None
    contact_email: Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=254,
                                                           pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] = None


@router.post("/agencies", status_code=201)
def create_agency(raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """E-390: 201 the agency (`status` active | ended by `contract_end`); 422 `contract_invalid`, `secret_not_allowed`."""
    _need(_writer(actor), "Social media (SM) and the head of D13 manage agencies.")
    body: AgencyBody = _body(AgencyBody, raw)
    if body.contract_end < body.contract_start:
        raise _refuse(ErrorCode.VALIDATION, "The contract must end on or after its start.", "contract_invalid")
    row = MarketingAgency(id=f"ag-{uuid4().hex[:16]}", name=body.name, contract_start=body.contract_start,
                          contract_end=body.contract_end, contact_name=body.contact_name,
                          contact_email=body.contact_email, created_by=actor.subject, revoked_all_at=None, version=1,
                          created_at=now, updated_at=now)
    db.add(row)
    db.flush()
    _log(db, "agency.created", actor, row.id, now, after={"name": row.name, "contract_end": str(row.contract_end)})
    return _agency_view(row, now, masked=False)


@router.get("/agencies")
def list_agencies(actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """E-390: agencies, newest first; the contact is masked in the list."""
    _need(_may_view(actor), "Social media, the head of D13, SA and AU see agencies.")
    rows = db.scalars(select(MarketingAgency).order_by(MarketingAgency.created_at.desc(), MarketingAgency.id))
    return {"items": [_agency_view(r, now, masked=True) for r in rows]}


@router.get("/agencies/{agency_id}")
def get_agency(agency_id: str, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """E-390: one agency with its people; the contact is shown to SM and DH(D13) only (masked for SA and AU)."""
    _need(_may_view(actor), "Social media, the head of D13, SA and AU see agencies.")
    row = _agency(db, agency_id)
    people = db.scalars(select(AgencyPerson).where(AgencyPerson.agency_id == row.id).order_by(AgencyPerson.created_at))
    return {**_agency_view(row, now, masked=not _writer(actor)), "people": [_person_view(p) for p in people]}


@router.patch("/agencies/{agency_id}")
def patch_agency(agency_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
                 now: Now) -> dict[str, Any]:
    """E-390: name, contract end, contact. A contract end before a person's `to` is 422 `outside_contract` (shorten
    the people first or revoke them)."""
    _need(_writer(actor), "Social media (SM) and the head of D13 manage agencies.")
    body: AgencyPatch = _body(AgencyPatch, raw)
    row = _agency(db, agency_id)
    values = body.model_dump(exclude_unset=True)
    end = values.get("contract_end")
    if end is not None:
        if end < row.contract_start:
            raise _refuse(ErrorCode.VALIDATION, "The contract must end on or after its start.", "contract_invalid")
        later = db.scalar(select(AgencyPerson.id).where(AgencyPerson.agency_id == row.id,
                                                        AgencyPerson.status != P.REVOKED.value,
                                                        AgencyPerson.to_date > end).limit(1))
        if later is not None:
            raise _refuse(ErrorCode.VALIDATION, "A person's access runs past this contract end.", "outside_contract",
                          person_id=later)
    before = {k: str(getattr(row, k)) for k in values}
    done = db.execute(update(MarketingAgency).where(MarketingAgency.id == row.id,
                                                    MarketingAgency.version == row.version).values(
        **values, version=row.version + 1, updated_at=now)).rowcount
    if done != 1:
        raise _refuse(ErrorCode.CONFLICT, "This agency changed; reload.", "state_changed")
    db.refresh(row)
    _log(db, "agency.updated", actor, row.id, now, before=before, after={k: str(v) for k, v in values.items()})
    return _agency_view(row, now, masked=False)


# --- E-391 people --------------------------------------------------------------------------------------------------


class PersonBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    name: Text200
    postiz_username: Username
    channels: Channels
    from_: date = Field(alias="from")
    to: date


@router.post("/agencies/{agency_id}/people", status_code=201)
def add_person(agency_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
               now: Now) -> dict[str, Any]:
    """E-391: 201 `{id: "ap-...", status: "no_access", ...}`; 422 `outside_contract` (`to` after the contract end or
    `from` before its start), `dates_invalid`, `secret_not_allowed`. No access exists until a grant is approved and
    applied."""
    _need(_writer(actor), "Social media (SM) and the head of D13 manage agency people.")
    body: PersonBody = _body(PersonBody, raw)
    agency = _agency(db, agency_id)
    _check_window(agency, body.from_, body.to)
    row = AgencyPerson(id=f"ap-{uuid4().hex[:16]}", agency_id=agency.id, name=body.name,
                       postiz_username=body.postiz_username, channels=sorted(set(body.channels)),
                       from_date=body.from_, to_date=body.to, status=P.NO_ACCESS.value, revoke_reason=None,
                       version=1, created_at=now, updated_at=now)
    db.add(row)
    db.flush()
    _log(db, "agency.person_added", actor, row.id, now, after={"agency_id": agency.id, "channels": row.channels,
                                                              "to": str(row.to_date)})
    return _person_view(row)


def _check_window(agency: MarketingAgency, start: date, end: date) -> None:
    if end < start:
        raise _refuse(ErrorCode.VALIDATION, "`to` must be on or after `from`.", "dates_invalid")
    if start < agency.contract_start or end > agency.contract_end:
        raise _refuse(ErrorCode.VALIDATION, "Access must stay inside the agency contract.", "outside_contract",
                      contract_start=agency.contract_start.isoformat(), contract_end=agency.contract_end.isoformat())


@router.get("/agencies/{agency_id}/people")
def list_people(agency_id: str, actor: AnyStaff, db: DbSession) -> dict[str, Any]:
    _need(_may_view(actor), "Social media, the head of D13, SA and AU see agency people.")
    agency = _agency(db, agency_id)
    rows = db.scalars(select(AgencyPerson).where(AgencyPerson.agency_id == agency.id).order_by(AgencyPerson.created_at))
    return {"items": [_person_view(r) for r in rows]}


# --- E-392 / E-393 grants (two-person) -----------------------------------------------------------------------------


class GrantBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    channels: Channels
    from_: date = Field(alias="from")
    to: date | None = None
    reason_code: ReasonCode


@router.post("/agency-people/{person_id}/grant-proposals", status_code=201)
def propose_grant(person_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
                  now: Now) -> dict[str, Any]:
    """E-392 (SM): 201 `{id: "ag-grant-<n>", state: "pending", ...}`; 422 `end_date_required`, `outside_contract`,
    `dates_invalid`; 409 `already_pending`, `state_changed` (a revoked person needs a new person row)."""
    _need(R.SM in actor.roles, "Only Social media (SM) proposes agency access.")
    body: GrantBody = _body(GrantBody, raw)
    if body.to is None:
        raise _refuse(ErrorCode.VALIDATION, "Every grant needs an end date.", "end_date_required")
    person = _person(db, person_id)
    _check_window(_agency(db, person.agency_id), body.from_, body.to)
    with _refusals_roll_back(db):
        grant = AgencyAccessGrant(person_id=person.id, channels=sorted(set(body.channels)), from_date=body.from_,
                                  to_date=body.to, reason_code=body.reason_code, state="pending",
                                  proposed_by=actor.subject, proposed_at=now)
        try:
            with db.begin_nested():
                db.add(grant)
                db.flush()
        except IntegrityError:
            raise _refuse(ErrorCode.CONFLICT, "This person already has a pending grant.", "already_pending") from None
        _set_person(db, person, now, {P.NO_ACCESS.value, P.ACTIVE.value}, status=P.GRANT_PENDING.value)
        _log(db, "agency.grant_proposed", actor, f"ag-grant-{grant.id}", now,
             reason_code=body.reason_code, after={"person_id": person.id, "channels": grant.channels,
                                                  "to": str(grant.to_date)})
    return _grant_view(grant)


@router.get("/agency-grants")
def list_grants(actor: AnyStaff, db: DbSession,
                state: Literal["pending", "approved", "rejected", "withdrawn"] | None = None) -> dict[str, Any]:
    _need(_may_view(actor), "Social media, the head of D13, SA and AU see agency grants.")
    query = select(AgencyAccessGrant)
    if state is not None:
        query = query.where(AgencyAccessGrant.state == state)
    return {"items": [_grant_view(g) for g in db.scalars(query.order_by(AgencyAccessGrant.id.desc()))]}


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    reason_code: ReasonCode | None = None


def _grant_id(value: str) -> int:
    match = re.fullmatch(r"ag-grant-([0-9]{1,12})", value)
    if match is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such grant.", "grant_not_found")
    return int(match.group(1))


@router.post("/agency-grants/{grant_id}/decision")
def decide_grant(grant_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
                 now: Now) -> dict[str, Any]:
    """E-393 (kind `agency_access_grant`): the head of D13, never the proposer. Approve -> the person is
    `grant_approved` (a task for the Postiz admin, who confirms with E-394); reject -> back to the status before.
    409 `separation_of_duties`, `already_decided`, `state_changed`; 422 `reason_required` for a rejection."""
    _need(heads(actor, DEPARTMENT), "Only the head of D13 decides agency access.")
    body: DecisionBody = _body(DecisionBody, raw)
    grant = db.get(AgencyAccessGrant, _grant_id(grant_id))
    if grant is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such grant.", "grant_not_found")
    if grant.proposed_by == actor.subject:
        raise _refuse(ErrorCode.CONFLICT, "The proposer never decides their own proposal.", "separation_of_duties")
    if grant.state != "pending":
        raise _refuse(ErrorCode.CONFLICT, "This grant was already decided.", "already_decided")
    if body.decision == "reject" and body.reason_code is None:
        raise _refuse(ErrorCode.VALIDATION, "A rejection needs a reason code.", "reason_required")
    person = _person(db, grant.person_id)
    with _refusals_roll_back(db):
        state = "approved" if body.decision == "approve" else "rejected"
        done = db.execute(update(AgencyAccessGrant).where(AgencyAccessGrant.id == grant.id,
                                                          AgencyAccessGrant.state == "pending").values(
            state=state, decided_by=actor.subject, decided_at=now, decision_note=body.reason_code)).rowcount
        if done != 1:
            raise _refuse(ErrorCode.CONFLICT, "This grant was already decided.", "already_decided")
        if state == "approved":
            _set_person(db, person, now, {P.GRANT_PENDING.value}, status=P.GRANT_APPROVED.value,
                        channels=list(grant.channels), from_date=grant.from_date, to_date=grant.to_date)
        else:
            had_access = db.scalar(select(AgencyAccessGrant.id).where(
                AgencyAccessGrant.person_id == person.id, AgencyAccessGrant.state == "approved").limit(1))
            _set_person(db, person, now, {P.GRANT_PENDING.value},
                        status=P.ACTIVE.value if had_access is not None else P.NO_ACCESS.value)
        db.refresh(grant)
        _log(db, f"agency.grant_{state}", actor, grant_id, now, reason_code=body.reason_code,
             after={"person_id": person.id, "person_status": person.status})
    return {**_grant_view(grant), "person_status": person.status}


# --- E-394 applied in Postiz; E-395 revoke ---------------------------------------------------------------------------


class AppliedBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["granted", "revoked"]
    applied_at: datetime
    note: Note | None = None


@router.post("/agency-people/{person_id}/applied")
def applied(person_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
            now: Now) -> dict[str, Any]:
    """E-394 (SM, DH(D13), SA as Postiz admin): records that the change was made in Postiz. `granted` needs
    `grant_approved` -> `active`; `revoked` needs `revoke_pending` / `expired_revoke_pending` -> `revoked`.
    409 `state_changed` otherwise; 422 `applied_in_future`."""
    _need(_writer(actor) or R.SA in actor.roles, "Social media, the head of D13 or SA records Postiz changes.")
    body: AppliedBody = _body(AppliedBody, raw)
    applied_at = body.applied_at if body.applied_at.tzinfo else body.applied_at.replace(tzinfo=UTC)
    if applied_at > now + timedelta(minutes=5):
        raise _refuse(ErrorCode.VALIDATION, "`applied_at` cannot be in the future.", "applied_in_future")
    person = _person(db, person_id)
    if body.action == "granted":
        _set_person(db, person, now, {P.GRANT_APPROVED.value}, status=P.ACTIVE.value)
    else:
        _set_person(db, person, now, {P.REVOKE_PENDING.value, P.EXPIRED_REVOKE_PENDING.value},
                    status=P.REVOKED.value)
    _log(db, f"agency.applied_{body.action}", actor, person.id, now,
         after={"applied_at": _iso(applied_at), "note": body.note})
    return _person_view(person)


class RevokeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: Literal["offboarded", "contract_ended", "security", "other"]
    note: Note | None = None


LIVE = {P.NO_ACCESS.value, P.GRANT_PENDING.value, P.GRANT_APPROVED.value, P.ACTIVE.value,
        P.EXPIRED_REVOKE_PENDING.value}


def _revoke_one(db: Session, person: AgencyPerson, actor: StaffActor, reason: str, now: datetime) -> None:
    """One person, immediately. A pending grant is withdrawn. Never had access (no_access, or a grant still only
    pending) -> `revoked` at once; otherwise `revoke_pending` until the Postiz admin confirms (E-394)."""
    pending = db.scalar(select(AgencyAccessGrant).where(AgencyAccessGrant.person_id == person.id,
                                                        AgencyAccessGrant.state == "pending"))
    if pending is not None:
        pending.state, pending.decided_at, pending.decision_note = "withdrawn", now, "revoked"
        db.flush()
    ever = db.scalar(select(AgencyAccessGrant.id).where(AgencyAccessGrant.person_id == person.id,
                                                        AgencyAccessGrant.state == "approved").limit(1))
    target = P.REVOKE_PENDING.value if ever is not None and person.status != P.NO_ACCESS.value else P.REVOKED.value
    if person.status == P.EXPIRED_REVOKE_PENDING.value:
        target = P.REVOKE_PENDING.value
    _set_person(db, person, now, LIVE, status=target, revoke_reason=reason)
    _notice(db, person.id, "revoke_alert", today(now), "DH(D13),SA", now)
    _log(db, "agency.emergency_revoke" if reason == "security" else "agency.revoked", actor, person.id, now,
         reason_code=reason, after={"status": target})


@router.post("/agency-people/{person_id}/revoke")
def revoke(person_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
           now: Now) -> dict[str, Any]:
    """E-395 (SM, DH(D13), SA; one person, immediate): `revoke_pending` until E-394 confirms (or `revoked` at once when
    no access was ever applied); alert to DH(D13) and SA; `security` = emergency (runbook section 5). 409
    `state_changed` for an already revoked person."""
    _need(_writer(actor) or R.SA in actor.roles, "Social media, the head of D13 or SA revokes agency access.")
    body: RevokeBody = _body(RevokeBody, raw)
    person = _person(db, person_id)
    with _refusals_roll_back(db):
        _revoke_one(db, person, actor, body.reason_code, now)
    return {**_person_view(person), "emergency": body.reason_code == "security"}


@router.post("/agencies/{agency_id}/revoke-all")
def revoke_all(agency_id: str, raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession,
               now: Now) -> dict[str, Any]:
    """E-395: every not-yet-revoked person of the agency, in one transaction (agency change or emergency)."""
    _need(_writer(actor) or R.SA in actor.roles, "Social media, the head of D13 or SA revokes agency access.")
    body: RevokeBody = _body(RevokeBody, raw)
    agency = _agency(db, agency_id)
    with _refusals_roll_back(db):
        people = list(db.scalars(select(AgencyPerson).where(AgencyPerson.agency_id == agency.id,
                                                            AgencyPerson.status.in_(LIVE))))
        for person in people:
            _revoke_one(db, person, actor, body.reason_code, now)
        agency.revoked_all_at, agency.updated_at = now, now
        db.flush()
        _log(db, "agency.revoked_all", actor, agency.id, now, reason_code=body.reason_code,
             after={"people": [p.id for p in people]})
    return {"agency_id": agency.id, "revoked": [_person_view(p) for p in people],
            "emergency": body.reason_code == "security"}


# --- E-396 access list and monthly reviews -----------------------------------------------------------------------


@router.get("/agency-access")
def access_list(actor: AnyStaff, db: DbSession, now: Now,
                status: Annotated[str | None, Query(max_length=24)] = None,
                ends_before: date | None = None) -> dict[str, Any]:
    """E-396: every agency person with their agency, end dates and the last monthly review."""
    _need(_may_view(actor), "Social media, the head of D13, SA and AU see agency access.")
    query = select(AgencyPerson, MarketingAgency).join(MarketingAgency, MarketingAgency.id == AgencyPerson.agency_id)
    if status is not None:
        query = query.where(AgencyPerson.status == status)
    if ends_before is not None:
        query = query.where(AgencyPerson.to_date < ends_before)
    rows = db.execute(query.order_by(AgencyPerson.to_date, AgencyPerson.id))
    last = db.scalar(select(AgencyAccessReview).order_by(AgencyAccessReview.created_at.desc(),
                                                         AgencyAccessReview.id.desc()).limit(1))
    return {"items": [{**_person_view(p), "agency_name": a.name, "contract_end": a.contract_end.isoformat()}
                      for p, a in rows],
            "last_review": None if last is None else {"period": last.period, "reviewed_by": last.reviewed_by,
                                                      "created_at": _iso(last.created_at),
                                                      "checked": len(last.checked_people)}}


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    period: Annotated[str, StringConstraints(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")]
    checked_people: Annotated[list[Annotated[str, StringConstraints(max_length=40)]], Field(max_length=500)]
    note: Note = ""


@router.post("/agency-access/reviews", status_code=201)
def record_review(raw: Annotated[Any, Body()], actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """E-396: the monthly offboarding checklist. 422 `unknown_people` when a listed id is not an agency person."""
    _need(_writer(actor) or R.SA in actor.roles, "Social media, the head of D13 or SA records access reviews.")
    body: ReviewBody = _body(ReviewBody, raw)
    checked = sorted(set(body.checked_people))
    known = set(db.scalars(select(AgencyPerson.id).where(AgencyPerson.id.in_(checked)))) if checked else set()
    if known != set(checked):
        raise _refuse(ErrorCode.VALIDATION, "Some listed people are not in the register.", "unknown_people",
                      unknown=sorted(set(checked) - known))
    row = AgencyAccessReview(period=body.period, checked_people=checked, note=body.note, reviewed_by=actor.subject,
                             created_at=now)
    db.add(row)
    db.flush()
    _log(db, "agency.review_recorded", actor, f"review-{body.period}", now, after={"checked": len(checked)})
    return {"id": row.id, "period": row.period, "checked": len(checked), "created_at": _iso(row.created_at)}


# --- E-397 the reminder task -------------------------------------------------------------------------------------


def run_reminders(database: Any, now: datetime) -> dict[str, Any]:
    """Daily (idempotent per subject, kind and day): reminders to DH(D13) 7 and 1 days before a person's `to` or an
    agency's `contract_end`; a person whose `to` has passed (active / approved) becomes `expired_revoke_pending`
    (revoke task); a pending grant past its end is withdrawn; a missing review for last month raises an alert."""
    day = today(now)
    sent: list[dict[str, str]] = []
    expired: list[str] = []
    with database.session_factory() as db:
        for days in REMINDER_DAYS:
            target = day + timedelta(days=days)
            for person in db.scalars(select(AgencyPerson).where(AgencyPerson.to_date == target,
                                                                AgencyPerson.status.in_(LIVE - {P.NO_ACCESS.value}))):
                if _notice(db, person.id, f"end_{days}d", target, "DH(D13)", now):
                    sent.append({"subject": person.id, "kind": f"end_{days}d"})
            for agency in db.scalars(select(MarketingAgency).where(MarketingAgency.contract_end == target)):
                if _notice(db, agency.id, f"end_{days}d", target, "DH(D13)", now):
                    sent.append({"subject": agency.id, "kind": f"end_{days}d"})
        for person in list(db.scalars(select(AgencyPerson).where(
                AgencyPerson.to_date < day, AgencyPerson.status.in_([P.ACTIVE.value, P.GRANT_APPROVED.value,
                                                                     P.GRANT_PENDING.value])))):
            pending = db.scalar(select(AgencyAccessGrant).where(AgencyAccessGrant.person_id == person.id,
                                                                AgencyAccessGrant.state == "pending"))
            if pending is not None:
                pending.state, pending.decided_at, pending.decision_note = "withdrawn", now, "expired"
            target = (P.REVOKED.value if person.status == P.GRANT_PENDING.value and db.scalar(
                select(AgencyAccessGrant.id).where(AgencyAccessGrant.person_id == person.id,
                                                   AgencyAccessGrant.state == "approved").limit(1)) is None
                      else P.EXPIRED_REVOKE_PENDING.value)
            _set_person(db, person, now, {person.status}, status=target,
                        revoke_reason="contract_ended" if target == P.REVOKED.value else None)
            _notice(db, person.id, "expired", person.to_date, "DH(D13),SA", now)
            _log(db, "agency.access_expired", "system", person.id, now, after={"status": target})
            expired.append(person.id)
        last_month = (day.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        month_start = datetime.combine(day.replace(day=1), datetime.min.time(), tzinfo=SCHEDULE_TIMEZONE)
        # A review is due for last month only if someone was on the register during it.
        people_exist = db.scalar(select(AgencyPerson.id).where(AgencyPerson.created_at < month_start)
                                 .limit(1)) is not None
        reviewed = db.scalar(select(AgencyAccessReview.id).where(AgencyAccessReview.period == last_month).limit(1))
        if people_exist and reviewed is None and day.day >= 7 and _notice(
                db, f"review-{last_month}", "review_missing", day.replace(day=1), "DH(D13)", now):
            sent.append({"subject": f"review-{last_month}", "kind": "review_missing"})
        db.commit()
    return {"notices": sent, "expired": expired, "notifier": "mock"}


# --- E-398 Social Media tile -------------------------------------------------------------------------------------


@router.get("/settings/social-media-tile")
def social_media_tile(request: Request, actor: AnyStaff) -> dict[str, Any]:
    """E-398 (SM, DH(D13), SA): `{enabled, postiz_url}` from SOCIAL_MEDIA_TOOL_URL (empty = tile hidden). The URL was
    checked at start-up (https, no credentials, no query string)."""
    _need(_writer(actor) or R.SA in actor.roles, "Social media, the head of D13 and SA see the Social Media tile.")
    url = (request.app.state.settings.social_media_tool_url or "").strip()
    return {"enabled": bool(url), "postiz_url": url or None}
