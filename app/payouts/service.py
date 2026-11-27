"""T2-M4: weekly payout run (E-113), two-person payout batches (E-114..E-116) and the read models (E-111, E-112,
E-117). NEW / RECONSTRUCTED where the contract is silent (decisions T2-27..T2-31).

Week close (Sunday 23:59 IST): per worker, the week's ledger entries plus what earlier weeks carried forward. At or
above the minimum (Rs 100, `PAYOUT_MINIMUM_MINOR`, a test value) the line is `payable`; below it, or while a payout hold
runs (24 hours after a bank or MPIN change), everything carries forward to the next closed week. Weeks close in order.

Batch: FO proposes the payable lines of a closed week (one live batch per week), a FA or SA who is not the proposer
approves or rejects (approval kind `payout_batch`, ids `pb-<n>`), FO records one (mock) transfer reference per line and
the batch and lines become `paid`. Every step is audited (`app.audit`, department D7).

REVIEW_S1 fixes (19 Nov 2026):
- H1: the close takes the ledger lock EXCLUSIVE first (`app.earnings.ledger.lock_ledger`; credits take it shared), and
  links every ledger entry it counts to its payout line (`payout_line_entries`). An earlier entry that is not linked yet
  (it landed in a week that was already closed) is picked up by the next close as carried in, audited
  `payout.late_entries_picked_up`.
- H2: a payout hold exists only through the two-person route: an FO proposes, a DIFFERENT FA approves; both roles are
  checked here as well as by the routes; there is no CLI or other single-call path (`_place_hold` is private).
- H3: a running hold no longer refuses the whole batch. The held partner's line leaves the batch (proposal, approval or
  transfer), becomes `held` and carries forward to the next close; the rest of the batch proceeds. Only when every line
  is held is the step refused (409 `hold_active`)."""

import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.core.errors import ApiError, ErrorCode
from app.earnings.ledger import IST, close_time, lock_ledger, parse_week, utc
from app.earnings.models import EarningEntry
from app.jobs.models import Job
from app.notifications.models import NotificationCategory, RecipientType
from app.notifications.outbound import send
from app.payouts.models import (BatchState, LineState, PayoutBatch, PayoutHold, PayoutHoldProposal, PayoutLine,
                                PayoutLineEntry, PayoutWeekClosure)
from app.workers.models import Worker

APPROVAL_KIND = "payout_batch"
ITEM_PREFIX = "pb-"
DEPARTMENT = "D7"  # Payments & Finance
# Mock bank transfer (contract section 10): FO enters `MOCKTRF-<week>-<n>`; nothing is sent anywhere.
MOCK_REFERENCE = re.compile(r"^MOCKTRF-[A-Za-z0-9-]{1,48}$")


def _iso(value: datetime | None) -> str | None:
    return None if value is None else utc(value).isoformat()


def _conflict(reason: str, message: str, **details: Any) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"reason": reason, **details})


def _invalid(reason: str, message: str, **details: Any) -> ApiError:
    return ApiError(ErrorCode.VALIDATION, message, details={"reason": reason, **details})


def _week_or_422(week: str) -> str:
    try:
        return parse_week(week)
    except ValueError as exc:
        raise _invalid("week_invalid", "The week must look like 2026-W47.") from exc


# --- holds ----------------------------------------------------------------------------------------------------------

def held_workers(db: Session, worker_ids: list[str], at: datetime) -> list[str]:
    if not worker_ids:
        return []
    return sorted(set(db.scalars(select(PayoutHold.worker_id).where(
        PayoutHold.worker_id.in_(worker_ids), PayoutHold.starts_at <= at, PayoutHold.hold_until > at))))


