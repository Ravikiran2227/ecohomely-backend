"""Instant Cycle 3: extra-work rules (`app/extra_work/models.py`).

Worker: propose on their own job inside `EXTRA_WORK_WINDOW` (idempotent per
worker + key; at most one `proposed` item per job); withdraw while
`proposed`. Customer: approve or decline ONCE (compare-and-set on
`proposed`), only while the job is still inside the window. Nothing here
charges, captures, refunds or changes the job: `charge_status` stays
`not_collected`."""

import hashlib
import json
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.extra_work.models import (
    EXTRA_WORK_WINDOW, ChargeStatus, ExtraWorkActorType, ExtraWorkEvent, ExtraWorkEventType, ExtraWorkItem,
    ExtraWorkStatus,
)
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.notifications.models import NotificationCategory, OwnerType
from app.notifications.service import enqueue, notifications_enabled

CURRENCY = "INR"


def gst_for(amount_minor: int, rate_bps: int) -> int:
    """round_half_up(amount × bps / 10 000), integer arithmetic (as the quote)."""
    return (amount_minor * rate_bps + 5_000) // 10_000


def _fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _event(db: Session, item: ExtraWorkItem, event_type: ExtraWorkEventType, actor_type: ExtraWorkActorType,
           actor_id: str, now: datetime, details: dict[str, Any] | None = None) -> None:
    db.add(ExtraWorkEvent(item_id=item.id, event_type=event_type.value, actor_type=actor_type.value,
                          actor_id=actor_id, details=details, created_at=now))


def _window_conflict(job: Job) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, "Extra work can only be handled on site, before the service is completed.",
                    details={"reason": "job_not_accepting_extra_work", "job_status": job.status,
                             "allowed_statuses": sorted(s.value for s in EXTRA_WORK_WINDOW)})


def _by_key(db: Session, worker_id: str, key: str) -> ExtraWorkItem | None:
    return db.scalar(select(ExtraWorkItem).where(ExtraWorkItem.worker_id == worker_id,
                                                 ExtraWorkItem.idempotency_key == key))


def propose(db: Session, job: Job, worker_id: str, key: str, *, title: str, description: str, amount_minor: int,
            gst_rate_bps: int, now: datetime) -> tuple[ExtraWorkItem, bool]:
    """(item, created). `job` is already ownership-checked. A replay is
    answered first (a retry after the job moved on returns the original)."""
    fingerprint = _fingerprint({"job_id": job.id, "title": title, "description": description,
                                "amount_minor": amount_minor})
    existing = _by_key(db, worker_id, key)
    if existing is not None:
        if existing.request_fingerprint != fingerprint:
            raise ApiError(ErrorCode.CONFLICT, "This idempotency key was used for a different request.",
                           details={"idempotency_key": key})
        return existing, False
    if JobStatus(job.status) not in EXTRA_WORK_WINDOW:
        raise _window_conflict(job)
    pending = db.scalar(select(ExtraWorkItem.id).where(ExtraWorkItem.job_id == job.id,
                                                       ExtraWorkItem.status == ExtraWorkStatus.PROPOSED.value))
    if pending is not None:
        raise ApiError(ErrorCode.CONFLICT, "Wait for the customer to decide on the current proposal.",
                       details={"reason": "extra_work_pending", "item_id": pending})
    gst = gst_for(amount_minor, gst_rate_bps)
    item = ExtraWorkItem(
        id=f"xw-{uuid4().hex}", job_id=job.id, worker_id=worker_id, status=ExtraWorkStatus.PROPOSED.value,
        title=title, description=description, amount_minor=amount_minor, gst_rate_bps=gst_rate_bps, gst_minor=gst,
        total_minor=amount_minor + gst, currency=CURRENCY, charge_status=ChargeStatus.NOT_COLLECTED.value,
        idempotency_key=key, request_fingerprint=fingerprint, created_at=now, updated_at=now)
    try:
        with db.begin_nested():
            db.add(item)
            db.flush()
            _event(db, item, ExtraWorkEventType.PROPOSED, ExtraWorkActorType.WORKER, worker_id, now,
                   {"total_minor": item.total_minor, "job_status": job.status})
            db.flush()
    except IntegrityError:
        winner = _by_key(db, worker_id, key)
        if winner is not None and winner.request_fingerprint == fingerprint:
            return winner, False
        raise ApiError(ErrorCode.CONFLICT, "Wait for the customer to decide on the current proposal.",
                       details={"reason": "extra_work_pending"}) from None
    if notifications_enabled(db) and job.customer_id:
        enqueue(db, recipient_type=OwnerType.CUSTOMER, recipient_id=job.customer_id,
                category=NotificationCategory.EXTRA_WORK_PROPOSED, title="Extra work needs your approval",
                body=f"Your {job.service_category} professional proposed extra work. Review it in the app.",
                now=now, job_id=job.id, data={"item_id": item.id})
    return item, True


