"""C1 section 3 T item 3, parity batch B (OLD_ADMIN_PARITY PM-01, PM-14, PM-20, PM-25). Staff realm unless noted.

PM-01 notification bell (derived per person, never stored; only read marks are stored):
    GET  /operations/notifications?unread=&category=&limit=&offset=      any staff
    GET  /operations/notifications/count                                 any staff
    POST /operations/notifications/read {ids: [...]} | {all: true}       any staff (own marks only)
PM-14 partner re-review cases (queue kind `re_review`, D11):
    POST /operations/partners/{worker_id}/re-reviews {trigger, note?}    PM, VO, DH(D2), DH(D11)
    GET  /operations/re-reviews?state=                                   PM, VO, DH(D2), DH(D11), SA, AU
    POST /operations/re-reviews/{rr-id}/decide {decision, reason_code, note?}   VO or DH(D11); never the opener
PM-25 minimum app versions (approval kind `app_min_version`, queue kind `app_version_approval`, D12):
    GET  /operations/app-versions                                        PA, SA, AU, DH(D12)
    POST /operations/app-versions {app, platform, min_version, latest_version?, reason_code}     PA
    POST /operations/app-versions/{av-id}/decide {decision, note?}       SA; never the proposer
PM-20 announcements (queue kind `announcement_approval`, D9), text only:
    GET  /operations/announcements?state=                                CS, DH(D9), SA, AU
    POST /operations/announcements {audience, language, title, body, starts_at, ends_at?}    CS, DH(D9)
    POST /operations/announcements/{an-id}/decide {decision, note?}      DH(D9) or SA; never the proposer
    POST /operations/announcements/{an-id}/unpublish {reason_code, note?}    DH(D9) or SA (one person: safety)
Public app reads (no sign-in; same per-client limit as the E-30 pincode check):
    GET  /app-config/versions/{app}                                      approved policy per platform
    GET  /app-config/announcements?audience=customers|partners&language= published and inside their window

A decision is a compare-and-set on the pending/open state (409 when someone decided first). Every write is audited.
No text field may hold a phone number or e-mail address (422 `contact_in_text`)."""

import re
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi import Path as PathParam
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.core.rate_limit import FixedWindowLimiter, client_key
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession
from app.workers.models import Worker
from app.workspace.catalog import DEPARTMENTS, KINDS, aware, sla_state
from app.workspace.models import DepartmentHandoff
from app.workspace.parity_models import Announcement, AppVersionProposal, PartnerReReview, StaffNotificationRead
from app.workspace.router import _all_items, _assignments, _no_contact, heads, may_claim, member_departments

