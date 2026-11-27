"""S1-T3 (PROPOSED contract R1 section 2): Team partner rules. Writes nothing on its own except through the functions
named for a change; every change records a staff-audit-style event (actor = the partner's sign-in).

Rules (decided defaults; DECISIONS T-92..):
- A team is created the first time a partner who declared `partner_type: team` (E-03) and passed gates 1 to 3 invites
  someone; the owner holds an `owner` membership. A partner in a team (owner or member) cannot be in another one.
- Invites go to an E.164 phone; only its SHA-256 hash and a mask are kept. Accepting needs the caller's VERIFIED phone
  to hash to the same value: any other caller, or an unknown id, gets 404 `invite_not_found` (an invite's existence is
  not revealed).
- Size: members (without the owner) + pending unexpired invites <= TEAM_MAX_MEMBERS (409 `team_full`).
- A team is ACTIVE when the owner's worker row is active and at least TEAM_MIN_ACTIVE_MEMBERS members' worker rows are
  active. While a team is inactive nobody in it gets NEW Instant offers (dispatch `team_inactive`); accepted jobs go on.
- Gate 4 of a member is the team's: the OWNER's subscription when its plan is `team` (a member's own trial or plan does
  not count). A member cannot start a trial or buy a plan (403 `team_owner_only`)."""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.core.errors import ApiError, ErrorCode
from app.onboarding.models import WorkerApplication
from app.teams.models import (
    InviteStatus, MembershipStatus, PartnerType, TeamRole, WorkerTeam, WorkerTeamInvite, WorkerTeamMember,
)
from app.workers.models import Worker


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def phone_hash(phone: str) -> str:
    return hashlib.sha256(phone.strip().encode("utf-8")).hexdigest()


def phone_masked(phone: str) -> str:
    """`+91******10`: the country code and the last two digits only."""
    digits = phone.strip()
    return f"{digits[:3]}{'*' * max(len(digits) - 5, 0)}{digits[-2:]}"


def _conflict(reason: str, message: str, **details: Any) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"reason": reason, **details})


def _not_found(reason: str, message: str) -> ApiError:
    return ApiError(ErrorCode.NOT_FOUND, message, details={"reason": reason})


def owner_only() -> ApiError:
    return ApiError(ErrorCode.FORBIDDEN, "Only the team owner can do this.", details={"reason": "team_owner_only"})


# --- reads ------------------------------------------------------------------------------------------------------


def membership_of(db: Session, subject: str) -> WorkerTeamMember | None:
    return db.scalar(select(WorkerTeamMember).where(WorkerTeamMember.auth_subject == subject,
                                                    WorkerTeamMember.status == MembershipStatus.ACTIVE.value))


def team_owner_subject(db: Session, subject: str) -> str | None:
    """The owner's sign-in when `subject` is an active MEMBER (not the owner) of a team; else None."""
    member = membership_of(db, subject)
    if member is None or member.role != TeamRole.MEMBER.value:
        return None
    team = db.get(WorkerTeam, member.team_id)
    return team.owner_subject if team else None


def partner_type_of(db: Session, subject: str) -> str:
    application = db.scalar(select(WorkerApplication).where(WorkerApplication.auth_subject == subject)
                            .order_by(WorkerApplication.created_at.desc()).limit(1))
    return (application.partner_type if application is not None else None) or PartnerType.SOLO.value


def _active_members(db: Session, team_id: str) -> list[WorkerTeamMember]:
    return list(db.scalars(select(WorkerTeamMember).where(
        WorkerTeamMember.team_id == team_id, WorkerTeamMember.status == MembershipStatus.ACTIVE.value)
        .order_by(WorkerTeamMember.joined_at, WorkerTeamMember.id)))


def _workers_by_subject(db: Session, subjects: list[str]) -> dict[str, Worker]:
    if not subjects:
        return {}
    return {w.auth_subject: w for w in db.scalars(select(Worker).where(Worker.auth_subject.in_(subjects)))
            if w.auth_subject}