def _place_hold(db: Session, *, worker_id: str, reason: str, now: datetime, hours: int, recorded_by: str) -> PayoutHold:
    """IAM-MPN-003: payouts wait `hours` after a bank or MPIN change. Only `decide_hold` calls this, after a different
    FA approved an FO's proposal (handover 10I, REVIEW_S1 H2); a guard test pins that nothing else does."""
    if db.get(Worker, worker_id) is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No such worker.", details={"reason": "worker_unknown"})
    hold = PayoutHold(worker_id=worker_id, reason=reason.strip(), starts_at=now, hold_until=now + timedelta(hours=hours),
                      recorded_by=recorded_by)
    db.add(hold)
    db.flush()
    record(db, kind="payout.hold_placed", actor=recorded_by, subject=f"worker:{worker_id}", now=now,
           department=DEPARTMENT, reason_code=hold.reason, after={"hold_until": _iso(hold.hold_until)})
    return hold


# --- two-person payout holds (handover 10I: FO proposes, a different FA approves) --------------------------------------

HOLD_PREFIX = "ph-"
HOLD_PROPOSER_ROLE = "fo"  # Finance officer (maker)
HOLD_APPROVER_ROLE = "fa"  # Finance approver (checker); FO+FA in one person is refused at grant time (T2-16)


def _require_role(roles: frozenset[str], role: str, action: str) -> None:
    """H2: the service checks the role too (defence in depth; the routes check it first)."""
    if role not in roles:
        raise ApiError(ErrorCode.FORBIDDEN, f"Only a {role.upper()} may {action} a payout hold.",
                       details={"reason": "role_required"})


def hold_item(row: PayoutHoldProposal, hold: PayoutHold | None = None) -> dict[str, Any]:
    return {"id": f"{HOLD_PREFIX}{row.id}", "kind": "payout_hold", "worker_id": row.worker_id, "reason": row.reason,
            "note": row.note, "status": row.state, "proposed_by": row.proposed_by, "proposed_at": _iso(row.proposed_at),
            "decided_by": row.decided_by, "decided_at": _iso(row.decided_at), "decision_reason": row.decision_reason,
            "hold_until": None if hold is None else _iso(hold.hold_until)}


def get_hold_proposal(db: Session, ref: str, *, lock: bool = False) -> PayoutHoldProposal:
    number = ref[len(HOLD_PREFIX):] if ref.startswith(HOLD_PREFIX) else ""
    row = None
    if number.isdigit():
        query = select(PayoutHoldProposal).where(PayoutHoldProposal.id == int(number))
        row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No such hold proposal.", details={"reason": "hold_unknown"})
    return row


def propose_hold(db: Session, *, worker_id: str, reason: str, note: str | None, actor: str, roles: frozenset[str],
                 now: datetime) -> PayoutHoldProposal:
    _require_role(roles, HOLD_PROPOSER_ROLE, "propose")
    if db.get(Worker, worker_id) is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No such worker.", details={"reason": "worker_unknown"})
    if db.scalar(select(PayoutHoldProposal.id).where(PayoutHoldProposal.worker_id == worker_id,
                                                     PayoutHoldProposal.state == "pending")) is not None:
        raise _conflict("hold_pending", "A hold proposal for this partner is already pending.")
    row = PayoutHoldProposal(worker_id=worker_id, reason=reason, note=note, proposed_by=actor, proposed_at=now,
                             state="pending")
    db.add(row)
    db.flush()
    record(db, kind="payout.hold_proposed", actor=actor, roles=roles, subject=f"worker:{worker_id}", now=now,
           department=DEPARTMENT, reason_code=reason, after={"proposal": f"{HOLD_PREFIX}{row.id}"})
    return row