def withdraw(db: Session, item: ExtraWorkItem, worker_id: str, now: datetime) -> ExtraWorkItem:
    changed = db.execute(update(ExtraWorkItem).where(
        ExtraWorkItem.id == item.id, ExtraWorkItem.status == ExtraWorkStatus.PROPOSED.value)
        .values(status=ExtraWorkStatus.WITHDRAWN.value, updated_at=now)
        .execution_options(synchronize_session=False)).rowcount  # type: ignore[attr-defined]
    if changed != 1:
        raise ApiError(ErrorCode.CONFLICT, "This proposal has already been decided.",
                       details={"reason": "extra_work_already_decided"})
    db.refresh(item)
    _event(db, item, ExtraWorkEventType.WITHDRAWN, ExtraWorkActorType.WORKER, worker_id, now)
    db.flush()
    return item


def decide(db: Session, job: Job, item: ExtraWorkItem, customer_id: str, approve: bool, reason: str | None,
           now: datetime) -> ExtraWorkItem:
    """The customer's one decision. Never charges anything."""
    if item.status != ExtraWorkStatus.PROPOSED.value:
        raise ApiError(ErrorCode.CONFLICT, "This proposal has already been decided.",
                       details={"reason": "extra_work_already_decided", "status": item.status})
    if JobStatus(job.status) not in EXTRA_WORK_WINDOW:
        raise _window_conflict(job)
    target = ExtraWorkStatus.APPROVED if approve else ExtraWorkStatus.DECLINED
    changed = db.execute(update(ExtraWorkItem).where(
        ExtraWorkItem.id == item.id, ExtraWorkItem.status == ExtraWorkStatus.PROPOSED.value)
        .values(status=target.value, decided_at=now, decision_reason=reason, updated_at=now)
        .execution_options(synchronize_session=False)).rowcount  # type: ignore[attr-defined]
    if changed != 1:
        raise ApiError(ErrorCode.CONFLICT, "This proposal has already been decided.",
                       details={"reason": "extra_work_already_decided"})
    db.refresh(item)
    _event(db, item, ExtraWorkEventType.APPROVED if approve else ExtraWorkEventType.DECLINED,
           ExtraWorkActorType.CUSTOMER, customer_id, now, {"reason": reason} if reason else None)
    if notifications_enabled(db):
        enqueue(db, recipient_type=OwnerType.WORKER, recipient_id=item.worker_id,
                category=NotificationCategory.EXTRA_WORK_DECIDED,
                title="Extra work approved" if approve else "Extra work declined",
                body=("The customer approved the extra work." if approve
                      else "The customer declined the extra work. Continue with the original scope only."),
                now=now, job_id=job.id, data={"item_id": item.id, "decision": target.value})
    db.flush()
    return item


def for_job(db: Session, job_id: str) -> list[ExtraWorkItem]:
    return list(db.scalars(select(ExtraWorkItem).where(ExtraWorkItem.job_id == job_id)
                           .order_by(ExtraWorkItem.created_at, ExtraWorkItem.id)))


def load(db: Session, item_id: str) -> ExtraWorkItem:
    item = db.get(ExtraWorkItem, item_id)
    if item is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Extra work not found.")
    return item


def events_for(db: Session, item_id: str) -> list[ExtraWorkEvent]:
    return list(db.scalars(select(ExtraWorkEvent).where(ExtraWorkEvent.item_id == item_id).order_by(ExtraWorkEvent.id)))


def queue(db: Session, *, status: ExtraWorkStatus | None, job_id: str | None, limit: int,
          offset: int) -> tuple[list[ExtraWorkItem], int]:
    query = select(ExtraWorkItem)
    if status is not None:
        query = query.where(ExtraWorkItem.status == status.value)
    if job_id is not None:
        query = query.where(ExtraWorkItem.job_id == job_id)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(ExtraWorkItem.created_at.desc(), ExtraWorkItem.id.desc()).limit(limit)
                      .offset(offset))
    return list(rows), total


# --- T-M3 (rule C2, contract E-80 to E-82): server-priced lines and the `extra` payment order --------------------------


def _by_batch_key(db: Session, worker_id: str, key: str) -> list[ExtraWorkItem]:
    return list(db.scalars(select(ExtraWorkItem).where(
        ExtraWorkItem.worker_id == worker_id, ExtraWorkItem.idempotency_key.like(f"{key}#%"))
        .order_by(ExtraWorkItem.created_at, ExtraWorkItem.idempotency_key)))