def _pending_invites(db: Session, team_id: str, now: datetime) -> list[WorkerTeamInvite]:
    return [i for i in db.scalars(select(WorkerTeamInvite).where(
        WorkerTeamInvite.team_id == team_id, WorkerTeamInvite.status == InviteStatus.PENDING.value)
        .order_by(WorkerTeamInvite.created_at, WorkerTeamInvite.id)) if _aware(i.expires_at) > _aware(now)]


@dataclass(frozen=True)
class TeamState:
    team: WorkerTeam
    owner_active: bool
    active_members: int  # members (not the owner) whose worker row is active
    active: bool


def team_state(db: Session, team: WorkerTeam, min_active: int) -> TeamState:
    members = _active_members(db, team.id)
    workers = _workers_by_subject(db, [m.auth_subject for m in members])
    owner = workers.get(team.owner_subject)
    owner_active = bool(owner and owner.active)
    active_members = sum(1 for m in members if m.role == TeamRole.MEMBER.value
                         and (w := workers.get(m.auth_subject)) is not None and w.active)
    return TeamState(team, owner_active, active_members, owner_active and active_members >= min_active)


def workers_in_inactive_teams(db: Session, workers: list[Worker], min_active: int) -> set[str]:
    """Dispatch (`team_inactive`): the ids of `workers` who belong to a team that is not active. Solo partners and
    workers without a sign-in are never in this set."""
    subjects = {w.auth_subject: w.id for w in workers if w.auth_subject}
    if not subjects:
        return set()
    rows = list(db.execute(select(WorkerTeamMember.auth_subject, WorkerTeamMember.team_id).where(
        WorkerTeamMember.status == MembershipStatus.ACTIVE.value, WorkerTeamMember.auth_subject.in_(list(subjects)))))
    inactive_teams = {team_id for team_id in {t for _, t in rows}
                      if (team := db.get(WorkerTeam, team_id)) is not None and not team_state(db, team, min_active).active}
    return {subjects[s] for s, t in rows if t in inactive_teams}


# --- changes ----------------------------------------------------------------------------------------------------


def _event(db: Session, kind: str, actor: str, subject: str, now: datetime, reason: str | None = None,
           after: dict[str, Any] | None = None) -> None:
    audit(db, kind=kind, actor=actor, subject=subject, now=now, roles=("partner",), reason_code=reason, after=after)


def _ensure_team(db: Session, owner_subject: str, now: datetime) -> WorkerTeam:
    team = db.scalar(select(WorkerTeam).where(WorkerTeam.owner_subject == owner_subject))
    if team is not None:
        return team
    if partner_type_of(db, owner_subject) != PartnerType.TEAM.value:
        raise owner_only()
    if membership_of(db, owner_subject) is not None:
        raise _conflict("already_in_team", "You are already in a team.")
    team = WorkerTeam(id=f"team-{uuid4().hex[:16]}", owner_subject=owner_subject, created_at=now, updated_at=now)
    db.add(team)
    db.flush()
    db.add(WorkerTeamMember(id=f"tm-{uuid4().hex[:16]}", team_id=team.id, auth_subject=owner_subject,
                            role=TeamRole.OWNER.value, status=MembershipStatus.ACTIVE.value, joined_at=now))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise _conflict("already_in_team", "You are already in a team.") from None
    _event(db, "team.created", owner_subject, team.id, now)
    return team


def _subject_of_phone(db: Session, phone: str) -> str | None:
    row = db.scalar(select(Worker.auth_subject).where(Worker.phone == phone, Worker.auth_subject.is_not(None)))
    if row:
        return row
    return db.scalar(select(WorkerApplication.auth_subject).where(WorkerApplication.phone == phone).limit(1))