def decide_hold(db: Session, *, ref: str, approve: bool, reason_code: str | None, actor: str, roles: frozenset[str],
                now: datetime, hours: int) -> tuple[PayoutHoldProposal, PayoutHold | None]:
    _require_role(roles, HOLD_APPROVER_ROLE, "decide")
    row = get_hold_proposal(db, ref, lock=True)
    if row.state != "pending":
        raise _conflict("already_decided", "This hold proposal is already decided.")
    if row.proposed_by == actor:
        raise _conflict("separation_of_duties", "A different person must decide a hold proposal.")
    if not approve and not reason_code:
        raise ApiError(ErrorCode.VALIDATION, "A reason is required to reject.", details={"reason": "note_required"})
    hold = _place_hold(db, worker_id=row.worker_id, reason=row.reason, now=now, hours=hours,
                      recorded_by=actor) if approve else None
    row.state = "approved" if approve else "rejected"
    row.decided_by, row.decided_at, row.decision_reason = actor, now, reason_code
    row.hold_id = None if hold is None else hold.id
    db.flush()
    record(db, kind="payout.hold_decided", actor=actor, roles=roles, subject=f"worker:{row.worker_id}", now=now,
           department=DEPARTMENT, reason_code=reason_code,
           after={"proposal": f"{HOLD_PREFIX}{row.id}", "decision": row.state})
    return row, hold


def hold_source(proposed_by: str) -> str:
    """E-168a: `system:kyc` / `system:mpin` for an automated proposal, else `staff`."""
    return proposed_by if proposed_by in ("system:kyc", "system:mpin") else "staff"


def hold_detail(db: Session, ref: str) -> dict[str, Any]:
    """E-168a (PROPOSED R1, built by T2): one hold proposal with its source and, once approved, `hold_until`."""
    row = get_hold_proposal(db, ref)
    hold = db.get(PayoutHold, row.hold_id) if row.hold_id is not None else None
    return {**hold_item(row, hold), "source": hold_source(row.proposed_by)}


def list_hold_proposals(db: Session, *, state: str | None, limit: int, offset: int) -> dict[str, Any]:
    query = select(PayoutHoldProposal)
    if state is not None:
        query = query.where(PayoutHoldProposal.state == state)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(PayoutHoldProposal.id.desc()).limit(limit).offset(offset)).all()
    holds = {h.id: h for h in db.scalars(select(PayoutHold).where(
        PayoutHold.id.in_({r.hold_id for r in rows if r.hold_id is not None})))}
    return {"items": [hold_item(r, holds.get(r.hold_id) if r.hold_id else None) for r in rows], "limit": limit,
            "offset": offset, "total": total, "has_more": offset + limit < total}

# --- week close (E-113) ---------------------------------------------------------------------------------------------

def _closed(db: Session, week: str) -> bool:
    return db.get(PayoutWeekClosure, week) is not None


def open_weeks_with_entries(db: Session) -> list[str]:
    closed = select(PayoutWeekClosure.week)
    return list(db.scalars(select(EarningEntry.week).where(~EarningEntry.week.in_(closed)).distinct()
                           .order_by(EarningEntry.week)))


