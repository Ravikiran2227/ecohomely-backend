"""S1-T3 (PROPOSED contract R1 section 2): Team partner routes. Mounted only while INSTANT_TEAMS_ENABLED.

Partner (applicant sign-in; the verified phone comes from the token):
    PUT    /worker/applications/me/partner-type   {partner_type}            E-03 (change before gate 3)
    POST   /worker/team/invites                    {phone}, Idempotency-Key  E-141  owner (gates 1-3 passed)
    GET    /worker/team/invites/mine                                         CR-A11a pending invites to MY phone
    POST   /worker/team/invites/{invite_id}/accept Idempotency-Key           E-142  the invited phone only
    GET    /worker/team                                                      E-143  owner or member view (no money)
    DELETE /worker/team/members/{member_id}        {reason_code}             E-144  owner removes
    POST   /worker/team/leave                      {reason_code}             E-144  member leaves

Staff (P4 roles; partner tokens never reach these: staff realm):
    GET    /operations/teams?status=&pincode=&limit=&offset=                 E-145  PM, VO, TR, IO, SA, AU,
    GET    /operations/teams/{team_id}                                              DH head of D2 / D4 / D11

No contact data is ever returned (invites show a masked phone); no earnings anywhere."""

import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select

from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.gates import service as gates
from app.gates.pincodes import WorkerServicePincode
from app.idempotency.service import run_once
from app.onboarding.identity import CurrentApplicant
from app.onboarding.models import ApplicationStatus, WorkerApplication
from app.service_area.router import _refusals_roll_back
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.teams import service
from app.teams.models import InviteStatus, MembershipStatus, TeamRole, WorkerTeam, WorkerTeamInvite, WorkerTeamMember
from app.workers.dependencies import DbSession
from app.workers.models import Worker

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[a-z0-9_]+$")]
PHONE_PATTERN = re.compile(r"\+[1-9][0-9]{7,14}")

partner_router = APIRouter(prefix="/worker", tags=["teams"])
staff_router = APIRouter(prefix="/operations/teams", tags=["operations"])
TeamViewer = Annotated[StaffActor, Depends(require_staff_role(R.PM, R.VO, R.TR, R.IO, R.SA, R.AU, R.DH))]
TEAM_DEPARTMENTS = (Department.D2, Department.D4, Department.D11)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _settings(request: Request) -> Any:
    return request.app.state.settings


def _gates_before_team(request: Request, db: Any, subject: str, now: datetime) -> None:
    """While INSTANT_GATES_ENFORCED a team owner has passed gates 1 to 3 (approved, verified) before inviting."""
    if _settings(request).instant_gates_enforced:
        gates.ensure_gates_passed(db, subject, 4, now, required_documents=_settings(request).kyc_required_documents)


class PartnerTypeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    partner_type: Literal["solo", "team"]


class InviteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phone: Annotated[str, StringConstraints(strip_whitespace=True, max_length=20)]


def _checked_phone(value: str) -> str:
    """CR-A11c: a phone that is not E.164 is 422 `phone_invalid` (a reason the app can branch on)."""
    if not PHONE_PATTERN.fullmatch(value):
        raise ApiError(ErrorCode.VALIDATION, "Send the phone as +<country code><number>.",
                       details={"reason": "phone_invalid"})
    return value


class ReasonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: ReasonCode


# --- partner ----------------------------------------------------------------------------------------------------


@partner_router.put("/applications/me/partner-type")
def change_partner_type(body: PartnerTypeBody, applicant: CurrentApplicant, db: DbSession,
                        now: Now) -> dict[str, Any]:
    """E-03: 404 `application_not_found`; 409 `partner_type_locked` once gate 3 is decided as approved, or while the
    partner is in a team (a team owner or member keeps the type)."""
    application = db.scalar(select(WorkerApplication).where(WorkerApplication.auth_subject == applicant.uid)
                            .order_by(WorkerApplication.created_at.desc()).limit(1))
    if application is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No application.", details={"reason": "application_not_found"})
    if application.status == ApplicationStatus.APPROVED.value or service.membership_of(db, applicant.uid) is not None:
        raise ApiError(ErrorCode.CONFLICT, "The partner type can no longer change.",
                       details={"reason": "partner_type_locked"})
    application.partner_type = None if body.partner_type == "solo" else "team"
    application.updated_at = now
    db.flush()
    return {"partner_type": body.partner_type}


@partner_router.post("/team/invites", status_code=201)
def create_invite(body: InviteBody, key: IdempotencyKey, request: Request, applicant: CurrentApplicant,
                  db: DbSession, now: Now, response: Response) -> dict[str, Any]:
    """E-141: 403 `team_owner_only` (not a team partner, or a member); 409 `gate_order`, `team_full`,
    `already_in_team`, `invite_exists`; 422 `invite_invalid` (self, or the owner of a team)."""
    settings = _settings(request)
    invited_phone = _checked_phone(body.phone)

    def produce() -> tuple[int, Any]:
        _gates_before_team(request, db, applicant.uid, now)
        row = service.invite(db, owner_subject=applicant.uid, owner_phone=applicant.phone, phone=invited_phone,
                             now=now, max_members=settings.team_max_members, ttl_hours=settings.team_invite_ttl_hours)
        return 201, {"invite_id": row.id, "phone_masked": row.phone_masked, "expires_at": _iso(row.expires_at),
                     "status": row.status}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="worker.team.invite", actor=applicant.uid, key=key,
                                           body=body.model_dump(), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@partner_router.get("/team/invites/mine")