def invite(db: Session, *, owner_subject: str, owner_phone: str, phone: str, now: datetime, max_members: int,
           ttl_hours: int) -> WorkerTeamInvite:
    """E-141. The caller must be (or become) a team owner."""
    if phone_hash(phone) == phone_hash(owner_phone):
        raise ApiError(ErrorCode.VALIDATION, "You cannot invite yourself.", details={"reason": "invite_invalid"})
    existing_member = membership_of(db, owner_subject)
    if existing_member is not None and existing_member.role != TeamRole.OWNER.value:
        raise owner_only()
    team = _ensure_team(db, owner_subject, now)
    invited = _subject_of_phone(db, phone)
    if invited is not None:
        if db.scalar(select(WorkerTeam.id).where(WorkerTeam.owner_subject == invited)) is not None:
            raise ApiError(ErrorCode.VALIDATION, "That partner owns a team.", details={"reason": "invite_invalid"})
        if membership_of(db, invited) is not None:
            raise _conflict("already_in_team", "That partner is already in a team.")
    pending = _pending_invites(db, team.id, now)
    if any(i.phone_hash == phone_hash(phone) for i in pending):
        raise _conflict("invite_exists", "An invite to this number is already pending.")
    members = [m for m in _active_members(db, team.id) if m.role == TeamRole.MEMBER.value]
    if len(members) + len(pending) >= max_members:
        raise _conflict("team_full", "The team is full.", max_members=max_members)
    row = WorkerTeamInvite(id=f"tinv-{uuid4().hex[:16]}", team_id=team.id, phone_hash=phone_hash(phone),
                           phone_masked=phone_masked(phone), status=InviteStatus.PENDING.value,
                           expires_at=now + timedelta(hours=ttl_hours), created_by_subject=owner_subject,
                           created_at=now, updated_at=now)
    db.add(row)
    db.flush()
    _event(db, "team.invite_created", owner_subject, row.id, now, after={"team_id": team.id,
                                                                         "phone_masked": row.phone_masked})
    return row


def accept(db: Session, *, subject: str, phone: str, invite_id: str, now: datetime,
           max_members: int) -> WorkerTeamMember:
    """E-142. The caller's VERIFIED phone must be the invited one (else 404, as for an unknown id)."""
    row = db.scalar(select(WorkerTeamInvite).where(WorkerTeamInvite.id == invite_id).with_for_update())
    if row is None or row.phone_hash != phone_hash(phone):
        raise _not_found("invite_not_found", "Invite not found.")
    if row.status == InviteStatus.PENDING.value and _aware(row.expires_at) <= _aware(now):
        # Expiry is computed from the clock (a refusal writes nothing); `expire_invites` records it for the audit.
        raise _conflict("invite_expired", "This invite has expired.")
    if row.status != InviteStatus.PENDING.value:
        raise _conflict("invite_expired" if row.status == InviteStatus.EXPIRED.value else "invite_not_pending",
                        "This invite can no longer be accepted.")
    team = db.get(WorkerTeam, row.team_id)
    if team is None:  # pragma: no cover - foreign key
        raise _not_found("invite_not_found", "Invite not found.")
    if team.owner_subject == subject or membership_of(db, subject) is not None or db.scalar(
            select(WorkerTeam.id).where(WorkerTeam.owner_subject == subject)) is not None:
        raise _conflict("already_in_team", "You are already in a team.")
    members = [m for m in _active_members(db, team.id) if m.role == TeamRole.MEMBER.value]
    if len(members) >= max_members:
        raise _conflict("team_full", "The team is full.", max_members=max_members)
    moved = db.execute(update(WorkerTeamInvite).where(WorkerTeamInvite.id == row.id,
                                                      WorkerTeamInvite.status == InviteStatus.PENDING.value)
                       .values(status=InviteStatus.ACCEPTED.value, accepted_by_subject=subject, updated_at=now)
                       .execution_options(synchronize_session=False)).rowcount  # type: ignore[attr-defined]
    if moved != 1:
        raise _conflict("invite_not_pending", "This invite can no longer be accepted.")
    member = WorkerTeamMember(id=f"tm-{uuid4().hex[:16]}", team_id=team.id, auth_subject=subject,
                              role=TeamRole.MEMBER.value, status=MembershipStatus.ACTIVE.value, joined_at=now)
    db.add(member)
    try:
        db.flush()
    except IntegrityError:  # a concurrent join of another team (one active membership per person)
        db.rollback()
        raise _conflict("already_in_team", "You are already in a team.") from None
    _event(db, "team.invite_accepted", subject, row.id, now, after={"team_id": team.id, "member_id": member.id})
    return member