def close_week(db: Session, *, week: str, now: datetime, minimum_minor: int, closed_by: str) -> dict[str, Any]:
    week = _week_or_422(week)
    if utc(now) < close_time(week):
        raise _conflict("week_not_ended", "The week closes on Sunday 23:59 IST.", closes_at=_iso(close_time(week)))
    lock_ledger(db.connection(), exclusive=True)  # H1: every credit in flight commits first; then no new credit runs
    if _closed(db, week):
        raise _conflict("week_closed", "This week is already closed.")
    earlier = [w for w in open_weeks_with_entries(db) if w < week]
    if earlier:
        raise _conflict("earlier_week_open", "Close the earlier weeks first.", weeks=earlier)

    db.add(PayoutWeekClosure(week=week, closed_at=now, closed_by=closed_by, minimum_minor=minimum_minor))
    db.flush()
    # H1: every entry of this week, plus every earlier entry no close has counted yet (it landed in a closed week).
    counted = select(PayoutLineEntry.entry_id)
    unlinked = list(db.scalars(select(EarningEntry).where(EarningEntry.week <= week, ~EarningEntry.id.in_(counted))
                               .order_by(EarningEntry.id)))
    earned: dict[str, int] = {}
    late: dict[str, int] = {}
    for entry in unlinked:
        bucket = earned if entry.week == week else late
        bucket[entry.worker_id] = bucket.get(entry.worker_id, 0) + entry.fee_minor
    carried_lines = db.scalars(select(PayoutLine).where(
        PayoutLine.state.in_([LineState.CARRIED.value, LineState.HELD.value]), PayoutLine.carried_to_week.is_(None),
        PayoutLine.week < week).with_for_update()).all()
    carried: dict[str, int] = dict(late)  # a late entry is carried in, like an amount an earlier week carried forward
    for line in carried_lines:
        carried[line.worker_id] = carried.get(line.worker_id, 0) + line.carry_forward_minor
        line.carried_to_week = week
    workers = sorted(set(earned) | set(carried))
    held = set(held_workers(db, workers, now))
    summary = {"payable": 0, "carried": 0, "held": 0, "payable_minor": 0}
    new_lines: dict[str, PayoutLine] = {}
    for worker_id in workers:
        week_earned, carried_in = int(earned.get(worker_id, 0)), carried.get(worker_id, 0)
        total = week_earned + carried_in
        if worker_id in held:
            state, amount = LineState.HELD, 0
        elif total >= max(minimum_minor, 1):
            state, amount = LineState.PAYABLE, total
        else:
            state, amount = LineState.CARRIED, 0
        new_lines[worker_id] = PayoutLine(week=week, worker_id=worker_id, earned_minor=week_earned,
                                          carried_in_minor=carried_in, amount_minor=amount,
                                          carry_forward_minor=total - amount, state=state.value)
        db.add(new_lines[worker_id])
        summary[state.value] += 1
        summary["payable_minor"] += amount
    db.flush()
    for entry in unlinked:  # each entry is counted once (primary key), in the line of the week that paid it
        db.add(PayoutLineEntry(entry_id=entry.id, line_id=new_lines[entry.worker_id].id, late=entry.week != week))
    db.flush()
    late_entries = [entry for entry in unlinked if entry.week != week]
    result = {"week": week, "closed_at": _iso(now), "minimum_minor": minimum_minor, "workers": len(workers), **summary,
              "late_entries": len(late_entries), "late_minor": sum(late.values())}
    if late_entries:
        record(db, kind="payout.late_entries_picked_up", actor=closed_by, subject=f"week:{week}", now=now,
               department=DEPARTMENT, after={"entries": [f"le-{e.id}" for e in late_entries],
                                             "from_weeks": sorted({e.week for e in late_entries}),
                                             "amount_minor": sum(late.values())})
    record(db, kind="payout.week_closed", actor=closed_by, subject=f"week:{week}", now=now, department=DEPARTMENT,
           after=result)
    return result


def close_ended_weeks(db: Session, *, now: datetime, minimum_minor: int, closed_by: str) -> list[dict[str, Any]]:
    """The scheduler / CLI default: every week that has entries and has ended, oldest first."""
    return [close_week(db, week=week, now=now, minimum_minor=minimum_minor, closed_by=closed_by)
            for week in open_weeks_with_entries(db) if utc(now) >= close_time(week)]


def list_weeks(db: Session, *, now: datetime, limit: int, offset: int) -> dict[str, Any]:
    """CR-B31 (staff read of the payout weeks): every closed week and every open week with ledger entries, newest
    first; `ended` says whether Sunday 23:59 IST has passed on the server clock (the dev test clock when enabled)."""
    closures = {c.week: c for c in db.scalars(select(PayoutWeekClosure))}
    weeks = sorted(set(closures) | set(open_weeks_with_entries(db)), reverse=True)
    page = weeks[offset:offset + limit]
    batches: dict[str, PayoutBatch] = {}
    for batch in db.scalars(select(PayoutBatch).where(PayoutBatch.week.in_(page)).order_by(PayoutBatch.id)):
        batches[batch.week] = batch  # the latest batch of the week
    items = []
    for week in page:
        closure, batch = closures.get(week), batches.get(week)
        items.append({"week": week, "status": "closed" if closure else "open", "closes_at": _iso(close_time(week)),
                      "ended": utc(now) >= close_time(week), "closed_at": _iso(closure.closed_at) if closure else None,
                      "closed_by": closure.closed_by if closure else None,
                      "minimum_minor": closure.minimum_minor if closure else None,
                      "batch": None if batch is None else {"id": item_id(batch), "status": batch.state}})
    return {"items": items, "limit": limit, "offset": offset, "total": len(weeks),
            "has_more": offset + limit < len(weeks)}


