"""T-M2b (contract S1, WRK-GAT-001): the seven onboarding gates of a Solo partner, enforced by the server.

(1) Regular approval -> (2) Instant application + documents -> (3) verification (VO) -> (4) subscription or trial ->
(5) training + assessment (TR) -> (6) final activation (IO / DH of D4) -> (7) offers.

States: `locked` (an earlier gate is not passed), `open` (the partner or staff may act now), `pending` (submitted, waiting
for a decision), `passed`, `failed`. Gates 1, 3, 5 and 6 are staff decisions recorded in `worker_gate_decisions`; the
latest row of a gate is its result. Gates 3, 5 and 6 must be decided by three different people (P4 section 11B, 409
`separation_of_duties`).

`Settings.instant_gates_enforced` switches the rules on: gate order, the three-person rule, the approved-pincode check at
activation and the offer filters (dispatch: approved pincode, valid subscription). Off keeps the earlier unordered
routes (development)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.gates.models import (
    SEPARATED_GATES, GateOutcome, SubscriptionPlan, SubscriptionStatus, WorkerGateDecision, WorkerSubscription,
)
from app.onboarding.models import (
    ApplicationStatus, DocumentStatus, WorkerApplication, WorkerKycDocument,
)
from app.workers.models import Worker

GATE_NAMES = {1: "regular_approval", 2: "application", 3: "verification", 4: "subscription", 5: "training",
              6: "activation", 7: "offers"}
OPEN_APPLICATION = (ApplicationStatus.SUBMITTED.value, ApplicationStatus.UNDER_REVIEW.value)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class GateView:
    gate: int
    name: str
    state: str
    decided_at: datetime | None = None
    reason_code: str | None = None


def latest_decision(db: Session, subject: str, gate: int) -> WorkerGateDecision | None:
    return db.scalar(select(WorkerGateDecision).where(
        WorkerGateDecision.auth_subject == subject, WorkerGateDecision.gate == gate)
        .order_by(WorkerGateDecision.id.desc()).limit(1))


def latest_application(db: Session, subject: str, *, lock: bool = False) -> WorkerApplication | None:
    query = (select(WorkerApplication).where(WorkerApplication.auth_subject == subject)
             .order_by(WorkerApplication.created_at.desc(), WorkerApplication.id.desc()).limit(1))
    return db.scalar(query.with_for_update() if lock else query)


def worker_for(db: Session, subject: str) -> Worker | None:
    return db.scalar(select(Worker).where(Worker.auth_subject == subject).limit(1))


def subscription_for(db: Session, subject: str) -> WorkerSubscription | None:
    return db.scalar(select(WorkerSubscription).where(WorkerSubscription.auth_subject == subject))


def subscription_state(sub: WorkerSubscription | None, now: datetime) -> str:
    """none / trial / active / expired, computed from the clock (a trial ends at `trial_ends_at`)."""
    if sub is None:
        return "none"
    if sub.status == SubscriptionStatus.ACTIVE.value:
        return "active" if sub.expires_at is None or _aware(sub.expires_at) > _aware(now) else "expired"
    if sub.status == SubscriptionStatus.TRIAL.value:
        return "trial" if sub.trial_ends_at is not None and _aware(sub.trial_ends_at) > _aware(now) else "expired"
    return "expired"


def effective_subscription(db: Session, subject: str) -> WorkerSubscription | None:
    """S1-T3: the record that decides gate 4. A team MEMBER uses the team owner's subscription, and only when its plan
    is `team` (a member's own trial or plan does not count); everyone else uses their own."""
    from app.teams.service import team_owner_subject

    owner = team_owner_subject(db, subject)
    if owner is None:
        return subscription_for(db, subject)
    sub = subscription_for(db, owner)
    return sub if sub is not None and sub.plan == SubscriptionPlan.TEAM.value else None


def subscription_valid(db: Session, subject: str, now: datetime) -> bool:
    return subscription_state(effective_subscription(db, subject), now) in ("trial", "active")


def workers_with_valid_subscription(db: Session, workers: list[Worker], now: datetime) -> set[str]:
    """The ids of the workers whose trial or subscription is valid at `now`: found by the record's worker id or, for a
    partner whose record predates the worker row, by the sign-in. One query for all workers (dispatch).
    S1-T3: a team MEMBER counts only through the owner's valid `team` plan (as `effective_subscription`)."""
    from app.teams.models import MembershipStatus, TeamRole, WorkerTeam, WorkerTeamMember

    valid = [s for s in db.scalars(select(WorkerSubscription)) if subscription_state(s, now) in ("trial", "active")]
    ids = {s.worker_id for s in valid if s.worker_id}
    subjects = {s.auth_subject for s in valid}
    team_valid = {s.auth_subject for s in valid if s.plan == SubscriptionPlan.TEAM.value}
    member_owner = {subject: owner for subject, owner in db.execute(
        select(WorkerTeamMember.auth_subject, WorkerTeam.owner_subject)
        .join(WorkerTeam, WorkerTeam.id == WorkerTeamMember.team_id)
        .where(WorkerTeamMember.status == MembershipStatus.ACTIVE.value,
               WorkerTeamMember.role == TeamRole.MEMBER.value))}
    out = set()
    for w in workers:
        if w.auth_subject and w.auth_subject in member_owner:
            if member_owner[w.auth_subject] in team_valid:
                out.add(w.id)
        elif w.id in ids or (w.auth_subject and w.auth_subject in subjects):
            out.add(w.id)
    return out


def _docs_complete(db: Session, application: WorkerApplication, required: tuple[str, ...]) -> bool:
    have = {d.doc_type for d in db.scalars(select(WorkerKycDocument).where(
        WorkerKycDocument.application_id == application.id))}
    return all(doc in have for doc in required)


def gate_states(db: Session, subject: str, now: datetime, *, required_documents: tuple[str, ...]) -> list[GateView]:
    """All seven gates for the partner with this sign-in (read-only)."""
    d1 = latest_decision(db, subject, 1)
    application = latest_application(db, subject)
    worker = worker_for(db, subject)
    d3, d5, d6 = (latest_decision(db, subject, g) for g in (3, 5, 6))
    sub_state = subscription_state(effective_subscription(db, subject), now)  # S1-T3: a member uses the team's

    g1 = "passed" if d1 and d1.outcome == "passed" else "failed" if d1 else "open"
    if g1 != "passed":
        g2 = "locked"
    elif application is None:
        g2 = "open"
    elif _docs_complete(db, application, required_documents):  # a rejected application stays "submitted": gate 3 fails
        g2 = "passed"
    else:
        g2 = "open"
    if g2 != "passed":
        g3 = "locked"
    elif application is not None and application.status == ApplicationStatus.APPROVED.value and d3 and d3.outcome == "passed":
        g3 = "passed"
    elif application is not None and application.status == ApplicationStatus.REJECTED.value:
        g3 = "failed"
    else:
        g3 = "pending"
    if g3 != "passed":
        g4 = "locked"
    else:
        g4 = {"trial": "passed", "active": "passed", "expired": "failed", "none": "open"}[sub_state]
    if g4 != "passed":
        g5 = "locked"
    elif d5 and d5.outcome == "passed":
        g5 = "passed"
    elif d5 and d5.outcome == "failed":
        g5 = "failed"
    else:
        g5 = "open"
    if g5 != "passed":
        g6 = "locked"
    elif d6 and d6.outcome == "passed" and worker is not None and worker.active:
        g6 = "passed"
    elif d6 and d6.outcome == "failed":
        g6 = "failed"
    else:
        g6 = "open"
    g7 = "open" if g6 == "passed" else "locked"
    decided = {1: d1, 3: d3, 5: d5, 6: d6}
    states = {1: g1, 2: g2, 3: g3, 4: g4, 5: g5, 6: g6, 7: g7}
    return [GateView(gate=n, name=GATE_NAMES[n], state=states[n],
                     decided_at=decided[n].decided_at if decided.get(n) else None,
                     reason_code=decided[n].reason_code if decided.get(n) else None) for n in range(1, 8)]


def next_action(states: list[GateView], *, subscription_trial_enabled: bool = False) -> str | None:
    for view in states:
        if view.state in ("open", "failed"):
            return {1: "await_regular_approval", 2: "submit_application", 3: "await_verification",
                    4: "start_trial" if subscription_trial_enabled else "purchase_subscription",
                    5: "complete_training", 6: "await_activation", 7: "go_online"}[view.gate]
        if view.state == "pending":
            return "await_decision"
    return None


def ensure_gates_passed(db: Session, subject: str, upto: int, now: datetime, *,
                        required_documents: tuple[str, ...]) -> None:
    """409 `gate_order` (listing the gates still open) unless every gate before `upto` is passed."""
    states = gate_states(db, subject, now, required_documents=required_documents)
    open_gates = [v.gate for v in states if v.gate < upto and v.state != "passed"]
    if open_gates:
        raise ApiError(ErrorCode.CONFLICT, "An earlier onboarding gate is not passed.",
                       details={"reason": "gate_order", "open_gates": open_gates, "gate": upto})


def record_decision(db: Session, *, subject: str, gate: int, outcome: GateOutcome, actor: str, role: str,
                    reason_code: str | None, now: datetime, reference: str | None = None,
                    check_separation: bool = True) -> WorkerGateDecision:
    """Appends a gate decision. Gates 3, 5 and 6: the decider must differ from the latest deciders of the other two
    (409 `separation_of_duties`). The application row is locked so two requests cannot both pass the check."""
    if gate in SEPARATED_GATES and check_separation:
        latest_application(db, subject, lock=True)
        for other in SEPARATED_GATES:
            if other == gate:
                continue
            previous = latest_decision(db, subject, other)
            if previous is not None and previous.decided_by == actor:
                raise ApiError(ErrorCode.CONFLICT, "A different person must decide this gate for this partner.",
                               details={"reason": "separation_of_duties", "gate": gate, "decided_gate": other})
    decision = WorkerGateDecision(auth_subject=subject, gate=gate, outcome=outcome.value, decided_by=actor, role=role,
                                  reason_code=reason_code, reference=reference, decided_at=now)
    db.add(decision)
    db.flush()
    return decision


# --- subscription / trial (E-10, E-11) -------------------------------------------------------------------------


def start_trial(db: Session, subject: str, now: datetime, trial_days: int) -> WorkerSubscription:
    """S1-T3: a team member cannot start a trial (403 `team_owner_only`: the team's trial is the owner's); a partner who
    declared `team` gets a `team` trial."""
    from app.teams.service import owner_only, partner_type_of, team_owner_subject

    if team_owner_subject(db, subject) is not None:
        raise owner_only()
    existing = subscription_for(db, subject)
    if existing is not None:
        raise ApiError(ErrorCode.CONFLICT, "The trial was already used.", details={"reason": "trial_already_used"})
    worker = worker_for(db, subject)
    plan = SubscriptionPlan.TEAM.value if partner_type_of(db, subject) == "team" else SubscriptionPlan.SOLO.value
    sub = WorkerSubscription(id=f"sub-{uuid4().hex}", auth_subject=subject, worker_id=worker.id if worker else None,
                             plan=plan, status=SubscriptionStatus.TRIAL.value,
                             trial_started_at=now, trial_ends_at=now + timedelta(days=trial_days), created_at=now,
                             updated_at=now)
    db.add(sub)
    db.flush()
    return sub


# --- approved service pincodes (E-03) --------------------------------------------------------------------------


def approved_pincodes_of(db: Session, worker_id: str) -> list[str]:
    from app.gates.pincodes import WorkerServicePincode

    return sorted(db.scalars(select(WorkerServicePincode.pincode).where(WorkerServicePincode.worker_id == worker_id)))


def servable_pincodes_of(db: Session, worker_id: str) -> list[str]:
    """The worker's approved pincodes that are Pilot or Live for Instant."""
    from app.service_area.status_models import AreaStatus, ServiceAreaPincode

    approved = approved_pincodes_of(db, worker_id)
    if not approved:
        return []
    live = (AreaStatus.PILOT.value, AreaStatus.LIVE.value)
    return sorted(db.scalars(select(ServiceAreaPincode.pincode).where(
        ServiceAreaPincode.pincode.in_(approved), ServiceAreaPincode.instant_status.in_(live))))


def ensure_servable_pincode(db: Session, worker_id: str) -> None:
    """E-03 activation gate (handover 10H): activation needs at least one approved service pincode that is Pilot or
    Live for Instant (409 `no_servable_pincode`)."""
    if not servable_pincodes_of(db, worker_id):
        raise ApiError(ErrorCode.CONFLICT, "The partner has no approved service pincode that is Pilot or Live for Instant.",
                       details={"reason": "no_servable_pincode", "approved_pincodes": approved_pincodes_of(db, worker_id)})


def grant_pincodes(db: Session, worker_id: str, pincodes: list[str], approved_by: str, now: datetime) -> None:
    from app.gates.pincodes import WorkerServicePincode

    have = set(approved_pincodes_of(db, worker_id))
    for pincode in sorted(set(pincodes) - have):
        db.add(WorkerServicePincode(worker_id=worker_id, pincode=pincode, approved_by=approved_by, approved_at=now))
    db.flush()
