"""T2-M5: SOS service (contract S14). NEW / RECONSTRUCTED where the contract is silent (decisions T2-34..T2-38).

Raise (E-100 customer on their own job, E-101 the assigned partner): only while the job is between `accepted` and
`completed` (409 `job_not_active`). The same reporter raising again on the same job within 60 seconds gets the same
`sos_id` (no new row). More than 3 SOS by one reporter within 10 minutes: recorded (`rate_limited`) and answered 429.
A recorded SOS: an `sos.raised` audit event, a mock SMS to the operations line (`SOS_OPS_LINE_PHONE`), and an alert on
the Operations alert board (kind `sos`, high) until it is acknowledged.

Acknowledge within `SOS_ACK_MINUTES` (2): by `POST /operations/sos/{id}/status` or by acknowledging its alert on the
board (E-104). Otherwise `escalate_due` (scheduler / `python -m app.sos.ops escalate`) sends a mock SMS to every on-call
number (`SOS_ONCALL_PHONES`) once and records `escalated_at`. Close needs a reason. Every step is audited (D4).

Contact reveal (E-105): customer contact for CS, IO, DH (head of D4) and OC only while an SOS on this job is open or
acknowledged; partner contact for IO and DH (D4) while the job is active or an SOS on it is live. Reason required.
Every reveal, and every refusal, is an audit event `contact.revealed` / `contact.reveal_refused`; the phone is never
written to the audit log.

REVIEW_S1 fixes (19 Nov 2026):
- H5: a reveal is a stored grant (`contact_reveal_grants`) per staff member, job and party: `expires_at` = the earlier
  of the grant start + 2 hours and the close of the SOS it rests on. A repeat call inside the window is served from the
  same grant and never extends it; after it, a new grant needs a new call with a reason (a reason is required on every
  call). Every grant, every re-serve and every refusal is audited without the number. An SOS still not closed 2 hours
  after it was raised alerts the ops head once (mock SMS to SOS_OPS_HEAD_PHONES, a high item on the alert board, audit).
- H7: acknowledging or closing an SOS (its own route, or its alert / long-open alert on the board) is allowed only for
  IO, SA and a DH who heads D4, by their own grants; the legacy `operations` role is refused (it is NOT read as IO
  here), and so is OC. A refusal on the board is audited and leaves the SOS and the board alert unacknowledged.
- H8: the active-job windows are explicit status sets, never derived from the enum order."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.audit.service import record
from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.notifications.models import Channel, NotificationCategory, RecipientType
from app.notifications.outbound import send
from app.sos.models import LIVE, ContactRevealGrant, Reporter, SosAlert, SosNote, SosStatus

PREFIX = "sos-"
DEPARTMENT = "D4"  # Instant Services Operations
REPEAT_WINDOW = timedelta(seconds=60)
RATE_WINDOW = timedelta(minutes=10)
RATE_LIMIT = 3
REVEAL_MAX = timedelta(hours=2)
OPEN_TOO_LONG = timedelta(hours=2)  # H5: an SOS not closed after this alerts the ops head (decided 2 h, project head)
ALERT_KIND = "sos"
OPEN_TOO_LONG_KIND = "sos_open_too_long"
BOARD_KINDS = frozenset({ALERT_KIND, OPEN_TOO_LONG_KIND})  # H7: acknowledging these needs an SOS responder
# H7 as decided in handover v1.27 §10K (OPEN-T2-15), by the person's OWN grants (no legacy alias):
#   acknowledge an SOS: IO, SA, DH for D4, and OC (fast response);
#   close an SOS or silence an escalation (`sos_open_too_long`): IO, SA, DH for D4 only;
#   the legacy `operations` role does neither.
RESPONDER_ROLES = frozenset({"io", "sa"})
RESPONDER_DH = "dh"
ACKNOWLEDGE_ONLY_ROLES = frozenset({"oc"})
ACKNOWLEDGE, CLOSE = "acknowledge", "close"
# H8: explicit sets (contract E-100: "job from `accepted` to `completed`"). `tests/test_t2_fix_review1_sos.py` pins
# that every JobStatus is in exactly one of ACTIVE_FOR_SOS / NOT_ACTIVE_FOR_SOS, so a new status fails until classified.
ACTIVE_FOR_SOS = frozenset(s.value for s in (
    JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED, JobStatus.SCOPE_CONFIRMED, JobStatus.IN_PROGRESS,
    JobStatus.CHECKLIST_COMPLETED, JobStatus.EVIDENCE_SUBMITTED, JobStatus.CUSTOMER_CONFIRMATION,
    JobStatus.QUALITY_REVIEW, JobStatus.RE_CLEAN_REQUIRED, JobStatus.QUALITY_PASSED, JobStatus.COMPLETED))
NOT_ACTIVE_FOR_SOS = frozenset(s.value for s in (
    JobStatus.PAYMENT_PENDING, JobStatus.REQUESTED, JobStatus.VALIDATED, JobStatus.READY_FOR_DISPATCH,
    JobStatus.OFFERED, JobStatus.ASSIGNED, JobStatus.CANCELLED, JobStatus.NO_SHOW))
# Partner contact without an SOS: the partner's job is under way (assigned and not yet finished).
ACTIVE_FOR_PARTNER_CONTACT = frozenset(s.value for s in (
    JobStatus.ASSIGNED, JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED, JobStatus.SCOPE_CONFIRMED,
    JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED, JobStatus.EVIDENCE_SUBMITTED,
    JobStatus.CUSTOMER_CONFIRMATION, JobStatus.QUALITY_REVIEW, JobStatus.RE_CLEAN_REQUIRED, JobStatus.QUALITY_PASSED))


def _utc(value: datetime) -> datetime:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _utc(value).isoformat()


def sos_id(alert: SosAlert) -> str:
    return f"{PREFIX}{alert.id}"


def parse_id(value: str) -> int:
    if value.startswith(PREFIX) and value[len(PREFIX):].isdigit():
        return int(value[len(PREFIX):])
    raise ApiError(ErrorCode.NOT_FOUND, "SOS not found.", details={"reason": "sos_unknown"})


def load(db: Session, value: str, *, lock: bool = False) -> SosAlert:
    query = select(SosAlert).where(SosAlert.id == parse_id(value))
    alert = db.scalar(query.with_for_update() if lock else query)
    if alert is None:
        raise ApiError(ErrorCode.NOT_FOUND, "SOS not found.", details={"reason": "sos_unknown"})
    return alert


class RateLimited(Exception):
    """Raised AFTER the SOS row is written: the caller commits it, then answers 429."""

    def __init__(self, alert: SosAlert) -> None:
        super().__init__("rate_limited")
        self.alert = alert


# --- raise (E-100, E-101) ---------------------------------------------------------------------------------------------

def raise_sos(db: Session, *, job: Job, reporter: Reporter, reporter_id: str, latitude: float | None,
              longitude: float | None, note: str | None, now: datetime, ops_line_phone: str | None
              ) -> tuple[SosAlert, bool, bool]:
    """Returns (alert, replayed, ops_line_notified). Raises RateLimited (row written) above the limit."""
    if job.status not in ACTIVE_FOR_SOS:
        raise ApiError(ErrorCode.CONFLICT, "An SOS can be raised only while the job is under way.",
                       details={"reason": "job_not_active"})
    mine = (SosAlert.reporter_type == reporter.value, SosAlert.reporter_id == reporter_id)
    recent = db.scalar(select(SosAlert).where(*mine, SosAlert.job_id == job.id, SosAlert.created_at > now - REPEAT_WINDOW)
                       .order_by(SosAlert.id.desc()).limit(1))
    if recent is not None:
        return recent, True, False
    burst = db.scalar(select(func.count()).select_from(SosAlert).where(*mine, SosAlert.created_at > now - RATE_WINDOW))
    alert = SosAlert(job_id=job.id, reporter_type=reporter.value, reporter_id=reporter_id,
                     worker_id=job.assigned_worker_id, latitude=latitude, longitude=longitude, note=note,
                     status=SosStatus.OPEN.value, rate_limited=(burst or 0) >= RATE_LIMIT, created_at=now)
    db.add(alert)
    db.flush()
    record(db, kind="sos.raised", actor=f"{reporter.value}:{reporter_id}", subject=sos_id(alert), now=now,
           department=DEPARTMENT, after={"job_id": job.id, "rate_limited": alert.rate_limited})
    if alert.rate_limited:
        raise RateLimited(alert)
    notified = False
    if ops_line_phone:
        send(db, recipient_type=RecipientType.STAFF, recipient_id="ops-line", category=NotificationCategory.SOS_ALERT,
             title="SOS raised", body=f"SOS on job {job.id}. Open the Operations alert board now.", now=now,
             channel=Channel.SMS, phone_e164=ops_line_phone, job_id=job.id, data={"sos_id": sos_id(alert)})
        notified = True
    return alert, False, notified


# --- staff actions (E-103, E-104) ---------------------------------------------------------------------------------------

def acknowledge(db: Session, alert: SosAlert, *, actor: str, now: datetime, roles: frozenset[str] = frozenset(),
                via: str = "sos") -> bool:
    """False when it was already acknowledged or closed (the first acknowledgement stands)."""
    if alert.status != SosStatus.OPEN.value:
        return False
    alert.status, alert.acknowledged_at, alert.acknowledged_by = SosStatus.ACKNOWLEDGED.value, now, actor
    db.flush()
    seconds = int((_utc(now) - _utc(alert.created_at)).total_seconds())
    record(db, kind="sos.acknowledged", actor=actor, roles=roles, subject=sos_id(alert), now=now, department=DEPARTMENT,
           before={"status": "open"}, after={"status": alert.status, "seconds_to_ack": seconds, "via": via})
    return True


def is_responder(own_roles: frozenset[str], head_of: frozenset[str], *, action: str = CLOSE) -> bool:
    """H7 (§10K): IO or SA, or a DH who heads D4, by the person's own grants, may do both; OC may only ACKNOWLEDGE.
    `action` is ACKNOWLEDGE or CLOSE (closing an SOS and silencing an escalation). `operations` may do neither."""
    if action not in (ACKNOWLEDGE, CLOSE):
        raise ValueError(f"unknown SOS action {action!r}")
    if own_roles & RESPONDER_ROLES or (RESPONDER_DH in own_roles and DEPARTMENT in head_of):
        return True
    return action == ACKNOWLEDGE and bool(own_roles & ACKNOWLEDGE_ONLY_ROLES)


def board_action(kind: str) -> str:
    """H7 (§10K): acknowledging an `sos` board item acknowledges the SOS; acknowledging `sos_open_too_long` silences an
    escalation to the ops head, which needs a closer (IO, SA, DH of D4)."""
    return ACKNOWLEDGE if kind == ALERT_KIND else CLOSE


def board_responder(request: Any) -> tuple[str, frozenset[str], frozenset[str]] | None:
    """H7: the board caller's staff id, own (unaliased, department-scoped) roles and headed departments; None outside
    the staff realm (the dev operations token is the legacy `operations` role, never a responder)."""
    from fastapi.security import HTTPAuthorizationCredentials

    from app.auth.dev_actors import STAFF_REALM, _realm, staff_principal
    from app.staff.departments import scoped_principal_roles

    if _realm(request) != STAFF_REALM:
        return None
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    principal = staff_principal(request, HTTPAuthorizationCredentials(scheme=scheme, credentials=token.strip()))
    scoped = scoped_principal_roles(request.app.state, principal)
    return (principal.staff_id, frozenset(str(getattr(r, "value", r)) for r in scoped.roles),
            frozenset(str(getattr(d, "value", d)) for d in scoped.head_of))


def ensure_board_responder(db: Session, request: Any, *, kind: str, reference_id: str | None, actor: str,
                           now: datetime) -> None:
    """H7 hook (`app/alerts/router.acknowledge`, BEFORE the board acknowledgement is written): an `sos` or
    `sos_open_too_long` alert is acknowledged only by an SOS responder. A refusal is audited and committed, then 403;
    the SOS and its board alert stay unacknowledged, so the 2-minute escalation still runs."""
    who = board_responder(request)
    action = board_action(kind)
    if who is not None and is_responder(who[1], who[2], action=action):
        return
    record(db, kind="sos.acknowledge_refused", actor=actor if who is None else who[0],
           roles=frozenset() if who is None else who[1], subject=reference_id or "-", now=now, department=DEPARTMENT,
           after={"via": "alert_board", "alert_kind": kind, "action": action, "why": "not_an_sos_responder"})
    db.commit()
    raise ApiError(ErrorCode.FORBIDDEN, "Only Instant Ops, a super admin or the Instant Ops head may do this"
                   + (" (or the operations controller, to acknowledge)." if action == ACKNOWLEDGE else "."),
                   details={"reason": "sos_responder_required"})


def acknowledged_on_board(db: Session, *, reference_id: str | None, actor: str, now: datetime) -> None:
    """E-104 hook (`app/alerts/router.acknowledge`): acknowledging an `sos` alert acknowledges the SOS. The caller has
    passed `ensure_board_responder` first (H7)."""
    if reference_id:
        acknowledge(db, load(db, reference_id, lock=True), actor=actor, now=now, via="alert_board")


def close(db: Session, alert: SosAlert, *, actor: str, reason_code: str | None, now: datetime,
          roles: frozenset[str] = frozenset()) -> None:
    if alert.status == SosStatus.CLOSED.value:
        raise ApiError(ErrorCode.CONFLICT, "This SOS is already closed.", details={"reason": "already_closed"})
    if not reason_code:
        raise ApiError(ErrorCode.VALIDATION, "Closing an SOS needs a reason_code.", details={"reason": "reason_required"})
    before = alert.status
    alert.status, alert.closed_at, alert.closed_by, alert.close_reason = SosStatus.CLOSED.value, now, actor, reason_code
    db.flush()
    ended = db.execute(update(ContactRevealGrant).where(  # H5: every reveal grant resting on this SOS ends with it
        ContactRevealGrant.sos_id == alert.id, ContactRevealGrant.expires_at > now).values(expires_at=now)).rowcount
    record(db, kind="sos.closed", actor=actor, roles=roles, subject=sos_id(alert), now=now, department=DEPARTMENT,
           reason_code=reason_code, before={"status": before}, after={"status": alert.status, "reveals_ended": ended})


def add_note(db: Session, alert: SosAlert, *, actor: str, body: str, now: datetime) -> SosNote:
    note = SosNote(sos_id=alert.id, author=actor, body=body, created_at=now)
    db.add(note)
    db.flush()
    record(db, kind="sos.note_added", actor=actor, subject=sos_id(alert), now=now, department=DEPARTMENT)
    return note


def escalate_due(db: Session, *, now: datetime, ack_minutes: int, oncall_phones: tuple[str, ...]) -> list[str]:
    """Every open SOS older than `ack_minutes` and not escalated yet: one mock SMS per on-call number, once."""
    due = db.scalars(select(SosAlert).where(SosAlert.status == SosStatus.OPEN.value, SosAlert.escalated_at.is_(None),
                                            SosAlert.created_at <= now - timedelta(minutes=ack_minutes))
                     .order_by(SosAlert.id).with_for_update()).all()
    for alert in due:
        for phone in oncall_phones:
            send(db, recipient_type=RecipientType.STAFF, recipient_id="on-call", category=NotificationCategory.ESCALATION,
                 title="SOS not acknowledged",
                 body=f"SOS on job {alert.job_id} has no acknowledgement after {ack_minutes} minutes.", now=now,
                 channel=Channel.SMS, phone_e164=phone, job_id=alert.job_id, data={"sos_id": sos_id(alert)})
        alert.escalated_at = now
        db.flush()
        record(db, kind="sos.escalated", actor="system:scheduler", subject=sos_id(alert), now=now,
               department=DEPARTMENT, after={"recipients": len(oncall_phones), "channel": "sms_mock"})
    return [sos_id(a) for a in due]


def alert_open_too_long(db: Session, *, now: datetime, ops_head_phones: tuple[str, ...]) -> list[str]:
    """H5: every SOS still open or acknowledged 2 hours after it was raised, not alerted yet: a mock SMS to each ops-head
    number (none configured: the board item and the audit still happen), once; it then shows on the alert board as
    `sos_open_too_long` (high) until it is closed."""
    due = db.scalars(select(SosAlert).where(SosAlert.status.in_(LIVE), SosAlert.open_too_long_alerted_at.is_(None),
                                            SosAlert.created_at <= now - OPEN_TOO_LONG)
                     .order_by(SosAlert.id).with_for_update()).all()
    hours = int(OPEN_TOO_LONG.total_seconds() // 3600)
    for alert in due:
        for phone in ops_head_phones:
            send(db, recipient_type=RecipientType.STAFF, recipient_id="ops-head", category=NotificationCategory.ESCALATION,
                 title="SOS still open",
                 body=f"SOS on job {alert.job_id} is still open after {hours} hours. Review it or close it.", now=now,
                 channel=Channel.SMS, phone_e164=phone, job_id=alert.job_id, data={"sos_id": sos_id(alert)})
        alert.open_too_long_alerted_at = now
        db.flush()
        record(db, kind="sos.open_too_long", actor="system:scheduler", subject=sos_id(alert), now=now,
               department=DEPARTMENT, after={"status": alert.status, "recipients": len(ops_head_phones),
                                             "channel": "sms_mock", "to": "ops_head"})
    return [sos_id(a) for a in due]


# --- views ----------------------------------------------------------------------------------------------------------------

def item(db: Session, alert: SosAlert, *, notes: bool = False) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": sos_id(alert), "type": "sos", "job_id": alert.job_id, "reporter_type": alert.reporter_type,
        "reporter_id": alert.reporter_id, "worker_id": alert.worker_id, "status": alert.status,
        "latitude": alert.latitude, "longitude": alert.longitude, "note": alert.note,
        "rate_limited": alert.rate_limited, "created_at": _iso(alert.created_at),
        "acknowledged_at": _iso(alert.acknowledged_at), "acknowledged_by": alert.acknowledged_by,
        "escalated_at": _iso(alert.escalated_at), "closed_at": _iso(alert.closed_at), "closed_by": alert.closed_by,
        "close_reason": alert.close_reason}
    job = db.get(Job, alert.job_id)  # CR-B27: the job's locality and service pincode only, never the address
    view["area"] = job.area if job is not None else None
    view["pincode"] = job.service_pincode if job is not None else None
    if notes:
        view["notes"] = [{"id": f"sn-{n.id}", "author": n.author, "body": n.body, "created_at": _iso(n.created_at)}
                         for n in db.scalars(select(SosNote).where(SosNote.sos_id == alert.id).order_by(SosNote.id))]
    return view


def listing(db: Session, *, status: SosStatus | None, limit: int, offset: int) -> dict[str, Any]:
    query = select(SosAlert)
    if status is not None:
        query = query.where(SosAlert.status == status.value)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = db.scalars(query.order_by(SosAlert.id.desc()).limit(limit).offset(offset)).all()
    return {"items": [item(db, a) for a in page], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


def board_alerts(db: Session) -> list[dict[str, Any]]:
    """For `app/alerts/router.compute`: every OPEN SOS (acknowledged ones leave the board's urgent set), and (H5) every
    live SOS the ops head was alerted about because it is still not closed after 2 hours."""
    items = [{"kind": ALERT_KIND, "severity": "high", "job_id": a.job_id, "reference_id": sos_id(a),
              "since": a.created_at, "message": "SOS raised on this job. Acknowledge within 2 minutes."}
             for a in db.scalars(select(SosAlert).where(SosAlert.status == SosStatus.OPEN.value)
                                 .order_by(SosAlert.created_at).limit(50))]
    items += [{"kind": OPEN_TOO_LONG_KIND, "severity": "high", "job_id": a.job_id, "reference_id": sos_id(a),
               "since": a.open_too_long_alerted_at,
               "message": "SOS still not closed after 2 hours. The ops head was alerted; review it or close it."}
              for a in db.scalars(select(SosAlert).where(SosAlert.status.in_(LIVE),
                                                         SosAlert.open_too_long_alerted_at.is_not(None))
                                  .order_by(SosAlert.created_at).limit(50))]
    return items


# --- contact reveal (E-105) --------------------------------------------------------------------------------------------

CUSTOMER_REVEAL_ROLES = frozenset({"cs", "io", "dh", "oc"})
PARTNER_REVEAL_ROLES = frozenset({"io", "dh"})


def live_sos(db: Session, job_id: str) -> SosAlert | None:
    return db.scalar(select(SosAlert).where(SosAlert.job_id == job_id, SosAlert.status.in_(LIVE))
                     .order_by(SosAlert.id.desc()).limit(1))


def reveal_problem(db: Session, job: Job, *, party: str, roles: frozenset[str]) -> str | None:
    """None when allowed, else the refusal's reason (for the audit)."""
    sos = live_sos(db, job.id)
    if party == "customer":
        if not roles & CUSTOMER_REVEAL_ROLES:
            return "role_not_allowed"
        return None if sos is not None else "no_live_sos"
    if not roles & PARTNER_REVEAL_ROLES:
        return "role_not_allowed"
    return None if sos is not None or job.status in ACTIVE_FOR_PARTNER_CONTACT else "job_not_active"


def grant_id(grant: ContactRevealGrant) -> str:
    return f"crg-{grant.id}"


def current_grant(db: Session, *, actor: str, job_id: str, party: str, now: datetime) -> ContactRevealGrant | None:
    """H5: the actor's unexpired grant for this job and party, if any (never one past its `expires_at`)."""
    return db.scalar(select(ContactRevealGrant).where(
        ContactRevealGrant.actor == actor, ContactRevealGrant.job_id == job_id, ContactRevealGrant.party == party,
        ContactRevealGrant.expires_at > now).order_by(ContactRevealGrant.id.desc()).limit(1))


def grant_reveal(db: Session, job: Job, *, party: str, actor: str, reason_code: str, now: datetime
                 ) -> tuple[ContactRevealGrant, bool]:
    """H5: (grant, reused). Inside an unexpired grant the same grant is returned, unchanged (never extended); otherwise
    a new grant starts now with this call's reason, for at most 2 hours, ending earlier if its SOS closes. The caller
    has checked the role and the job (`reveal_problem`) on THIS call first."""
    existing = current_grant(db, actor=actor, job_id=job.id, party=party, now=now)
    if existing is not None:
        return existing, True
    sos = live_sos(db, job.id)
    grant = ContactRevealGrant(job_id=job.id, party=party, actor=actor, reason_code=reason_code,
                               sos_id=None if sos is None else sos.id, granted_at=now, expires_at=now + REVEAL_MAX)
    db.add(grant)
    db.flush()
    return grant, False