# --- batches (E-114..E-116) -----------------------------------------------------------------------------------------

def item_id(batch: PayoutBatch) -> str:
    return f"{ITEM_PREFIX}{batch.id}"


def parse_item_id(value: str) -> int:
    if value.startswith(ITEM_PREFIX) and value[len(ITEM_PREFIX):].isdigit():
        return int(value[len(ITEM_PREFIX):])
    raise ApiError(ErrorCode.NOT_FOUND, "Payout batch not found.", details={"reason": "batch_unknown"})


def _lines_of(db: Session, batch: PayoutBatch) -> list[PayoutLine]:
    return list(db.scalars(select(PayoutLine).where(PayoutLine.batch_id == batch.id).order_by(PayoutLine.worker_id)))


def batch_item(db: Session, batch: PayoutBatch) -> dict[str, Any]:
    """The E-120 approval item shape plus the batch lines. 05 stores no bank details (only the KYC document), so a line
    carries none; CR-T2-11."""
    lines = _lines_of(db, batch)
    names = dict(db.execute(select(Worker.id, Worker.name).where(
        Worker.id.in_([line.worker_id for line in lines]))).tuples().all()) if lines else {}
    return {"id": item_id(batch), "kind": APPROVAL_KIND, "subject": f"week:{batch.week}", "week": batch.week,
            "proposed_by": batch.proposed_by, "proposed_at": _iso(batch.proposed_at), "amount_minor": batch.total_minor,
            "currency": "INR", "reason_code": batch.reason_code, "status": batch.state, "line_count": batch.line_count,
            "decided_by": batch.decided_by, "decided_at": _iso(batch.decided_at), "decision_note": batch.decision_note,
            "paid_by": batch.paid_by, "paid_at": _iso(batch.paid_at),
            "lines": [{"worker_id": line.worker_id, "worker_name": names.get(line.worker_id),
                       "amount_minor": line.amount_minor, "state": line.state,
                       "transfer_reference": line.transfer_reference, "paid_at": _iso(line.paid_at)} for line in lines]}


def _audit(db: Session, kind: str, actor: str, roles: frozenset[str], batch: PayoutBatch, now: datetime, *,
           reason: str | None = None, before: dict[str, Any] | None = None) -> None:
    record(db, kind=kind, actor=actor, roles=roles, subject=item_id(batch), now=now, department=DEPARTMENT,
           reason_code=reason, before=before,
           after={"status": batch.state, "week": batch.week, "amount_minor": batch.total_minor,
                  "line_count": batch.line_count})


def _all_held(held: list[str]) -> ApiError:
    return _conflict("hold_active", "A payout hold is running for every partner in this batch.", worker_ids=held)


def _hold_back(db: Session, lines: list[PayoutLine], held: list[str], *, batch: PayoutBatch | None, actor: str,
               roles: frozenset[str], now: datetime) -> list[PayoutLine]:
    """H3: the lines of held partners leave the batch and carry forward whole (state `held`, picked up by the next
    close); returns the lines that stay. The batch total and line count follow. Audited per line."""
    if not held:
        return lines
    keep = [line for line in lines if line.worker_id not in held]
    for line in lines:
        if line.worker_id not in held:
            continue
        amount = line.amount_minor
        line.state, line.carry_forward_minor, line.amount_minor = LineState.HELD.value, amount, 0
        line.batch_id, line.carried_to_week = None, None
        if batch is not None:
            batch.total_minor -= amount
            batch.line_count -= 1
        record(db, kind="payout.line_held", actor=actor, roles=roles, subject=f"worker:{line.worker_id}", now=now,
               department=DEPARTMENT, reason_code="hold_active",
               after={"week": line.week, "batch": None if batch is None else item_id(batch),
                      "carried_forward_minor": amount})
    db.flush()
    return keep


