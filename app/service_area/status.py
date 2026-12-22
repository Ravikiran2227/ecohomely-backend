"""T-B1: the per-pincode status workflow (NEW / RECONSTRUCTED, OD-P3-8).

Rules, each covered by `tests/test_service_area_status.py`:

 1. Every pincode has a Regular status and an Instant status, independent of
    each other: live / pilot / waitlist / not_served.
 2. A status change is PROPOSED by one person and APPROVED (or rejected) by a
    DIFFERENT person. The proposer never decides their own change; the
    comparison ignores case and surrounding spaces. The status changes only
    when the second person approves, never at proposal.
 3. A reason is required to propose, suspend or reject.
 4. One open change per pincode and product (database-enforced as well).
 5. An approval is refused when the status has changed since the proposal
    (the proposal stays open; it can be rejected or withdrawn).
 6. The proposer may withdraw an open proposal; nobody else can.
 7. Instant promotion is blocked for pincodes flagged
    `instant_promotion_blocked` (owner confirmation pending): any proposal
    to move such a pincode's Instant status out of not_served (pilot, live or
    waitlist) is refused, and so is an approval of one that predates a later
    block. The block is lifted only by a two-person `unblock_instant` change
    that carries a recorded owner confirmation of the pincode
    (`owner_confirmation_ref`, required). A later promotion is its own
    two-person change. Regular is never affected by the block.
 8. EMERGENCY SUSPENSION: one person can suspend a pincode for one product at
    once (status -> not_served, previous status remembered). A second person
    (not the suspender) is expected to confirm within 24 hours. A suspension
    is NEVER restored automatically: after 24 hours without confirmation it
    stays suspended and `escalate_overdue_suspensions` alerts the ops head
    and the super admin (once; recorded in `alert_escalations`, the change
    and the audit trail). A second person may still confirm it late. A
    suspension supersedes any open proposal for the same pincode and product
    (that proposal is withdrawn and audited).
 9. Returning to the previous status is ALWAYS a two-person change: confirm
    the suspension (a second person), then an ordinary proposal and approval
    by two different people (rule 2). Nothing re-activates an area on one
    person's say-so or by timeout.
10. Every seed, proposal, decision, suspension, confirmation, escalation and
    unblock writes an append-only audit row (database triggers).
Callers own the transaction: nothing here commits. Authority to call these
functions (who may propose or approve, by role) belongs to the API layer
(P4 role matrix); this module only enforces the two-person and audit rules
on whatever actor ids it is given."""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.alerts.escalation import AlertNotifier
from app.alerts.models import AlertEscalation
from app.core.errors import ApiError, ErrorCode
from app.service_area.status_models import (
    OPEN_STATES, AreaStatus, AuditEvent, ChangeKind, ChangeState, Product, ServiceAreaAuditEvent,
    ServiceAreaPincode, ServiceAreaStatusChange,
)

logger = logging.getLogger(__name__)

SUSPENSION_CONFIRM_WINDOW = timedelta(hours=24)
ALERT_KIND = "service_area_suspension_unconfirmed"
SYSTEM_ACTOR = "system"
# Statuses in which customers can book (Pilot is capped by daily slots; the cap is a later booking-side rule).
BOOKABLE = (AreaStatus.LIVE, AreaStatus.PILOT)


def _fail(code: ErrorCode, message: str, reason: str) -> ApiError:
    return ApiError(code, message, details={"reason": reason})


