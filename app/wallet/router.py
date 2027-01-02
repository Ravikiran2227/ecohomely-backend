"""Tips and withdrawals (INSTANT_WALLET_ENABLED; every route is absent - 404 - while off).
Customer: POST /customer/jobs/{id}/tip · POST /customer/jobs/{id}/tip/verify
Partner:  GET /worker/wallet · PUT /worker/bank-account · POST /worker/withdrawals
Finance:  GET /operations/withdrawals · POST /operations/withdrawals/{id}/bank-details | /approve | /reject | /paid
Money leaves only by a manual bank transfer: FA approves, a DIFFERENT finance person records the transfer."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers import service as customers
from app.customers.identity import CurrentCustomer
from app.earnings.ledger import week_of
from app.earnings.models import EarningEntry
from app.jobs.enums import JobStatus
from app.staff.models import StaffRole as R
from app.wallet.models import BankAccount, JobTip, Withdrawal
from app.workers.dependencies import CurrentWorkerRecord, DbSession
from app.workers.models import Worker

customer_router = APIRouter(prefix="/customer", tags=["wallet"])
worker_router = APIRouter(prefix="/worker", tags=["wallet"])
staff_router = APIRouter(prefix="/operations/withdrawals", tags=["wallet"])

Reader = Annotated[StaffActor, Depends(require_staff_role(R.FO, R.FA, R.SA, R.AU))]
Officer = Annotated[StaffActor, Depends(require_staff_role(R.FO, R.FA, R.SA))]
Approver = Annotated[StaffActor, Depends(require_staff_role(R.FA, R.SA))]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TipBody(Strict):
    amount_minor: Annotated[int, Field(strict=True, ge=1)]


class TipVerify(Strict):
    order_id: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    payment_id: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    signature: Annotated[str, StringConstraints(min_length=1, max_length=256)]


class BankBody(Strict):
    holder_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]
    account_number: Annotated[str, StringConstraints(pattern=r"^\d{9,18}$")]
    ifsc: Annotated[str, StringConstraints(to_upper=True, pattern=r"^[A-Za-z]{4}0[A-Za-z0-9]{6}$")]


class AmountBody(Strict):
    amount_minor: Annotated[int, Field(strict=True, ge=1)]


class ReasonBody(Strict):
    reason: Text


class PaidBody(Strict):
    bank_reference: Text


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _refuse(message: str, reason: str) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"reason": reason})


def _cipher(request: Request) -> Fernet:
    key = request.app.state.settings.wallet_bank_key
    if key is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "Bank details cannot be saved yet.")
    return Fernet(key.get_secret_value().encode())


def _view(row: Withdrawal) -> dict[str, Any]:
    return {"id": row.id, "worker_id": row.worker_id, "amount_minor": row.amount_minor, "status": row.status,
            "holder_name": row.holder_name, "ifsc": row.ifsc, "account_last4": row.last4,
            "requested_at": _iso(row.requested_at), "decided_at": _iso(row.decided_at),
            "bank_reference": row.bank_reference, "reason": row.reason}


def _total(db: Session, column: Any, *where: Any) -> int:
    # int(): PostgreSQL sums a BigInteger column as Decimal, which would reach the apps as text, not a number.
    return int(db.scalar(select(func.coalesce(func.sum(column), 0)).where(*where)) or 0)


def balance(db: Session, worker_id: str) -> dict[str, int]:
    earned = _total(db, EarningEntry.fee_minor, EarningEntry.worker_id == worker_id)
    tips = _total(db, JobTip.amount_minor, JobTip.worker_id == worker_id, JobTip.status == "captured")
    paid = _total(db, Withdrawal.amount_minor, Withdrawal.worker_id == worker_id, Withdrawal.status == "paid")
    held = _total(db, Withdrawal.amount_minor, Withdrawal.worker_id == worker_id,
                  Withdrawal.status.in_(("requested", "approved")))
    return {"earned_minor": earned, "tips_minor": tips, "paid_minor": paid, "pending_minor": held,
            "available_minor": earned + tips - paid - held}


# --- Tips ----------------------------------------------------------------------------------------------------------


@customer_router.post("/jobs/{job_id}/tip")
def create_tip(job_id: str, body: TipBody, request: Request, customer: CurrentCustomer, db: DbSession,
               now: Now) -> dict[str, Any]:
    job = customers.owned_job(db, customer.id, job_id)
    settings, provider = request.app.state.settings, request.app.state.payment_provider
    if provider is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "Payments are not available.")
    if job.status != JobStatus.COMPLETED or job.assigned_worker_id is None:
        raise _refuse("You can tip once the job is completed.", "not_completed")
    if not settings.tip_min_minor <= body.amount_minor <= settings.tip_max_minor:
        raise ApiError(ErrorCode.VALIDATION, "The tip amount is out of range.",
                       details={"min_minor": settings.tip_min_minor, "max_minor": settings.tip_max_minor})
    if db.scalar(select(JobTip.id).where(JobTip.job_id == job.id, JobTip.status == "captured")):
        raise _refuse("You have already tipped for this job.", "already_tipped")
    tip_id = f"tip-{uuid4().hex}"
    order = provider.create_order(body.amount_minor, "INR", tip_id, {"job_id": job.id, "kind": "tip"})
    db.add(JobTip(id=tip_id, job_id=job.id, worker_id=job.assigned_worker_id, amount_minor=body.amount_minor,
                  status="created", provider_order_id=order.id, created_at=now))
    db.commit()
    return {"tip_id": tip_id, "checkout": {"provider": provider.name, "key_id": provider.key_id,
                                           "order_id": order.id, "amount_minor": body.amount_minor, "currency": "INR"}}


@customer_router.post("/jobs/{job_id}/tip/verify")
def verify_tip(job_id: str, body: TipVerify, request: Request, customer: CurrentCustomer,
               db: DbSession) -> dict[str, Any]:
    job = customers.owned_job(db, customer.id, job_id)
    provider = request.app.state.payment_provider
    tip = db.scalar(select(JobTip).where(JobTip.job_id == job.id, JobTip.provider_order_id == body.order_id)
                    .with_for_update())
    if tip is None or provider is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Tip not found.")
    if tip.status != "captured":
        if not provider.verify_payment_signature(body.order_id, body.payment_id, body.signature):
            raise _refuse("The payment could not be verified.", "signature_invalid")
        if provider.fetch_payment(body.payment_id).status != "captured":
            raise _refuse("The payment was not completed.", "not_captured")
        if db.scalar(select(JobTip.id).where(JobTip.job_id == job.id, JobTip.status == "captured")):
            raise _refuse("You have already tipped for this job.", "already_tipped")
        tip.status, tip.provider_payment_id = "captured", body.payment_id
        db.commit()
    return {"tip_id": tip.id, "status": tip.status, "amount_minor": tip.amount_minor}


# --- Partner -------------------------------------------------------------------------------------------------------


@worker_router.get("/wallet")
def wallet(worker: CurrentWorkerRecord, request: Request, db: DbSession, now: Now) -> dict[str, Any]:
    bank = db.get(BankAccount, worker.id)
    rows = db.scalars(select(Withdrawal).where(Withdrawal.worker_id == worker.id)
                      .order_by(Withdrawal.requested_at.desc(), Withdrawal.id).limit(20))
    # This IST week's fees, for the dashboard: the screens never add up money themselves.
    week = _total(db, EarningEntry.fee_minor, EarningEntry.worker_id == worker.id, EarningEntry.week == week_of(now))
    return {**balance(db, worker.id), "week_minor": week, "minimum_minor": request.app.state.settings.payout_minimum_minor,
            "bank": None if bank is None else {"holder_name": bank.holder_name, "ifsc": bank.ifsc,
                                               "account_last4": bank.last4},
            "withdrawals": [_view(r) for r in rows]}


@worker_router.put("/bank-account")
def save_bank(body: BankBody, worker: CurrentWorkerRecord, request: Request, db: DbSession,
              now: Now) -> dict[str, Any]:
    encrypted = _cipher(request).encrypt(body.account_number.encode()).decode()
    bank = db.get(BankAccount, worker.id) or BankAccount(worker_id=worker.id)
    bank.holder_name, bank.ifsc, bank.account_encrypted = body.holder_name, body.ifsc.upper(), encrypted
    bank.last4, bank.updated_at = body.account_number[-4:], now
    db.add(bank)
    db.commit()
    return {"holder_name": bank.holder_name, "ifsc": bank.ifsc, "account_last4": bank.last4}


@worker_router.post("/withdrawals", status_code=201)
def request_withdrawal(body: AmountBody, worker: CurrentWorkerRecord, request: Request, db: DbSession,
                       now: Now) -> dict[str, Any]:
    settings = request.app.state.settings
    db.execute(select(Worker.id).where(Worker.id == worker.id).with_for_update())  # one request at a time
    bank = db.get(BankAccount, worker.id)
    if bank is None:
        raise _refuse("Add your bank account first.", "no_bank_account")
    changed = bank.updated_at if bank.updated_at.tzinfo else bank.updated_at.replace(tzinfo=UTC)
    if now < changed + timedelta(hours=settings.payout_hold_hours):
        raise _refuse(f"Withdrawals open {settings.payout_hold_hours} hours after a bank change.", "bank_recently_changed")
    if db.scalar(select(Withdrawal.id).where(Withdrawal.worker_id == worker.id,
                                             Withdrawal.status.in_(("requested", "approved")))):
        raise _refuse("A withdrawal is already being processed.", "withdrawal_open")
    if body.amount_minor < settings.payout_minimum_minor:
        raise _refuse("The amount is below the minimum.", "below_minimum")
    if body.amount_minor > balance(db, worker.id)["available_minor"]:
        raise _refuse("The amount is more than your balance.", "insufficient_balance")
    row = Withdrawal(id=f"wd-{uuid4().hex}", worker_id=worker.id, amount_minor=body.amount_minor,
                     status="requested", holder_name=bank.holder_name, ifsc=bank.ifsc,
                     account_encrypted=bank.account_encrypted, last4=bank.last4, requested_at=now)
    db.add(row)
    db.commit()
    return _view(row)


# --- Finance -------------------------------------------------------------------------------------------------------


def _locked(db: Session, item: str, *allowed: str) -> Withdrawal:
    row = db.scalar(select(Withdrawal).where(Withdrawal.id == item).with_for_update())
    if row is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Withdrawal not found.")
    if row.status not in allowed:
        raise _refuse(f"This withdrawal is already {row.status}.", "wrong_status")
    return row


def _done(db: Session, row: Withdrawal, actor: StaffActor, action: str, now: datetime,
          before: str) -> dict[str, Any]:
    record(db, kind=f"withdrawal_{action}", actor=actor.subject, roles=actor.roles, subject=row.id, now=now,
           before={"status": before}, after={"status": row.status, "amount_minor": row.amount_minor})
    db.commit()
    return _view(row)


@staff_router.get("")
def list_withdrawals(_: Reader, db: DbSession, status: str | None = None) -> dict[str, Any]:
    query = select(Withdrawal).order_by(Withdrawal.requested_at.desc(), Withdrawal.id).limit(100)
    if status:
        query = query.where(Withdrawal.status == status)
    return {"items": [_view(r) for r in db.scalars(query)]}


@staff_router.post("/{item}/bank-details")
def bank_details(item: str, body: ReasonBody, request: Request, actor: Officer, db: DbSession,
                 now: Now) -> dict[str, Any]:
    """The full account number, only while the transfer is open; every view is logged with its reason."""
    row = _locked(db, item, "requested", "approved")
    number = _cipher(request).decrypt(row.account_encrypted.encode()).decode()
    record(db, kind="withdrawal_bank_viewed", actor=actor.subject, roles=actor.roles, subject=row.id, now=now,
           after={"reason": body.reason})
    db.commit()
    return {"holder_name": row.holder_name, "account_number": number, "ifsc": row.ifsc,
            "amount_minor": row.amount_minor}


@staff_router.post("/{item}/approve")
def approve(item: str, actor: Approver, db: DbSession, now: Now) -> dict[str, Any]:
    row = _locked(db, item, "requested")
    row.status, row.approved_by, row.decided_by, row.decided_at = "approved", actor.subject, actor.subject, now
    return _done(db, row, actor, "approved", now, "requested")


@staff_router.post("/{item}/reject")
def reject(item: str, body: ReasonBody, actor: Approver, db: DbSession, now: Now) -> dict[str, Any]:
    row = _locked(db, item, "requested", "approved")
    before = row.status
    row.status, row.reason, row.decided_by, row.decided_at = "rejected", body.reason, actor.subject, now
    return _done(db, row, actor, "rejected", now, before)


@staff_router.post("/{item}/paid")
def paid(item: str, body: PaidBody, actor: Officer, db: DbSession, now: Now) -> dict[str, Any]:
    row = _locked(db, item, "approved")
    if row.approved_by == actor.subject:
        raise ApiError(ErrorCode.FORBIDDEN, "A second finance person must record the transfer.")
    row.status, row.bank_reference, row.decided_by, row.decided_at = "paid", body.bank_reference, actor.subject, now
    return _done(db, row, actor, "paid", now, "approved")