router = APIRouter(prefix="/operations", tags=["operations"])
public_router = APIRouter(prefix="/app-config", tags=["app config"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Version = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\d{1,4}(\.\d{1,4}){1,2}$")]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
RE_REVIEW_DUE = timedelta(hours=48)  # same target as a first KYC decision (T-156; a setting later if D11 asks)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else aware(value).isoformat()


def _fail(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _roles(actor: StaffActor) -> tuple[str, ...]:
    return tuple(sorted(r.value for r in actor.roles))


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise _fail(ErrorCode.FORBIDDEN, message, "department_scope")


def _id(raw: str, prefix: str, reason: str) -> int:
    body = raw[len(prefix):] if raw.startswith(prefix) else ""
    if not body.isdigit():
        raise _fail(ErrorCode.NOT_FOUND, "Not found.", reason)
    return int(body)


class DecideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    reason_code: Code | None = None
    note: Note | None = None

    @model_validator(mode="after")
    def _reject_needs_reason(self) -> "DecideBody":
        if self.decision == "reject" and not (self.reason_code or self.note):
            raise ValueError("a rejection needs reason_code or note")
        if self.reason_code == "other" and not self.note:
            raise ValueError("note is required when reason_code is other")
        return self


# --- PM-01 notification bell -------------------------------------------------------------------------------------------

SEVERITY = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def _notification(nid: str, category: str, severity: str, item_kind: str, case_id: str, department: str,
                  created_at: datetime) -> dict[str, Any]:
    label = KINDS[item_kind].label if item_kind in KINDS else "Handoff"
    return {"id": nid, "category": category, "severity": severity, "title": f"{label} {case_id}",
            "case_kind": item_kind, "case_id": case_id, "department": department, "created_at": _iso(created_at)}


def derive(db: Session, actor: StaffActor, now: datetime, settings: Any) -> list[dict[str, Any]]:
    """The live notifications of one person: work assigned to them, approvals they may decide, SLA breaches and SOS
    in their departments, handoffs waiting for their departments. Titles carry the case id only (no names, no
    contact data). An auditor-only account gets none (AU never acts)."""
    if actor.roles <= {R.AU}:
        return []
    mine = member_departments(actor) | (set(DEPARTMENTS) if R.SA in actor.roles else set())
    if R.OC in actor.roles:
        mine.add("D4")
    items = _all_items(db, now, settings)
    assigned = _assignments(db, items)
    out: dict[str, dict[str, Any]] = {}

    def add(n: dict[str, Any]) -> None:
        if n["id"] not in out:
            out[n["id"]] = n

    for i in items:
        holder = (assigned.get((i.kind, i.ref)) or {}).get("assignee_id")
        state = sla_state(i.since, i.due, now)
        if i.kind == "sos" and i.department in mine and actor.roles & {R.IO, R.OC, R.DH, R.SA}:
            add(_notification(f"sos:{i.ref}", "sos", "critical", i.kind, i.ref, i.department, i.since))
        if holder == actor.subject:
            add(_notification(f"assigned:{i.kind}:{i.ref}", "assigned", "high" if state == "breached" else "medium",
                              i.kind, i.ref, i.department, i.since))
        elif KINDS[i.kind].two_person and holder is None and i.proposer != actor.subject and may_claim(actor, i):
            add(_notification(f"approval:{i.kind}:{i.ref}", "approval", "medium", i.kind, i.ref, i.department,
                              i.since))
        if state == "breached" and i.department in mine and (holder == actor.subject or heads(actor, i.department)
                                                              or (holder is None and may_claim(actor, i))):
            add(_notification(f"sla:{i.kind}:{i.ref}", "sla_breach", "high", i.kind, i.ref, i.department,
                              i.due or i.since))
    if mine:
        for h in db.scalars(select(DepartmentHandoff).where(DepartmentHandoff.state == "sent",
                                                            DepartmentHandoff.to_department.in_(mine),
                                                            DepartmentHandoff.created_by != actor.subject)):
            add(_notification(f"handoff:ho-{h.id}", "handoff", "low", "handoff", f"ho-{h.id}", h.to_department,
                              h.created_at))
    return sorted(out.values(), key=lambda n: (SEVERITY[n["severity"]], n["created_at"] or "", n["id"]))


def _read_ids(db: Session, staff_id: str, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    return set(db.scalars(select(StaffNotificationRead.notification_id).where(
        StaffNotificationRead.staff_id == staff_id, StaffNotificationRead.notification_id.in_(ids))))


@router.get("/notifications")
def notifications(request: Request, actor: AnyStaff, db: DbSession, now: Now, unread: bool = False,
                  category: Literal["assigned", "approval", "sla_breach", "sos", "handoff"] | None = None,
                  limit: Limit = 50, offset: Offset = 0) -> dict[str, Any]:
    rows = derive(db, actor, now, request.app.state.settings)
    read = _read_ids(db, actor.subject, [n["id"] for n in rows])
    for n in rows:
        n["read"] = n["id"] in read
    unread_count = sum(1 for n in rows if not n["read"])
    if category is not None:
        rows = [n for n in rows if n["category"] == category]
    if unread:
        rows = [n for n in rows if not n["read"]]
    return {"generated_at": _iso(now), "unread_count": unread_count, "items": rows[offset:offset + limit],
            "limit": limit, "offset": offset, "total": len(rows), "has_more": offset + limit < len(rows)}


@router.get("/notifications/count")
def notification_count(request: Request, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    rows = derive(db, actor, now, request.app.state.settings)
    read = _read_ids(db, actor.subject, [n["id"] for n in rows])
    return {"unread_count": sum(1 for n in rows if n["id"] not in read), "total": len(rows)}


class ReadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[Annotated[str, StringConstraints(min_length=1, max_length=200)]] | None = None
    all: bool = False

    @model_validator(mode="after")
    def _one_of(self) -> "ReadBody":
        if bool(self.ids) == self.all:
            raise ValueError("give ids or all=true")
        if self.ids is not None and len(self.ids) > 200:
            raise ValueError("at most 200 ids")
        return self


@router.post("/notifications/read")
def mark_read(body: ReadBody, request: Request, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        live = {n["id"] for n in derive(db, actor, now, request.app.state.settings)}
        wanted = live if body.all else {i for i in (body.ids or []) if i in live}
        fresh = wanted - _read_ids(db, actor.subject, sorted(wanted))
        for nid in sorted(fresh):
            try:
                with db.begin_nested():
                    db.add(StaffNotificationRead(staff_id=actor.subject, notification_id=nid, read_at=now))
                    db.flush()
            except IntegrityError:  # marked by a parallel request of the same person
                pass
        # Marks of notifications that are no longer live are dropped (the table only holds what the bell shows).
        stale = select(StaffNotificationRead.notification_id).where(StaffNotificationRead.staff_id == actor.subject)
        gone = [nid for nid in db.scalars(stale) if nid not in live]
        if gone:
            db.execute(delete(StaffNotificationRead).where(StaffNotificationRead.staff_id == actor.subject,
                                                           StaffNotificationRead.notification_id.in_(gone)))
        db.flush()
        return {"marked": len(fresh), "ignored": len(body.ids or []) - len(wanted) if not body.all else 0,
                "unread_count": len(live) - len(_read_ids(db, actor.subject, sorted(live)))}


# --- PM-14 partner re-review cases ---------------------------------------------------------------------------------------


def _re_review(r: PartnerReReview, now: datetime) -> dict[str, Any]:
    return {"id": f"rr-{r.id}", "worker_id": r.worker_id, "trigger": r.trigger, "note": r.note, "state": r.state,
            "due_at": _iso(r.due_at), "sla_state": sla_state(r.created_at, r.due_at, now) if r.state == "open" else
            "none", "created_by": r.created_by, "created_at": _iso(r.created_at), "decided_by": r.decided_by,
            "decided_at": _iso(r.decided_at), "decision_reason_code": r.decision_reason_code,
            "decision_note": r.decision_note}


class ReReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trigger: Code
    note: Note | None = None


@router.post("/partners/{worker_id}/re-reviews", status_code=201)
def open_re_review(worker_id: Annotated[str, PathParam(max_length=64)], body: ReReviewBody, actor: AnyStaff,
                   db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(bool(actor.roles & {R.PM, R.VO}) or heads(actor, "D2") or heads(actor, "D11"),
              "Partner Management or Verification opens a re-review.")
        _no_contact(body.note, "note")
        if db.get(Worker, worker_id) is None:
            raise _fail(ErrorCode.NOT_FOUND, "Partner not found.", "partner_not_found")
        row = PartnerReReview(worker_id=worker_id, trigger=body.trigger, note=body.note, state="open",
                              due_at=now + RE_REVIEW_DUE, created_by=actor.subject, created_at=now)
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            raise _fail(ErrorCode.CONFLICT, "This partner already has an open re-review for this trigger.",
                        "re_review_open") from None
        audit(db, kind="partner.re_review_opened", actor=actor.subject, subject=worker_id, now=now,
              roles=_roles(actor), department="D11", reason_code=body.trigger,
              after={"case": f"rr-{row.id}", "note": body.note})
        return _re_review(row, now)


@router.get("/re-reviews")
def re_reviews(actor: AnyStaff, db: DbSession, now: Now, state: Literal["open", "approved", "rejected"] | None = "open",
               worker_id: Annotated[str | None, Query(max_length=64)] = None, limit: Limit = 50,
               offset: Offset = 0) -> dict[str, Any]:
    _need(bool(actor.roles & {R.PM, R.VO, R.SA, R.AU}) or heads(actor, "D2") or heads(actor, "D11"),
          "Partner Management and Verification see re-reviews.")
    query = select(PartnerReReview)
    if state is not None:
        query = query.where(PartnerReReview.state == state)
    if worker_id is not None:
        query = query.where(PartnerReReview.worker_id == worker_id)
    rows = list(db.scalars(query.order_by(PartnerReReview.due_at, PartnerReReview.id)))
    return {"items": [_re_review(r, now) for r in rows[offset:offset + limit]], "limit": limit, "offset": offset,
            "total": len(rows), "has_more": offset + limit < len(rows)}


@router.post("/re-reviews/{case_id}/decide")
def decide_re_review(case_id: Annotated[str, PathParam(pattern=r"^rr-\d{1,12}$")], body: DecideBody,
                     actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(R.VO in actor.roles or heads(actor, "D11"), "Verification decides re-reviews.")
        _no_contact(body.note, "note")
        row = db.get(PartnerReReview, _id(case_id, "rr-", "re_review_unknown"))
        if row is None:
            raise _fail(ErrorCode.NOT_FOUND, "No such re-review.", "re_review_unknown")
        if row.created_by == actor.subject:
            raise _fail(ErrorCode.FORBIDDEN, "The person who opened a re-review does not decide it.",
                        "two_person_rule")
        to = "approved" if body.decision == "approve" else "rejected"
        done = db.execute(update(PartnerReReview).where(PartnerReReview.id == row.id,
                                                        PartnerReReview.state == "open").values(
            state=to, decided_by=actor.subject, decided_at=now, decision_reason_code=body.reason_code,
            decision_note=body.note).execution_options(synchronize_session=False)).rowcount
        if not done:
            raise _fail(ErrorCode.CONFLICT, "This re-review is already decided.", "already_decided")
        db.refresh(row)
        audit(db, kind=f"partner.re_review_{to}", actor=actor.subject, subject=row.worker_id, now=now,
              roles=_roles(actor), department="D11", reason_code=body.reason_code, before={"state": "open"},
              after={"case": case_id, "state": to, "note": body.note})
        db.flush()
        return _re_review(row, now)


# --- PM-25 minimum app versions ----------------------------------------------------------------------------------------


def _vtuple(v: str) -> tuple[int, ...]:
    parts = [int(p) for p in v.split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def _proposal(p: AppVersionProposal) -> dict[str, Any]:
    return {"id": f"av-{p.id}", "app": p.app, "platform": p.platform, "min_version": p.min_version,
            "latest_version": p.latest_version, "reason_code": p.reason_code, "state": p.state,
            "proposed_by": p.proposed_by, "proposed_at": _iso(p.proposed_at), "decided_by": p.decided_by,
            "decided_at": _iso(p.decided_at), "decision_note": p.decision_note}


def version_policy(db: Session, app: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for platform in ("android", "ios"):
        p = db.scalar(select(AppVersionProposal).where(
            AppVersionProposal.app == app, AppVersionProposal.platform == platform,
            AppVersionProposal.state == "approved").order_by(AppVersionProposal.decided_at.desc(),
                                                             AppVersionProposal.id.desc()).limit(1))
        out[platform] = None if p is None else {"min_version": p.min_version, "latest_version": p.latest_version,
                                                "since": _iso(p.decided_at)}
    return out


@router.get("/app-versions")
def app_versions(actor: AnyStaff, db: DbSession, limit: Limit = 50) -> dict[str, Any]:
    _need(bool(actor.roles & {R.PA, R.SA, R.AU}) or heads(actor, "D12"), "Platform administration sees app versions.")
    history = list(db.scalars(select(AppVersionProposal).order_by(AppVersionProposal.proposed_at.desc(),
                                                                  AppVersionProposal.id.desc()).limit(limit)))
    return {"policy": {app: version_policy(db, app) for app in ("customer", "partner")},
            "pending": [_proposal(p) for p in history if p.state == "pending"],
            "history": [_proposal(p) for p in history]}


class VersionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app: Literal["customer", "partner"]
    platform: Literal["android", "ios"]
    min_version: Version
    latest_version: Version | None = None
    reason_code: Code

    @model_validator(mode="after")
    def _order(self) -> "VersionBody":
        if self.latest_version is not None and _vtuple(self.latest_version) < _vtuple(self.min_version):
            raise ValueError("latest_version may not be lower than min_version")
        return self


@router.post("/app-versions", status_code=201)
def propose_version(body: VersionBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(R.PA in actor.roles, "Platform administration proposes a minimum app version.")
        row = AppVersionProposal(app=body.app, platform=body.platform, min_version=body.min_version,
                                 latest_version=body.latest_version, reason_code=body.reason_code, state="pending",
                                 proposed_by=actor.subject, proposed_at=now)
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            raise _fail(ErrorCode.CONFLICT, "A proposal for this app and platform is already pending.",
                        "proposal_pending") from None
        audit(db, kind="app_version.proposed", actor=actor.subject, subject=f"app_version:av-{row.id}", now=now,
              roles=_roles(actor), department="D12", reason_code=body.reason_code,
              after={"app": body.app, "platform": body.platform, "min_version": body.min_version,
                     "latest_version": body.latest_version})
        return _proposal(row)


@router.post("/app-versions/{proposal_id}/decide")
def decide_version(proposal_id: Annotated[str, PathParam(pattern=r"^av-\d{1,12}$")], body: DecideBody,
                   actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(R.SA in actor.roles, "A super admin approves a minimum app version.")
        _no_contact(body.note, "note")
        row = db.get(AppVersionProposal, _id(proposal_id, "av-", "proposal_unknown"))
        if row is None:
            raise _fail(ErrorCode.NOT_FOUND, "No such proposal.", "proposal_unknown")
        if row.proposed_by == actor.subject:
            raise _fail(ErrorCode.FORBIDDEN, "The proposer does not approve their own proposal.", "two_person_rule")
        to = "approved" if body.decision == "approve" else "rejected"
        before = version_policy(db, row.app)[row.platform]
        done = db.execute(update(AppVersionProposal).where(AppVersionProposal.id == row.id,
                                                           AppVersionProposal.state == "pending").values(
            state=to, decided_by=actor.subject, decided_at=now,
            decision_note=body.note or body.reason_code).execution_options(synchronize_session=False)).rowcount
        if not done:
            raise _fail(ErrorCode.CONFLICT, "This proposal is already decided.", "already_decided")
        db.refresh(row)
        audit(db, kind=f"app_version.{to}", actor=actor.subject, subject=f"app_version:{proposal_id}", now=now,
              roles=_roles(actor), department="D12", reason_code=body.reason_code, before={"policy": before},
              after={"state": to, "app": row.app, "platform": row.platform, "min_version": row.min_version})
        db.flush()
        return _proposal(row)


# --- PM-20 announcements -------------------------------------------------------------------------------------------------


def _announcement(a: Announcement, now: datetime) -> dict[str, Any]:
    live = (a.state == "published" and aware(a.starts_at) <= now and (a.ends_at is None or aware(a.ends_at) > now))
    return {"id": f"an-{a.id}", "audience": a.audience, "language": a.language, "title": a.title, "body": a.body,
            "starts_at": _iso(a.starts_at), "ends_at": _iso(a.ends_at), "state": a.state, "live": live,
            "proposed_by": a.proposed_by, "proposed_at": _iso(a.proposed_at), "decided_by": a.decided_by,
            "decided_at": _iso(a.decided_at), "decision_note": a.decision_note, "unpublished_by": a.unpublished_by,
            "unpublished_at": _iso(a.unpublished_at), "unpublish_reason_code": a.unpublish_reason_code}


def _announcement_proposer(actor: StaffActor) -> bool:
    return R.CS in actor.roles or heads(actor, "D9")  # MK proposes once a marketing role exists (T-158)


def _announcement_decider(actor: StaffActor) -> bool:
    return heads(actor, "D9") or R.SA in actor.roles


@router.get("/announcements")
def announcements(actor: AnyStaff, db: DbSession, now: Now,
                  state: Literal["pending", "published", "rejected", "unpublished"] | None = None,
                  limit: Limit = 50, offset: Offset = 0) -> dict[str, Any]:
    _need(_announcement_proposer(actor) or bool(actor.roles & {R.SA, R.AU}), "Support sees announcements.")
    query = select(Announcement)
    if state is not None:
        query = query.where(Announcement.state == state)
    rows = list(db.scalars(query.order_by(Announcement.proposed_at.desc(), Announcement.id.desc())))
    return {"items": [_announcement(a, now) for a in rows[offset:offset + limit]], "limit": limit, "offset": offset,
            "total": len(rows), "has_more": offset + limit < len(rows)}


class AnnouncementBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    audience: Literal["customers", "partners", "both"]
    language: Literal["en", "te", "hi"] = "en"
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    starts_at: datetime
    ends_at: datetime | None = None

    @model_validator(mode="after")
    def _window(self) -> "AnnouncementBody":
        if self.starts_at.tzinfo is None or (self.ends_at is not None and self.ends_at.tzinfo is None):
            raise ValueError("times need a time zone")
        if self.ends_at is not None and self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        return self


URL_LIKE = re.compile(r"https?://|www\.", re.IGNORECASE)


@router.post("/announcements", status_code=201)
def propose_announcement(body: AnnouncementBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(_announcement_proposer(actor), "Support or the head of Support proposes announcements.")
        _no_contact(body.title, "title")
        _no_contact(body.body, "body")
        if URL_LIKE.search(body.title) or URL_LIKE.search(body.body):
            raise _fail(ErrorCode.VALIDATION, "Announcements may not hold links.", "link_in_text")
        if body.ends_at is not None and body.ends_at <= now:
            raise _fail(ErrorCode.VALIDATION, "The window has already ended.", "window_past")
        row = Announcement(audience=body.audience, language=body.language, title=body.title, body=body.body,
                           starts_at=body.starts_at, ends_at=body.ends_at, state="pending", proposed_by=actor.subject,
                           proposed_at=now)
        db.add(row)
        db.flush()
        audit(db, kind="announcement.proposed", actor=actor.subject, subject=f"announcement:an-{row.id}", now=now,
              roles=_roles(actor), department="D9",
              after={"audience": body.audience, "language": body.language, "starts_at": _iso(body.starts_at),
                     "ends_at": _iso(body.ends_at)})
        return _announcement(row, now)


def _load_announcement(db: Session, raw: str) -> Announcement:
    row = db.get(Announcement, _id(raw, "an-", "announcement_unknown"))
    if row is None:
        raise _fail(ErrorCode.NOT_FOUND, "No such announcement.", "announcement_unknown")
    return row


AnnouncementId = Annotated[str, PathParam(pattern=r"^an-\d{1,12}$")]


@router.post("/announcements/{announcement_id}/decide")
def decide_announcement(announcement_id: AnnouncementId, body: DecideBody, actor: AnyStaff, db: DbSession,
                        now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(_announcement_decider(actor), "The head of Support or SA approves announcements.")
        _no_contact(body.note, "note")
        row = _load_announcement(db, announcement_id)
        if row.proposed_by == actor.subject:
            raise _fail(ErrorCode.FORBIDDEN, "The proposer does not approve their own announcement.",
                        "two_person_rule")
        to = "published" if body.decision == "approve" else "rejected"
        done = db.execute(update(Announcement).where(Announcement.id == row.id, Announcement.state == "pending").values(
            state=to, decided_by=actor.subject, decided_at=now,
            decision_note=body.note or body.reason_code).execution_options(synchronize_session=False)).rowcount
        if not done:
            raise _fail(ErrorCode.CONFLICT, "This announcement is already decided.", "already_decided")
        db.refresh(row)
        audit(db, kind=f"announcement.{to}", actor=actor.subject, subject=f"announcement:{announcement_id}", now=now,
              roles=_roles(actor), department="D9", reason_code=body.reason_code, before={"state": "pending"},
              after={"state": to})
        db.flush()
        return _announcement(row, now)


class UnpublishBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: Code
    note: Note | None = None


@router.post("/announcements/{announcement_id}/unpublish")
def unpublish(announcement_id: AnnouncementId, body: UnpublishBody, actor: AnyStaff, db: DbSession,
              now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(_announcement_decider(actor), "The head of Support or SA unpublishes announcements.")
        _no_contact(body.note, "note")
        row = _load_announcement(db, announcement_id)
        done = db.execute(update(Announcement).where(Announcement.id == row.id,
                                                     Announcement.state == "published").values(
            state="unpublished", unpublished_by=actor.subject, unpublished_at=now,
            unpublish_reason_code=body.reason_code).execution_options(synchronize_session=False)).rowcount
        if not done:
            raise _fail(ErrorCode.CONFLICT, f"This announcement is {row.state}.", "not_published", state=row.state)
        db.refresh(row)
        audit(db, kind="announcement.unpublished", actor=actor.subject, subject=f"announcement:{announcement_id}",
              now=now, roles=_roles(actor), department="D9", reason_code=body.reason_code,
              before={"state": "published"}, after={"state": "unpublished", "note": body.note})
        db.flush()
        return _announcement(row, now)


# --- public app reads ----------------------------------------------------------------------------------------------------


def _limit(request: Request, now: datetime) -> None:
    limiter = getattr(request.app.state, "app_config_limiter", None)
    if limiter is None:
        limiter = request.app.state.app_config_limiter = FixedWindowLimiter(
            request.app.state.settings.service_area_public_rate_limit_per_minute)
    limiter.check(client_key(request.client.host if request.client else None), now)


@public_router.get("/versions/{app}")
def public_versions(app: Literal["customer", "partner"], request: Request, db: DbSession, now: Now) -> dict[str, Any]:
    _limit(request, now)
    return {"app": app, "platforms": version_policy(db, app)}


@public_router.get("/announcements")
def public_announcements(request: Request, db: DbSession, now: Now, audience: Literal["customers", "partners"],
                         language: Literal["en", "te", "hi"] = "en") -> dict[str, Any]:
    _limit(request, now)
    rows = db.scalars(select(Announcement).where(
        Announcement.state == "published", Announcement.audience.in_((audience, "both")),
        Announcement.language == language, Announcement.starts_at <= now,
        or_(Announcement.ends_at.is_(None), Announcement.ends_at > now)).order_by(
        Announcement.starts_at.desc(), Announcement.id.desc()).limit(20))
    return {"audience": audience, "language": language,
            "items": [{"id": f"an-{a.id}", "title": a.title, "body": a.body, "starts_at": _iso(a.starts_at),
                       "ends_at": _iso(a.ends_at)} for a in rows]}