def _aware(value: datetime) -> datetime:
    """SQLite returns naive datetimes; every stored time is UTC."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _actor(value: str | None, label: str = "actor") -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise _fail(ErrorCode.VALIDATION, f"The {label} is required.", f"{label}_required")
    return cleaned


def _same_person(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def _reason(value: str | None, label: str = "reason") -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise _fail(ErrorCode.VALIDATION, f"A {label} is required.", f"{label}_required")
    return cleaned


def _product(value: Product | str) -> Product:
    try:
        return Product(value)
    except ValueError:
        raise _fail(ErrorCode.VALIDATION, "Unknown product.", "unknown_product") from None


def _status(value: AreaStatus | str) -> AreaStatus:
    try:
        return AreaStatus(value)
    except ValueError:
        raise _fail(ErrorCode.VALIDATION, "Unknown status.", "unknown_status") from None


def _column(product: Product) -> str:
    return f"{product.value}_status"


def _audit(db: Session, event: AuditEvent, *, pincode: str, actor: str, now: datetime, product: Product | None = None,
           from_status: str | None = None, to_status: str | None = None, change_id: int | None = None,
           reason: str | None = None) -> None:
    db.add(ServiceAreaAuditEvent(event_type=event.value, pincode=pincode, product=product.value if product else None,
                                 from_status=from_status, to_status=to_status, change_id=change_id, actor_id=actor,
                                 reason=reason, created_at=now))
    db.flush()


def _load_pincode(db: Session, pincode: str, *, lock: bool = False) -> ServiceAreaPincode:
    query = select(ServiceAreaPincode).where(ServiceAreaPincode.pincode == pincode)
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Pincode not found in the service-area table.",
                       details={"reason": "pincode_unknown"})
    return row


UNLISTED_ZONE = "unlisted"


def register_unlisted_pincode(db: Session, pincode: str, *, city_id: str, now: datetime) -> ServiceAreaPincode:
    """CR-A7 (handover 10I): a waitlist entry for a VALID pincode that is not in the owner's table is stored as
    `not_served`. The row is created here (this module is the only writer of the table), `not_served` for both products,
    zone `unlisted`, with Instant promotion BLOCKED until the owner confirms it (the conservative default: such a
    pincode can never be promoted by staff alone); audited as `seeded` by `system`. Concurrent calls: the primary key
    keeps one row."""
    from sqlalchemy.exc import IntegrityError

    existing = db.get(ServiceAreaPincode, pincode)
    if existing is not None:
        return existing
    row = ServiceAreaPincode(pincode=pincode, city_id=city_id, zone=UNLISTED_ZONE,
                             regular_status=AreaStatus.NOT_SERVED.value, instant_status=AreaStatus.NOT_SERVED.value,
                             instant_promotion_blocked=True, area_names=[], created_at=now, updated_at=now)
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        winner = db.get(ServiceAreaPincode, pincode)
        if winner is None:
            raise
        return winner
    _audit(db, AuditEvent.SEEDED, pincode=pincode, actor=SYSTEM_ACTOR, now=now, to_status=AreaStatus.NOT_SERVED.value,
           reason="waitlist_unlisted_pincode")
    return row


def add_pincode(db: Session, pincode: str, *, city_id: str, zone: str, area_names: list[str], reason: str,
                actor: str, now: datetime) -> ServiceAreaPincode:
    """Staff list a new pincode. It starts `not_served` for both products: serving it is still the two-person status
    change (`propose_change`). A pincode already stored only because a customer asked for it (zone `unlisted`) gets its
    zone and area names; its Instant promotion block stays and is lifted by the two-person unblock."""
    actor, reason = _actor(actor), _reason(reason)
    row = db.scalar(select(ServiceAreaPincode).where(ServiceAreaPincode.pincode == pincode).with_for_update())
    if row is not None and row.zone != UNLISTED_ZONE:
        raise _fail(ErrorCode.CONFLICT, "This pincode is already in the list.", "pincode_exists")
    if row is None:
        row = ServiceAreaPincode(pincode=pincode, city_id=city_id, zone=zone,
                                 regular_status=AreaStatus.NOT_SERVED.value,
                                 instant_status=AreaStatus.NOT_SERVED.value,
                                 instant_promotion_blocked=False, area_names=area_names, created_at=now, updated_at=now)
        db.add(row)
    else:
        row.zone, row.area_names, row.updated_at = zone, area_names, now
    db.flush()
    _audit(db, AuditEvent.SEEDED, pincode=pincode, actor=actor, now=now, to_status=row.instant_status,
           reason=f"added_by_staff: {reason}")
    return row


def _load_change(db: Session, change_id: int) -> ServiceAreaStatusChange:
    """The change row, locked. F6 (handover 10F): ONE lock order everywhere in this module: the PINCODE row first,
    then the change row. Propose, suspend and unblock lock the pincode first; this (approve, confirm, reject,
    withdraw) now does too, so two requests on the same pincode can never wait on each other in a cycle."""
    pincode = db.scalar(select(ServiceAreaStatusChange.pincode).where(ServiceAreaStatusChange.id == change_id))
    if pincode is not None:
        _load_pincode(db, pincode, lock=True)
    change = db.scalar(select(ServiceAreaStatusChange).where(ServiceAreaStatusChange.id == change_id)
                       .with_for_update().execution_options(populate_existing=True))
    if change is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Status change not found.", details={"reason": "change_unknown"})
    return change


def _open_change(db: Session, pincode: str, product: Product) -> ServiceAreaStatusChange | None:
    return db.scalar(select(ServiceAreaStatusChange).where(
        ServiceAreaStatusChange.pincode == pincode, ServiceAreaStatusChange.product == product.value,
        ServiceAreaStatusChange.state.in_(OPEN_STATES)).with_for_update())


# --- reads ------------------------------------------------------------------------------------------------------


def status_of(db: Session, pincode: str, product: Product | str) -> AreaStatus:
    """The current status; a pincode that is not in the table is not served.
    Read-only."""
    product = _product(product)
    row = db.scalar(select(ServiceAreaPincode).where(ServiceAreaPincode.pincode == pincode))
    return AreaStatus.NOT_SERVED if row is None else AreaStatus(getattr(row, _column(product)))


def is_bookable(db: Session, pincode: str, product: Product | str) -> bool:
    return status_of(db, pincode, product) in BOOKABLE


def audit_trail(db: Session, pincode: str) -> list[ServiceAreaAuditEvent]:
    return list(db.scalars(select(ServiceAreaAuditEvent).where(ServiceAreaAuditEvent.pincode == pincode)
                           .order_by(ServiceAreaAuditEvent.id)))


# --- overdue suspensions: escalate, never auto-restore (rule 8) ------------------------------------------------------


def overdue_suspensions(db: Session, now: datetime) -> list[ServiceAreaStatusChange]:
    """Emergency suspensions still waiting for their second person after the
    24-hour window. They stay suspended; read-only."""
    due = db.scalars(select(ServiceAreaStatusChange).where(
        ServiceAreaStatusChange.state == ChangeState.UNCONFIRMED.value,
        ServiceAreaStatusChange.kind == ChangeKind.EMERGENCY_SUSPENSION.value).order_by(ServiceAreaStatusChange.id))
    return [c for c in due if c.confirm_by is not None and _aware(c.confirm_by) < now]


def escalate_overdue_suspensions(db: Session, notifier: AlertNotifier, recipients: Sequence[str],
                                 now: datetime) -> list[int]:
    """Alerts the ops head and the super admin (`recipients`, chosen by the
    caller) once per overdue suspension, through the existing alert notifier
    (today only the mock; nothing is sent). Records an `alert_escalations`
    row, sets `escalated_at` and writes an audit event. The suspension itself
    is NOT touched. A failed send records nothing, so the next run retries.
    Returns the ids escalated by this call. The caller commits."""
    recipients = [r.strip() for r in recipients if r and r.strip()]
    if not recipients:
        raise ValueError("an overdue-suspension alert needs at least one recipient (ops head and super admin)")
    escalated: list[int] = []
    for change in overdue_suspensions(db, now):
        if change.escalated_at is not None:
            continue
        subject = f"ECOHOMELY alert: unconfirmed emergency suspension of {change.pincode} ({change.product})"
        body = (f"Pincode {change.pincode} was suspended for {change.product} by {change.proposed_by} at "
                f"{_aware(change.proposed_at).isoformat()}: {change.reason}. No second person has confirmed it "
                f"within 24 hours. It stays suspended; confirm it, or confirm and then re-activate it with two people.")
        if not all([notifier.send(r, subject, body) for r in recipients]):
            logger.error("Service area: overdue-suspension alert for change %s failed; will retry.", change.id)
            continue
        key = f"{ALERT_KIND}:{change.id}:{_aware(change.confirm_by).isoformat()}"  # type: ignore[arg-type]
        db.add(AlertEscalation(alert_key=key, kind=ALERT_KIND, recipients=len(recipients), channel=notifier.name,
                               outcome="sent" if notifier.real else "simulated", created_at=now))
        change.escalated_at = now
        db.flush()
        _audit(db, AuditEvent.SUSPENSION_ESCALATED, pincode=change.pincode, product=Product(change.product),
               actor=SYSTEM_ACTOR, now=now, from_status=change.from_status, to_status=change.to_status,
               change_id=change.id, reason=f"no confirmation within 24 hours; alert sent to {len(recipients)} recipient(s)")
        escalated.append(change.id)
    return escalated

# --- proposals (rules 2-5, 7) ----------------------------------------------------------------------------------------


def _refuse_blocked_promotion(row: ServiceAreaPincode, product: Product, target: AreaStatus) -> None:
    if product is Product.INSTANT and row.instant_promotion_blocked and target is not AreaStatus.NOT_SERVED:
        raise _fail(ErrorCode.CONFLICT, "Instant promotion is blocked for this pincode until the owner confirms it.",
                    "instant_promotion_blocked")


def propose_change(db: Session, pincode: str, product: Product | str, to_status: AreaStatus | str, *, reason: str,
                   proposer: str, now: datetime, daily_cap: int | None = None) -> ServiceAreaStatusChange:
    """`daily_cap` (Pilot only, E-34): the Pilot bookings allowed per IST day; applied when the change is approved."""
    proposer, reason = _actor(proposer, "proposer"), _reason(reason)
    product, target = _product(product), _status(to_status)
    if daily_cap is not None:
        if target is not AreaStatus.PILOT:
            raise _fail(ErrorCode.VALIDATION, "A daily cap applies only to a Pilot status.", "daily_cap_only_for_pilot")
        if isinstance(daily_cap, bool) or not isinstance(daily_cap, int) or daily_cap < 1:
            raise _fail(ErrorCode.VALIDATION, "The daily cap must be a positive whole number.", "daily_cap_invalid")
    row = _load_pincode(db, pincode, lock=True)
    current = AreaStatus(getattr(row, _column(product)))
    if target is current:
        raise _fail(ErrorCode.CONFLICT, "The pincode already has this status.", "status_unchanged")
    _refuse_blocked_promotion(row, product, target)
    if _open_change(db, pincode, product) is not None:
        raise _fail(ErrorCode.CONFLICT, "This pincode already has an open change for this product.",
                    "change_already_open")
    change = ServiceAreaStatusChange(
        pincode=pincode, product=product.value, kind=ChangeKind.STATUS_CHANGE.value, state=ChangeState.PENDING.value,
        from_status=current.value, to_status=target.value, reason=reason, proposed_by=proposer, proposed_at=now,
        daily_cap=daily_cap)
    db.add(change)
    db.flush()
    _audit(db, AuditEvent.PROPOSED, pincode=pincode, product=product, actor=proposer, now=now,
           from_status=current.value, to_status=target.value, change_id=change.id, reason=reason)
    return change


def propose_unblock_instant(db: Session, pincode: str, *, owner_confirmation_ref: str, reason: str,
                            proposer: str, now: datetime) -> ServiceAreaStatusChange:
    """Proposes lifting the Instant promotion block. `owner_confirmation_ref`
    records where the owner confirmed this pincode (message, date, document);
    it is required and kept on the change and in the audit trail. The status
    itself does not change; a later promotion is its own two-person change."""
    proposer, reason = _actor(proposer, "proposer"), _reason(reason)
    owner_confirmation_ref = _reason(owner_confirmation_ref, "owner_confirmation_ref")
    row = _load_pincode(db, pincode, lock=True)
    if not row.instant_promotion_blocked:
        raise _fail(ErrorCode.CONFLICT, "This pincode is not blocked from Instant promotion.", "not_blocked")
    if _open_change(db, pincode, Product.INSTANT) is not None:
        raise _fail(ErrorCode.CONFLICT, "This pincode already has an open change for this product.",
                    "change_already_open")
    change = ServiceAreaStatusChange(
        pincode=pincode, product=Product.INSTANT.value, kind=ChangeKind.UNBLOCK_INSTANT.value,
        state=ChangeState.PENDING.value, from_status=row.instant_status, to_status=row.instant_status, reason=reason,
        proposed_by=proposer, proposed_at=now, owner_confirmation_ref=owner_confirmation_ref)
    db.add(change)
    db.flush()
    _audit(db, AuditEvent.PROPOSED, pincode=pincode, product=Product.INSTANT, actor=proposer, now=now,
           from_status=row.instant_status, to_status=row.instant_status, change_id=change.id,
           reason=f"{reason} [owner confirmation: {owner_confirmation_ref}]")
    return change


def propose_reblock_instant(db: Session, pincode: str, *, reason: str, proposer: str,
                            now: datetime) -> ServiceAreaStatusChange:
    """S1-T6 (E-167): proposes setting the Instant promotion block again (the inverse of an unblock). Only while the
    Instant status is `not_served` or `waitlist`: a Pilot or Live pincode needs a status change or an emergency
    suspension first (409 `status_change_required`); a re-block never changes a status by itself."""
    proposer, reason = _actor(proposer, "proposer"), _reason(reason)
    row = _load_pincode(db, pincode, lock=True)
    if row.instant_promotion_blocked:
        raise _fail(ErrorCode.CONFLICT, "This pincode is already blocked from Instant promotion.", "already_blocked")
    if row.instant_status not in (AreaStatus.NOT_SERVED.value, AreaStatus.WAITLIST.value):
        raise _fail(ErrorCode.CONFLICT, "Move the pincode out of Pilot or Live first (status change or suspension).",
                    "status_change_required")
    if _open_change(db, pincode, Product.INSTANT) is not None:
        raise _fail(ErrorCode.CONFLICT, "This pincode already has an open change for this product.",
                    "change_already_open")
    change = ServiceAreaStatusChange(
        pincode=pincode, product=Product.INSTANT.value, kind=ChangeKind.REBLOCK_INSTANT.value,
        state=ChangeState.PENDING.value, from_status=row.instant_status, to_status=row.instant_status, reason=reason,
        proposed_by=proposer, proposed_at=now)
    db.add(change)
    db.flush()
    _audit(db, AuditEvent.PROPOSED, pincode=pincode, product=Product.INSTANT, actor=proposer, now=now,
           from_status=row.instant_status, to_status=row.instant_status, change_id=change.id,
           reason=f"{reason} [re-block Instant promotion]")
    return change


def _pending_for_decision(db: Session, change_id: int, decider: str) -> ServiceAreaStatusChange:
    change = _load_change(db, change_id)
    if change.state != ChangeState.PENDING.value:
        raise _fail(ErrorCode.CONFLICT, "This change is not waiting for a decision.", "change_not_pending")
    if _same_person(change.proposed_by, decider):
        raise _fail(ErrorCode.FORBIDDEN, "A change must be decided by a different person than its proposer.",
                    "same_person")
    return change


def approve_change(db: Session, change_id: int, *, approver: str, now: datetime,
                   note: str | None = None) -> ServiceAreaStatusChange:
    approver = _actor(approver, "approver")
    change = _pending_for_decision(db, change_id, approver)
    product = Product(change.product)
    row = _load_pincode(db, change.pincode, lock=True)
    if change.kind == ChangeKind.UNBLOCK_INSTANT.value:
        row.instant_promotion_blocked = False
        event = AuditEvent.UNBLOCKED
    elif change.kind == ChangeKind.REBLOCK_INSTANT.value:  # S1-T6 E-167 (audited as `approved`; reason says re-block)
        if row.instant_status not in (AreaStatus.NOT_SERVED.value, AreaStatus.WAITLIST.value):
            raise _fail(ErrorCode.CONFLICT, "The status changed after this was proposed; reject or withdraw it.",
                        "status_changed_since_proposal")
        row.instant_promotion_blocked = True
        event = AuditEvent.APPROVED
    else:
        current = getattr(row, _column(product))
        if current != change.from_status:
            raise _fail(ErrorCode.CONFLICT, "The status changed after this was proposed; reject or withdraw it.",
                        "status_changed_since_proposal")
        _refuse_blocked_promotion(row, product, AreaStatus(change.to_status))
        setattr(row, _column(product), change.to_status)
        if change.daily_cap is not None:
            row.pilot_daily_cap = change.daily_cap
        event = AuditEvent.APPROVED
    change.state = ChangeState.APPROVED.value
    change.decided_by, change.decided_at = approver, now
    change.decision_note = (note or "").strip() or None
    db.flush()
    audit_reason = change.decision_note
    if change.owner_confirmation_ref:
        audit_reason = f"[owner confirmation: {change.owner_confirmation_ref}] {audit_reason or ''}".strip()
    _audit(db, event, pincode=change.pincode, product=product, actor=approver, now=now, from_status=change.from_status,
           to_status=change.to_status, change_id=change.id, reason=audit_reason)
    return change


def reject_change(db: Session, change_id: int, *, decider: str, note: str, now: datetime) -> ServiceAreaStatusChange:
    decider, note = _actor(decider, "decider"), _reason(note, "note")
    change = _pending_for_decision(db, change_id, decider)
    change.state = ChangeState.REJECTED.value
    change.decided_by, change.decided_at, change.decision_note = decider, now, note
    db.flush()
    _audit(db, AuditEvent.REJECTED, pincode=change.pincode, product=Product(change.product), actor=decider, now=now,
           from_status=change.from_status, to_status=change.to_status, change_id=change.id, reason=note)
    return change


def withdraw_change(db: Session, change_id: int, *, actor: str, now: datetime) -> ServiceAreaStatusChange:
    actor = _actor(actor)
    change = _load_change(db, change_id)
    if change.state != ChangeState.PENDING.value:
        raise _fail(ErrorCode.CONFLICT, "Only a change that is waiting for a decision can be withdrawn.",
                    "change_not_pending")
    if not _same_person(change.proposed_by, actor):
        raise _fail(ErrorCode.FORBIDDEN, "Only the proposer can withdraw a change.", "not_the_proposer")
    change.state = ChangeState.WITHDRAWN.value
    # The CHECK `decided_by <> proposed_by` is for second-person decisions; a withdrawal records no decider.
    change.decided_at, change.decision_note = now, "withdrawn by the proposer"
    db.flush()
    _audit(db, AuditEvent.WITHDRAWN, pincode=change.pincode, product=Product(change.product), actor=actor, now=now,
           from_status=change.from_status, to_status=change.to_status, change_id=change.id,
           reason=change.decision_note)
    return change


# --- emergency suspension (rules 8-9) -----------------------------------------------------------------------------------


def emergency_suspend(db: Session, pincode: str, product: Product | str, *, reason: str, actor: str,
                      now: datetime) -> ServiceAreaStatusChange:
    actor, reason = _actor(actor), _reason(reason)
    product = _product(product)
    row = _load_pincode(db, pincode, lock=True)
    current = AreaStatus(getattr(row, _column(product)))
    if current is AreaStatus.NOT_SERVED:
        raise _fail(ErrorCode.CONFLICT, "The pincode is already not served for this product.", "already_not_served")
    open_change = _open_change(db, pincode, product)
    if open_change is not None:
        if open_change.state == ChangeState.UNCONFIRMED.value:  # cannot happen while the status is not not_served
            raise _fail(ErrorCode.CONFLICT, "A suspension is already waiting for confirmation.",
                        "suspension_already_open")
        # An emergency supersedes a pending proposal (audited, not silent).
        open_change.state = ChangeState.WITHDRAWN.value
        open_change.decided_at = now
        open_change.decision_note = "superseded by an emergency suspension"
        db.flush()
        _audit(db, AuditEvent.WITHDRAWN, pincode=pincode, product=product, actor=SYSTEM_ACTOR, now=now,
               from_status=open_change.from_status, to_status=open_change.to_status, change_id=open_change.id,
               reason=open_change.decision_note)
    change = ServiceAreaStatusChange(
        pincode=pincode, product=product.value, kind=ChangeKind.EMERGENCY_SUSPENSION.value,
        state=ChangeState.UNCONFIRMED.value, from_status=current.value, to_status=AreaStatus.NOT_SERVED.value,
        reason=reason, proposed_by=actor, proposed_at=now, confirm_by=now + SUSPENSION_CONFIRM_WINDOW)
    db.add(change)
    setattr(row, _column(product), AreaStatus.NOT_SERVED.value)
    db.flush()
    _audit(db, AuditEvent.SUSPENDED, pincode=pincode, product=product, actor=actor, now=now,
           from_status=current.value, to_status=AreaStatus.NOT_SERVED.value, change_id=change.id, reason=reason)
    return change


def confirm_suspension(db: Session, change_id: int, *, confirmer: str, now: datetime,
                       note: str | None = None) -> ServiceAreaStatusChange:
    confirmer = _actor(confirmer, "confirmer")
    change = _load_change(db, change_id)
    if change.kind != ChangeKind.EMERGENCY_SUSPENSION.value:
        raise _fail(ErrorCode.CONFLICT, "This change is not an emergency suspension.", "not_a_suspension")
    if change.state != ChangeState.UNCONFIRMED.value:
        raise _fail(ErrorCode.CONFLICT, "This suspension is not waiting for confirmation.", "change_not_unconfirmed")
    if _same_person(change.proposed_by, confirmer):
        raise _fail(ErrorCode.FORBIDDEN, "A suspension must be confirmed by a different person.", "same_person")
    change.state = ChangeState.CONFIRMED.value
    change.decided_by, change.decided_at = confirmer, now
    change.decision_note = (note or "").strip() or None
    db.flush()
    _audit(db, AuditEvent.SUSPENSION_CONFIRMED, pincode=change.pincode, product=Product(change.product),
           actor=confirmer, now=now, from_status=change.from_status, to_status=change.to_status,
           change_id=change.id, reason=change.decision_note)
    return change