def propose_batch(db: Session, *, week: str, actor: str, roles: frozenset[str], reason_code: str | None,
                  now: datetime) -> PayoutBatch:
    week = _week_or_422(week)
    if not _closed(db, week):
        raise _conflict("week_not_closed", "The week is not closed yet.")
    if db.scalar(select(PayoutBatch.id).where(PayoutBatch.week == week,
                                              PayoutBatch.state != BatchState.REJECTED.value)) is not None:
        raise _conflict("batch_exists", "This week already has a payout batch.")
    lines = list(db.scalars(select(PayoutLine).where(
        PayoutLine.week == week, PayoutLine.state == LineState.PAYABLE.value, PayoutLine.batch_id.is_(None))
        .order_by(PayoutLine.worker_id).with_for_update()))
    if not lines:
        raise _conflict("nothing_payable", "Nothing is payable for this week.")
    held = held_workers(db, [line.worker_id for line in lines], now)
    if len(held) == len(lines):
        raise _all_held(held)
    lines = _hold_back(db, lines, held, batch=None, actor=actor, roles=roles, now=now)
    batch = PayoutBatch(week=week, state=BatchState.PENDING.value, total_minor=sum(l.amount_minor for l in lines),
                        line_count=len(lines), proposed_by=actor, proposed_at=now, reason_code=reason_code)
    db.add(batch)
    db.flush()
    for line in lines:
        line.batch_id = batch.id
    db.flush()
    _audit(db, "payout_batch.proposed", actor, roles, batch, now, reason=reason_code)
    return batch


def get_batch(db: Session, item: str, *, lock: bool = False) -> PayoutBatch:
    query = select(PayoutBatch).where(PayoutBatch.id == parse_item_id(item))
    batch = db.scalar(query.with_for_update() if lock else query)
    if batch is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Payout batch not found.", details={"reason": "batch_unknown"})
    return batch


def _locked(db: Session, item: str) -> PayoutBatch:
    return get_batch(db, item, lock=True)


def decide_batch(db: Session, *, item: str, actor: str, roles: frozenset[str], approve: bool,
                 reason_code: str | None, now: datetime) -> PayoutBatch:
    batch = _locked(db, item)
    if batch.state != BatchState.PENDING.value:
        raise _conflict("already_decided", "This payout batch was already decided.")
    if actor == batch.proposed_by:
        raise _conflict("separation_of_duties", "The proposer cannot decide their own payout batch.")
    if not approve and not reason_code:
        raise _invalid("note_required", "A rejection needs a reason_code.")
    lines = _lines_of(db, batch)
    before: dict[str, Any] = {"status": batch.state}
    if approve:
        if len(lines) != batch.line_count or any(l.state != LineState.PAYABLE.value for l in lines):
            raise _conflict("state_changed", "The batch lines changed since the proposal.")
        held = held_workers(db, [line.worker_id for line in lines], now)
        if len(held) == len(lines):
            raise _all_held(held)
        if held:  # H3: the approver approves the rest; the before/after amounts are in the audit
            before.update(amount_minor=batch.total_minor, line_count=batch.line_count, held=held)
        lines = _hold_back(db, lines, held, batch=batch, actor=actor, roles=roles, now=now)
    batch.state = (BatchState.APPROVED if approve else BatchState.REJECTED).value
    batch.decided_by, batch.decided_at, batch.decision_note = actor, now, reason_code
    if not approve:
        for line in lines:  # the payable lines can go into a new proposal
            line.batch_id = None
    db.flush()
    _audit(db, "approval.decided", actor, roles, batch, now, reason=reason_code, before=before)
    _audit(db, f"payout_batch.{batch.state}", actor, roles, batch, now, reason=reason_code)
    return batch