def my_invites(applicant: CurrentApplicant, db: DbSession, now: Now) -> dict[str, Any]:
    """CR-A11a: the pending, unexpired invites to the caller's VERIFIED phone (newest first)."""
    rows = db.scalars(select(WorkerTeamInvite).where(
        WorkerTeamInvite.phone_hash == service.phone_hash(applicant.phone),
        WorkerTeamInvite.status == InviteStatus.PENDING.value).order_by(WorkerTeamInvite.created_at.desc()))
    items = []
    for row in rows:
        if service._aware(row.expires_at) <= service._aware(now):
            continue
        team = db.get(WorkerTeam, row.team_id)
        items.append({"invite_id": row.id, "team_id": row.team_id, "expires_at": _iso(row.expires_at),
                      "owner_first_name": service.first_name(db, team.owner_subject) if team else None})
    return {"items": items}


@partner_router.post("/team/invites/{invite_id}/accept")
def accept_invite(invite_id: str, key: IdempotencyKey, request: Request, applicant: CurrentApplicant,
                  db: DbSession, now: Now, response: Response) -> dict[str, Any]:
    """E-142: 404 `invite_not_found` (unknown id, or not your phone); 409 `invite_expired`, `invite_not_pending`,
    `already_in_team`, `team_full`. The member then passes gates 2 to 6 personally."""
    settings = _settings(request)

    def produce() -> tuple[int, Any]:
        member = service.accept(db, subject=applicant.uid, phone=applicant.phone, invite_id=invite_id, now=now,
                                max_members=settings.team_max_members)
        return 200, {"team_id": member.team_id, "member_id": member.id, "role": member.role}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="worker.team.accept", actor=applicant.uid, key=key,
                                           body={"invite_id": invite_id}, now=now, produce=produce)
    response.status_code = code
    return payload


def _gates_summary(request: Request, db: Any, subject: str, now: datetime) -> dict[str, Any]:
    states = gates.gate_states(db, subject, now, required_documents=_settings(request).kyc_required_documents)
    return {"passed": sum(1 for v in states if v.state == "passed"), "total": len(states),
            "next_action": gates.next_action(states)}


@partner_router.get("/team")
def my_team(request: Request, applicant: CurrentApplicant, db: DbSession, now: Now) -> dict[str, Any]:
    """E-143: owner view (members, pending invites, masked) or member view; 404 `not_in_team`. Never money or
    contact data."""
    settings = _settings(request)
    membership = service.membership_of(db, applicant.uid)
    if membership is None:
        raise ApiError(ErrorCode.NOT_FOUND, "You are not in a team.", details={"reason": "not_in_team"})
    team = db.get(WorkerTeam, membership.team_id)
    assert team is not None
    state = service.team_state(db, team, settings.team_min_active_members)
    if membership.role == TeamRole.MEMBER.value:
        mine = _gates_summary(request, db, applicant.uid, now)
        return {"team_id": team.id, "role": "member", "status": "active" if state.active else "inactive",
                "owner_first_name": service.first_name(db, team.owner_subject), "my_status": mine}
    members = []
    rows = db.scalars(select(WorkerTeamMember).where(WorkerTeamMember.team_id == team.id,
                                                     WorkerTeamMember.status == MembershipStatus.ACTIVE.value,
                                                     WorkerTeamMember.role == TeamRole.MEMBER.value)
                      .order_by(WorkerTeamMember.joined_at, WorkerTeamMember.id))
    for m in rows:
        worker = db.scalar(select(Worker).where(Worker.auth_subject == m.auth_subject).limit(1))
        members.append({"member_id": m.id, "first_name": service.first_name(db, m.auth_subject),
                        "gates_summary": _gates_summary(request, db, m.auth_subject, now),
                        "instant_active": bool(worker and worker.active), "joined_at": _iso(m.joined_at)})
    invites = [{"invite_id": i.id, "phone_masked": i.phone_masked, "expires_at": _iso(i.expires_at)}
               for i in service._pending_invites(db, team.id, now)]
    return {"team_id": team.id, "role": "owner", "status": "active" if state.active else "inactive",
            "active_members": state.active_members, "min_active_members": settings.team_min_active_members,
            "max_members": settings.team_max_members, "members": members, "pending_invites": invites}


