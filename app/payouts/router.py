"""T2-M4: earnings and payout routes (contract S15). Mounted only with INSTANT_PAYOUTS_ENABLED=true.

    GET  /api/v1/worker/earnings?week=YYYY-Www                         E-111  partner (own); default: this week (IST)
    GET  /api/v1/worker/payouts                                        E-112  partner (own)
    POST /api/v1/operations/payout-batches              {week, reason_code?}         E-114  FO, Idempotency-Key
    POST /api/v1/operations/payout-batches/{pb-n}/decision {decision, reason_code}   E-115  FA or SA, not the proposer
    POST /api/v1/operations/payout-batches/{pb-n}/transfers {lines[]}                E-116  FO, Idempotency-Key
    GET  /api/v1/operations/payout-batches?week=&status=, GET .../{pb-n}             E-117  FO, FA, DH (D7), SA, AU
    GET  /api/v1/operations/ledger?worker_id=&week=                                  E-117  FO, FA, DH (D7), SA, AU
    GET  /api/v1/operations/payout-weeks                     open/closed weeks (CR-B31)  FO, FA, DH (D7), SA, AU
    POST /api/v1/operations/payout-holds {worker_id, reason bank_changed/mpin_changed/other, note?}  FO, Idempotency-Key
    POST /api/v1/operations/payout-holds/{ph-n}/decision {decision, reason_code}     FA, not the proposer (10I)
    GET  /api/v1/operations/payout-holds?status=                                     FO, FA, DH (D7), SA, AU
    GET  /api/v1/operations/payout-holds/{ph-n}       E-168a + source staff|system:kyc|system:mpin  same readers

E-115 is the batch's own decision route until E-121 delegates `payout_batch` items (CR-T2-11). Errors
(`details.reason`): 403 `role_required` / `department_scope`; 404 `batch_unknown`; 409 `week_not_closed`,
`batch_exists`, `nothing_payable`, `separation_of_duties`, `hold_active`, `already_decided`, `state_changed`,
`batch_not_approved`, `already_paid`, `hold_pending`; 404 `hold_unknown`, `worker_unknown`; 422 `week_invalid`, `note_required`, `lines_mismatch`, `reference_invalid`."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.auth.staff_roles import StaffActor, ensure_head_of, require_staff_role
from app.core.clock import Now
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.earnings.ledger import week_of
from app.idempotency.service import run_once
from app.payouts import service
from app.payouts.models import BatchState
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.workers.dependencies import CurrentWorkerRecord, DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Week = Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=8)]
Item = Annotated[str, StringConstraints(max_length=32)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
FinanceOfficer = Annotated[StaffActor, Depends(require_staff_role(R.FO))]
FinanceApprover = Annotated[StaffActor, Depends(require_staff_role(R.FA, R.SA))]
HoldApprover = Annotated[StaffActor, Depends(require_staff_role(R.FA))]  # 10I: holds are approved by FA
FinanceReader = Annotated[StaffActor, Depends(require_staff_role(R.FO, R.FA, R.DH, R.SA, R.AU))]
NOT_DH = frozenset({R.FO, R.FA, R.SA, R.AU})

worker_router = APIRouter(prefix="/worker", tags=["worker earnings"])
operations_router = APIRouter(prefix="/operations", tags=["payouts"])


class BatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    week: Week
    reason_code: Reason | None = None


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    reason_code: Reason | None = None


class TransferLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    transfer_reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class TransfersBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lines: list[TransferLine] = Field(min_length=1, max_length=1000)


def _roles(actor: StaffActor) -> frozenset[str]:
    return frozenset(r.value for r in actor.roles)


def _reader(actor: StaffActor) -> None:
    ensure_head_of(actor, Department.D7, unless=NOT_DH)  # a DH reads finance only as head of D7 (P4 r44)


@worker_router.get("/earnings")
def my_earnings(worker: CurrentWorkerRecord, db: DbSession, now: Now, week: Week | None = None) -> dict[str, Any]:
    return service.worker_week(db, worker_id=worker.id, week=week or week_of(now))


@worker_router.get("/payouts")
def my_payouts(worker: CurrentWorkerRecord, db: DbSession, limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    return service.worker_payouts(db, worker_id=worker.id, limit=limit, offset=offset)


@operations_router.post("/payout-batches", status_code=201)
def propose_batch(body: BatchBody, key: IdempotencyKey, actor: FinanceOfficer, db: DbSession, now: Now,
                  response: Response) -> dict[str, Any]:
    def produce() -> tuple[int, Any]:
        batch = service.propose_batch(db, week=body.week, actor=actor.subject, roles=_roles(actor),
                                      reason_code=body.reason_code, now=now)
        return 201, service.batch_item(db, batch)

    code, payload, replayed = run_once(db, scope="payouts.batch.propose", actor=actor.subject, key=key,
                                       body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@operations_router.post("/payout-batches/{item}/decision")
def decide_batch(item: Item, body: DecisionBody, actor: FinanceApprover, db: DbSession, now: Now) -> dict[str, Any]:
    batch = service.decide_batch(db, item=item, actor=actor.subject, roles=_roles(actor),
                                 approve=body.decision == "approve", reason_code=body.reason_code, now=now)
    return service.batch_item(db, batch)


@operations_router.post("/payout-batches/{item}/transfers")
def record_transfers(item: Item, body: TransfersBody, key: IdempotencyKey, actor: FinanceOfficer, db: DbSession,
                     now: Now, response: Response) -> dict[str, Any]:
    def produce() -> tuple[int, Any]:
        batch = service.record_transfers(db, item=item, transfers=[(l.worker_id, l.transfer_reference)
                                                                   for l in body.lines],
                                         actor=actor.subject, roles=_roles(actor), now=now)
        return 200, service.batch_item(db, batch)

    code, payload, _ = run_once(db, scope=f"payouts.batch.transfers.{item}", actor=actor.subject, key=key,
                                body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = code
    return payload


@operations_router.get("/payout-batches")
def list_batches(actor: FinanceReader, db: DbSession, week: Week | None = None, status: BatchState | None = None,
                 limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    _reader(actor)
    return service.list_batches(db, week=week, state=status, limit=limit, offset=offset)


@operations_router.get("/payout-batches/{item}")
def get_batch(item: Item, actor: FinanceReader, db: DbSession) -> dict[str, Any]:
    _reader(actor)
    return service.batch_item(db, service.get_batch(db, item))


@operations_router.get("/ledger")
def ledger(actor: FinanceReader, db: DbSession, worker_id: str | None = Query(default=None, max_length=64),
           week: Week | None = None, limit: Limit = 50, offset: Offset = 0) -> dict[str, Any]:
    _reader(actor)
    return service.ledger(db, worker_id=worker_id, week=week, limit=limit, offset=offset)


@operations_router.get("/payout-weeks")
def list_weeks(actor: FinanceReader, db: DbSession, now: Now, limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    _reader(actor)  # CR-B31
    return service.list_weeks(db, now=now, limit=limit, offset=offset)


class HoldBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    reason: Literal["bank_changed", "mpin_changed", "other"]
    note: Reason | None = None


@operations_router.post("/payout-holds", status_code=201)
def propose_hold(body: HoldBody, key: IdempotencyKey, actor: FinanceOfficer, db: DbSession, now: Now,
                 response: Response) -> dict[str, Any]:
    def produce() -> tuple[int, Any]:
        row = service.propose_hold(db, worker_id=body.worker_id, reason=body.reason, note=body.note,
                                   actor=actor.subject, roles=_roles(actor), now=now)
        return 201, service.hold_item(row)

    code, payload, replayed = run_once(db, scope="payouts.hold.propose", actor=actor.subject, key=key,
                                       body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@operations_router.post("/payout-holds/{item}/decision")
def decide_hold(item: Item, body: DecisionBody, actor: HoldApprover, db: DbSession, now: Now,
                request: Request) -> dict[str, Any]:
    row, hold = service.decide_hold(db, ref=item, approve=body.decision == "approve", reason_code=body.reason_code,
                                    actor=actor.subject, roles=_roles(actor), now=now,
                                    hours=request.app.state.settings.payout_hold_hours)
    return service.hold_item(row, hold)


@operations_router.get("/payout-holds")
def list_holds(actor: FinanceReader, db: DbSession, status: Literal["pending", "approved", "rejected"] | None = None,
               limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    _reader(actor)
    return service.list_hold_proposals(db, state=status, limit=limit, offset=offset)


@operations_router.get("/payout-holds/{item}")
def get_hold(item: Item, actor: FinanceReader, db: DbSession) -> dict[str, Any]:
    """E-168a: the same readers as the list (FO, FA, DH of D7, SA, AU)."""
    _reader(actor)
    return service.hold_detail(db, item)