def record_transfers(db: Session, *, item: str, transfers: list[tuple[str, str]], actor: str, roles: frozenset[str],
                     now: datetime) -> PayoutBatch:
    """E-116: one mock transfer reference per batch line (manual bank transfer; nothing is sent)."""
    batch = _locked(db, item)
    if batch.state == BatchState.PAID.value:
        raise _conflict("already_paid", "This payout batch is already paid.")
    if batch.state != BatchState.APPROVED.value:
        raise _conflict("batch_not_approved", "The payout batch needs a second person's approval first.")
    lines = {line.worker_id: line for line in _lines_of(db, batch)}
    given = [worker_id for worker_id, _ in transfers]
    held = held_workers(db, list(lines), now)
    if set(given) & set(held):  # H3: never pay a held partner; the FO leaves their line out (it carries forward)
        raise _conflict("hold_active", "A payout hold is running for some partners: leave their lines out.",
                        worker_ids=sorted(set(given) & set(held)))
    expected = set(lines) - set(held)
    if len(given) != len(set(given)) or set(given) != expected:
        raise _invalid("lines_mismatch", "Give exactly one transfer per batch line (lines of held partners excluded).",
                       missing=sorted(expected - set(given)), unknown=sorted(set(given) - set(lines)))
    references = [reference for _, reference in transfers]
    bad = [reference for reference in references if not MOCK_REFERENCE.match(reference)]
    if bad or len(set(references)) != len(references):
        raise _invalid("reference_invalid", "Each transfer reference must be a distinct MOCKTRF-... reference.")
    _hold_back(db, list(lines.values()), held, batch=batch, actor=actor, roles=roles, now=now)
    for worker_id, reference in transfers:
        line = lines[worker_id]
        line.state, line.transfer_reference, line.paid_at = LineState.PAID.value, reference, now
    before = {"status": batch.state}
    batch.state, batch.paid_by, batch.paid_at = BatchState.PAID.value, actor, now
    db.flush()
    _audit(db, "payout_batch.paid", actor, roles, batch, now, before=before)
    for worker_id in sorted(given):  # contract E-116 event: push `payout_paid` to the PAID partners (outbox, same
        # transaction; no amount). A held partner (H3) is not told "sent".
        send(db, recipient_type=RecipientType.WORKER, recipient_id=worker_id, category=NotificationCategory.PAYOUT_PAID,
             title="Weekly payout sent", body="Your weekly payout has been sent to your bank account.", now=now,
             data={"week": batch.week})
    return batch


