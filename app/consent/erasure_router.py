"""G4 (handover v1.25 10I): staff routes for the two-person consent erasure (`app.consent.erasure`). Staff realm only.

    POST /api/v1/operations/consent-erasures  {subject_type, subject_id, reason_code, note?}   CM; Idempotency-Key
    POST /api/v1/operations/consent-erasures/{ce-n}/decision {decision approve/reject, reason_code?}  CM or SA, not the
                                                                                                   requester
    GET  /api/v1/operations/consent-erasures?status=, GET .../{ce-n}                           CM, SA, AU

Errors (`details.reason`): 403 `role_required`; 404 `erasure_unknown`; 409 `erasure_pending`, `already_decided`,
`separation_of_duties`; 422 `reason_required` (a rejection needs a reason)."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from app.auth.staff_roles import StaffActor, require_staff_role
from app.consent import erasure
from app.consent.models import ErasureState, SubjectType
from app.core.clock import Now
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.idempotency.service import run_once
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
SubjectId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Item = Annotated[str, StringConstraints(max_length=32)]
Requester = Annotated[StaffActor, Depends(require_staff_role(R.CM))]
Decider = Annotated[StaffActor, Depends(require_staff_role(R.CM, R.SA))]
Reader = Annotated[StaffActor, Depends(require_staff_role(R.CM, R.SA, R.AU))]

router = APIRouter(prefix="/operations/consent-erasures", tags=["consent erasure"])


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_type: SubjectType
    subject_id: SubjectId
    reason_code: Reason
    note: Note | None = None


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    reason_code: Reason | None = None


def _roles(actor: StaffActor) -> frozenset[str]:
    return frozenset(r.value for r in actor.roles)


@router.post("", status_code=201)
def request_erasure(body: RequestBody, key: IdempotencyKey, actor: Requester, db: DbSession, now: Now,
                    response: Response) -> dict[str, Any]:
    def produce() -> tuple[int, Any]:
        row = erasure.request(db, subject_type=body.subject_type, subject_id=body.subject_id,
                              reason_code=body.reason_code, note=body.note, actor=actor.subject, roles=_roles(actor),
                              now=now)
        return 201, erasure.item(db, row)

    code, payload, replayed = run_once(db, scope="consent.erasure.request", actor=actor.subject, key=key,
                                       body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@router.post("/{item}/decision")
def decide_erasure(item: Item, body: DecisionBody, actor: Decider, db: DbSession, now: Now) -> dict[str, Any]:
    row = erasure.decide(db, ref=item, approve=body.decision == "approve", reason_code=body.reason_code,
                         actor=actor.subject, roles=_roles(actor), now=now)
    return erasure.item(db, row)


@router.get("")
def list_erasures(_: Reader, db: DbSession, status: ErasureState | None = None,
                  limit: Annotated[int, Query(ge=1, le=100)] = 20,
                  offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    return erasure.listing(db, state=status, limit=limit, offset=offset)


@router.get("/{item}")
def get_erasure(item: Item, _: Reader, db: DbSession) -> dict[str, Any]:
    return erasure.item(db, erasure.get(db, item))