def propose_priced(db: Session, job: Job, worker_id: str, key: str, lines: list[tuple[Any, int, str | None]],
                   gst_rate_bps: int, now: datetime) -> tuple[list[ExtraWorkItem], bool]:
    """(items, created). Every price is set HERE from the priced item list: `lines` are (catalogue item, quantity, note).
    A replay of the same key and request answers the original items; the same key with another request is 409. While any
    item of the job awaits the customer's decision a new proposal is refused (409 `extra_work_pending`)."""
    from app.pricing.extra_items import ITEM_LIST_VERSION

    fingerprint = _fingerprint({"job_id": job.id, "version": ITEM_LIST_VERSION,
                                "lines": [[i.id, q, n] for i, q, n in lines]})
    existing = _by_batch_key(db, worker_id, key)
    if existing:
        if existing[0].request_fingerprint != fingerprint:
            raise ApiError(ErrorCode.CONFLICT, "This idempotency key was used for a different request.",
                           details={"idempotency_key": key})
        return existing, False
    if JobStatus(job.status) not in EXTRA_WORK_WINDOW:
        raise _window_conflict(job)
    pending = db.scalar(select(ExtraWorkItem.id).where(ExtraWorkItem.job_id == job.id,
                                                       ExtraWorkItem.status == ExtraWorkStatus.PROPOSED.value))
    if pending is not None:
        raise ApiError(ErrorCode.CONFLICT, "Wait for the customer to decide on the current proposal.",
                       details={"reason": "extra_work_pending", "item_id": pending})
    items = []
    for index, (catalogue_item, quantity, note) in enumerate(lines):
        amount = catalogue_item.amount_minor * quantity
        gst = gst_for(amount, gst_rate_bps)
        items.append(ExtraWorkItem(
            id=f"xw-{uuid4().hex}", job_id=job.id, worker_id=worker_id, status=ExtraWorkStatus.PROPOSED.value,
            title=catalogue_item.name[:120], description=note or f"{quantity} x {catalogue_item.name} ({catalogue_item.unit})",
            catalogue_item_id=catalogue_item.id, quantity=quantity, unit_amount_minor=catalogue_item.amount_minor,
            amount_minor=amount, gst_rate_bps=gst_rate_bps, gst_minor=gst, total_minor=amount + gst, currency=CURRENCY,
            charge_status=ChargeStatus.NOT_COLLECTED.value, idempotency_key=f"{key}#{index}",
            request_fingerprint=fingerprint, created_at=now, updated_at=now))
    try:
        with db.begin_nested():
            for item in items:
                db.add(item)
            db.flush()
            for item in items:
                _event(db, item, ExtraWorkEventType.PROPOSED, ExtraWorkActorType.WORKER, worker_id, now,
                       {"total_minor": item.total_minor, "job_status": job.status,
                        "catalogue_item_id": item.catalogue_item_id, "quantity": item.quantity,
                        "item_list_version": ITEM_LIST_VERSION})
            db.flush()
    except IntegrityError:
        winner = _by_batch_key(db, worker_id, key)
        if winner and winner[0].request_fingerprint == fingerprint:
            return winner, False
        raise ApiError(ErrorCode.CONFLICT, "This request is already being handled.",
                       details={"reason": "extra_work_pending"}) from None
    if notifications_enabled(db) and job.customer_id:
        enqueue(db, recipient_type=OwnerType.CUSTOMER, recipient_id=job.customer_id,
                category=NotificationCategory.EXTRA_WORK_PROPOSED, title="Extra work needs your approval",
                body=f"Your {job.service_category} professional proposed extra work. Review it in the app.",
                now=now, job_id=job.id, data={"item_ids": [i.id for i in items]})
    return items, True


def open_extra_payment_if_ready(db: Session, job: Job, provider: Any, now: datetime, expiry_minutes: int) -> Any:
    """E-81: once EVERY item of the job has been decided and at least one was approved (and not yet in an order), the
    approved total (amounts + GST) becomes ONE `extra` payment order; its items wait in it (`awaiting_payment`). Declined
    and withdrawn items are never charged. Returns the new payment, or None."""
    from app.payments import service as payments
    from app.payments.models import PaymentKind

    if job.price_currency is None:
        return None
    items = for_job(db, job.id)
    if any(i.status == ExtraWorkStatus.PROPOSED.value for i in items):
        return None
    approved = [i for i in items if i.status == ExtraWorkStatus.APPROVED.value and i.payment_id is None]
    if not approved:
        return None
    total = sum(i.total_minor for i in approved)
    sequence = len(payments.payments_of_kind(db, job.id, PaymentKind.EXTRA)) + 1
    payment = payments.open_payment(db, job, kind=PaymentKind.EXTRA, sequence=sequence, amount_minor=total,
                                    provider=provider, now=now, expiry_minutes=expiry_minutes)
    for item in approved:
        item.payment_id, item.charge_status, item.updated_at = payment.id, ChargeStatus.AWAITING_PAYMENT.value, now
    db.flush()
    return payment


def mark_collected(db: Session, payment_id: str, now: datetime) -> None:
    """The `extra` order was captured: its items are collected (payable work, paid)."""
    db.execute(update(ExtraWorkItem).where(ExtraWorkItem.payment_id == payment_id)
               .values(charge_status=ChargeStatus.COLLECTED.value, updated_at=now)
               .execution_options(synchronize_session=False))


def move_items_to_payment(db: Session, old_payment_id: str, new_payment_id: str, now: datetime) -> None:
    """A re-issued `extra` order carries the same items."""
    db.execute(update(ExtraWorkItem).where(ExtraWorkItem.payment_id == old_payment_id)
               .values(payment_id=new_payment_id, updated_at=now).execution_options(synchronize_session=False))