def list_batches(db: Session, *, week: str | None, state: BatchState | None, limit: int,
                 offset: int) -> dict[str, Any]:
    query = select(PayoutBatch)
    if week:
        query = query.where(PayoutBatch.week == _week_or_422(week))
    if state:
        query = query.where(PayoutBatch.state == state.value)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = db.scalars(query.order_by(PayoutBatch.id.desc()).limit(limit).offset(offset)).all()
    return {"items": [batch_item(db, b) for b in page], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


# --- read models (E-111, E-112, E-117) ------------------------------------------------------------------------------

def _entry(entry: EarningEntry) -> dict[str, Any]:
    return {"id": f"le-{entry.id}", "worker_id": entry.worker_id, "job_id": entry.job_id, "kind": entry.kind,
            "fee_minor": entry.fee_minor, "currency": entry.currency, "fee_table_version": entry.fee_table_version,
            "fee_status": entry.fee_status, "model": entry.model, "service_category": entry.service_category,
            "package_id": entry.package_id, "week": entry.week, "earned_at": _iso(entry.earned_at)}


def worker_week(db: Session, *, worker_id: str, week: str) -> dict[str, Any]:
    week = _week_or_422(week)
    entries = db.scalars(select(EarningEntry).where(EarningEntry.worker_id == worker_id, EarningEntry.week == week)
                         .order_by(EarningEntry.earned_at, EarningEntry.id)).all()
    line = db.scalar(select(PayoutLine).where(PayoutLine.worker_id == worker_id, PayoutLine.week == week))
    status = "open" if not _closed(db, week) else ("paid" if line is not None and line.state == "paid" else "closed")
    # CR-A9d: the package name the partner saw on the job (read from the job, not stored in the ledger).
    names = dict(db.execute(select(Job.id, Job.package_name).where(Job.id.in_({e.job_id for e in entries}))).tuples().all())
    return {"week": week, "entries": [{**{k: v for k, v in _entry(e).items() if k != "worker_id"},
                                       "package_name": names.get(e.job_id)} for e in entries],
            "total_minor": sum(e.fee_minor for e in entries), "currency": "INR", "status": status,
            "carried_in_minor": 0 if line is None else line.carried_in_minor,
            "payable_minor": 0 if line is None else line.amount_minor,
            "carry_forward_minor": 0 if line is None else line.carry_forward_minor,
            "fee_status": "provisional" if any(e.fee_status == "provisional" for e in entries) else "final"}


def _line_status(line: PayoutLine, batch_state: str | None) -> str:
    if line.state != LineState.PAYABLE.value:
        return line.state
    return {None: "payable", "pending": "in_approval", "approved": "approved"}.get(batch_state, "payable")


def worker_payouts(db: Session, *, worker_id: str, limit: int, offset: int) -> dict[str, Any]:
    rows = db.execute(select(PayoutLine, PayoutBatch.state).outerjoin(PayoutBatch, PayoutLine.batch_id == PayoutBatch.id)
                      .where(PayoutLine.worker_id == worker_id).order_by(PayoutLine.week.desc())
                      .limit(limit).offset(offset)).all()
    total = db.scalar(select(func.count()).select_from(PayoutLine).where(PayoutLine.worker_id == worker_id)) or 0
    return {"items": [{"week": line.week, "amount_minor": line.amount_minor,
                       "carry_forward_minor": line.carry_forward_minor, "currency": "INR",
                       "status": _line_status(line, state),
                       "paid_on": None if line.paid_at is None else utc(line.paid_at).astimezone(IST).date().isoformat(),
                       "reference_last4": None if not line.transfer_reference else line.transfer_reference[-4:]}
                      for line, state in rows],
            "limit": limit, "offset": offset, "total": total, "has_more": offset + limit < total}


def ledger(db: Session, *, worker_id: str | None, week: str | None, limit: int, offset: int) -> dict[str, Any]:
    query = select(EarningEntry)
    if worker_id:
        query = query.where(EarningEntry.worker_id == worker_id)
    if week:
        query = query.where(EarningEntry.week == _week_or_422(week))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    total_minor = db.scalar(select(func.coalesce(func.sum(query.subquery().c.fee_minor), 0))) or 0
    page = db.scalars(query.order_by(EarningEntry.id.desc()).limit(limit).offset(offset)).all()
    # CR-B-S2-5 (Session T): `Ravi K.` form, the masked partner name for the console.
    names = dict(db.execute(select(Worker.id, Worker.name).where(
        Worker.id.in_({e.worker_id for e in page}))).tuples().all()) if page else {}

    def _masked(wid: str) -> str | None:
        parts = (names.get(wid) or "").split()
        return (parts[0] + (f" {parts[-1][0]}." if len(parts) > 1 else "")) if parts else None
    return {"items": [{**_entry(e), "name_masked": _masked(e.worker_id)} for e in page], "total_minor": int(total_minor), "currency": "INR", "limit": limit,
            "offset": offset, "total": total, "has_more": offset + limit < total}