def _end(db: Session, member: WorkerTeamMember, status: MembershipStatus, reason: str, now: datetime) -> None:
    moved = db.execute(update(WorkerTeamMember).where(WorkerTeamMember.id == member.id,
                                                      WorkerTeamMember.status == MembershipStatus.ACTIVE.value)
                       .values(status=status.value, ended_at=now, end_reason=reason)
                       .execution_options(synchronize_session=False)).rowcount  # type: ignore[attr-defined]
    if moved != 1:
        raise _not_found("not_in_team", "Not in this team.")
    db.expire(member)


def remove(db: Session, *, owner_subject: str, member_id: str, reason: str, now: datetime) -> WorkerTeamMember:
    """E-144 (owner removes). The removed person keeps everything else (Regular work, own records)."""
    team = db.scalar(select(WorkerTeam).where(WorkerTeam.owner_subject == owner_subject))
    if team is None:
        raise owner_only()
    member = db.get(WorkerTeamMember, member_id)
    if (member is None or member.team_id != team.id or member.role != TeamRole.MEMBER.value
            or member.status != MembershipStatus.ACTIVE.value):
        raise _not_found("not_in_team", "Not a member of your team.")
    _end(db, member, MembershipStatus.REMOVED, reason, now)
    _event(db, "team.member_removed", owner_subject, member.id, now, reason, after={"team_id": team.id})
    return member


def leave(db: Session, *, subject: str, reason: str, now: datetime) -> WorkerTeamMember:
    """E-144 (member leaves). The owner cannot leave (409 `owner_cannot_leave`)."""
    member = membership_of(db, subject)
    if member is None:
        raise _not_found("not_in_team", "You are not in a team.")
    if member.role == TeamRole.OWNER.value:
        raise _conflict("owner_cannot_leave", "The team owner cannot leave the team.")
    _end(db, member, MembershipStatus.LEFT, reason, now)
    _event(db, "team.member_left", subject, member.id, now, reason, after={"team_id": member.team_id})
    return member


# --- views ------------------------------------------------------------------------------------------------------


def first_name(db: Session, subject: str) -> str:
    worker = db.scalar(select(Worker).where(Worker.auth_subject == subject).limit(1))
    name = worker.name if worker is not None else db.scalar(
        select(WorkerApplication.name).where(WorkerApplication.auth_subject == subject).limit(1))
    return (name or "").split(" ")[0] or "Partner"


def count_teams(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(WorkerTeam)) or 0


def expire_invites(database: Any, now: datetime, limit: int = 500) -> dict[str, list[str]]:
    """Scheduler task `team_invite_expiry`: PENDING invites past `expires_at` -> EXPIRED, each with an audit event."""
    result: dict[str, list[str]] = {"expired": []}
    with database.session_factory() as session, session.begin():
        for row in session.scalars(select(WorkerTeamInvite).where(
                WorkerTeamInvite.status == InviteStatus.PENDING.value, WorkerTeamInvite.expires_at <= now)
                .order_by(WorkerTeamInvite.expires_at, WorkerTeamInvite.id).limit(limit)):
            row.status, row.updated_at = InviteStatus.EXPIRED.value, now
            _event(session, "team.invite_expired", "system", row.id, now, after={"team_id": row.team_id})
            result["expired"].append(row.id)
    return result