@partner_router.delete("/team/members/{member_id}")
def remove_member(member_id: str, body: ReasonBody, applicant: CurrentApplicant, db: DbSession,
                  now: Now) -> dict[str, Any]:
    """E-144 (owner): 403 `team_owner_only`; 404 `not_in_team`. Other members are unchanged."""
    member = service.remove(db, owner_subject=applicant.uid, member_id=member_id, reason=body.reason_code, now=now)
    return {"member_id": member.id, "status": "removed"}


@partner_router.post("/team/leave")
def leave_team(body: ReasonBody, applicant: CurrentApplicant, db: DbSession, now: Now) -> dict[str, Any]:
    """E-144 (member): 404 `not_in_team`; 409 `owner_cannot_leave`."""
    member = service.leave(db, subject=applicant.uid, reason=body.reason_code, now=now)
    return {"member_id": member.id, "status": "left"}


# --- staff (E-145) ----------------------------------------------------------------------------------------------


def _scope(actor: StaffActor) -> None:
    """A DH only as head of D2, D4 or D11; the other listed roles as granted."""
    if actor.roles & {R.PM, R.VO, R.TR, R.IO, R.SA, R.AU}:
        return
    if not any(acts_as_head_of(actor, d) for d in TEAM_DEPARTMENTS):
        raise ApiError(ErrorCode.FORBIDDEN, "You may act only for your own department.",
                       details={"reason": "department_scope", "department": "D2/D4/D11"})


def _masked_name(db: Any, subject: str) -> str:
    """`Ravi K.`: first name and the initial of the last name only (M)."""
    worker = db.scalar(select(Worker).where(Worker.auth_subject == subject).limit(1))
    name = worker.name if worker is not None else db.scalar(
        select(WorkerApplication.name).where(WorkerApplication.auth_subject == subject).limit(1)) or "Partner"
    parts = name.split()
    return parts[0] + (f" {parts[-1][0]}." if len(parts) > 1 else "")


def _staff_team(request: Request, db: Any, team: WorkerTeam, now: datetime) -> dict[str, Any]:
    settings = _settings(request)
    state = service.team_state(db, team, settings.team_min_active_members)
    people = []
    for m in db.scalars(select(WorkerTeamMember).where(WorkerTeamMember.team_id == team.id,
                                                       WorkerTeamMember.status == MembershipStatus.ACTIVE.value)
                        .order_by(WorkerTeamMember.joined_at, WorkerTeamMember.id)):
        worker = db.scalar(select(Worker).where(Worker.auth_subject == m.auth_subject).limit(1))
        people.append({"member_id": m.id, "role": m.role, "name_masked": _masked_name(db, m.auth_subject),
                       "worker_id": worker.id if worker else None,
                       "gates": _gates_summary(request, db, m.auth_subject, now),
                       "instant_active": bool(worker and worker.active)})
    # CR-B-S2-3: the approved service pincodes of the members (a team has no pincode of its own) and the setting.
    from app.gates.pincodes import WorkerServicePincode

    ids = [p["worker_id"] for p in people if p["worker_id"]]
    owner = next((p["worker_id"] for p in people if p["role"] == "owner"), None)
    pins = sorted(set(db.scalars(select(WorkerServicePincode.pincode).where(
        WorkerServicePincode.worker_id.in_(ids))))) if ids else []
    owner_pins = sorted(db.scalars(select(WorkerServicePincode.pincode).where(
        WorkerServicePincode.worker_id == owner))) if owner else []
    return {"team_id": team.id, "status": "active" if state.active else "inactive",
            "active_members": state.active_members, "min_active_members": settings.team_min_active_members,
            "pincode": (owner_pins or pins or [None])[0], "pincodes": pins, "members": people,
            "created_at": _iso(team.created_at)}


@staff_router.get("")
def list_teams(request: Request, actor: TeamViewer, db: DbSession, now: Now,
               status: Literal["active", "inactive"] | None = None,
               pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None,
               limit: Annotated[int, Query(ge=1, le=100)] = 50,
               offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """E-145: `pincode` = a team with a person approved for that service pincode."""
    _scope(actor)
    teams = list(db.scalars(select(WorkerTeam).order_by(WorkerTeam.created_at, WorkerTeam.id)))
    views = [_staff_team(request, db, t, now) for t in teams]
    if status is not None:
        views = [v for v in views if v["status"] == status]
    if pincode is not None:
        with_pin = set(db.scalars(select(WorkerServicePincode.worker_id).where(WorkerServicePincode.pincode == pincode)))
        views = [v for v in views if any(p["worker_id"] in with_pin for p in v["members"])]
    page = views[offset:offset + limit]
    return {"items": page, "limit": limit, "offset": offset, "total": len(views),
            "has_more": offset + len(page) < len(views)}


@staff_router.get("/{team_id}")
def team_detail(team_id: str, request: Request, actor: TeamViewer, db: DbSession, now: Now) -> dict[str, Any]:
    _scope(actor)
    team = db.get(WorkerTeam, team_id)
    if team is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Team not found.")
    return _staff_team(request, db, team, now)
