"""T2-M1: consent routes (contract section 4). NEW / RECONSTRUCTED; paths are the contract's.

    GET  /customer/consents             E-131  the customer's current consents (one per channel and purpose)
    PUT  /customer/consents/{channel}   E-131  record an opt-in or opt-out (one tap); repeating it changes nothing
    POST /internal/consent/check        E-130  service realm only; `{allowed}`; fails closed

E-130 answers `allowed: false` for an unknown subject, channel or purpose, an opt-out or no record. Any server
problem is an error status, which the Functions treat as not allowed (contract: fail closed)."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, StringConstraints

from app.consent import service
from app.consent.models import ConsentChannel, ConsentPurpose, ConsentRecord, ConsentSource, SubjectType
from app.consent.service_auth import InternalService
from app.core.clock import Now
from app.customers.identity import CurrentCustomer
from app.workers.dependencies import DbSession

TextVersion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
SubjectId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]

customer_router = APIRouter(prefix="/customer", tags=["customer consent"])
internal_router = APIRouter(prefix="/internal/consent", tags=["internal"])


def _iso(value: datetime) -> str:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _view(row: ConsentRecord) -> dict[str, Any]:
    return {"channel": row.channel, "purpose": row.purpose, "opt_in": row.opt_in, "text_version": row.text_version,
            "source": row.source, "recorded_at": _iso(row.recorded_at)}


class ConsentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    opt_in: bool
    purpose: ConsentPurpose
    text_version: TextVersion


@customer_router.get("/consents")
def list_consents(customer: CurrentCustomer, db: DbSession) -> dict[str, Any]:
    return {"items": [_view(r) for r in service.current(db, SubjectType.CUSTOMER, customer.id)]}


@customer_router.put("/consents/{channel}")
def put_consent(channel: ConsentChannel, body: ConsentBody, customer: CurrentCustomer, db: DbSession,
                now: Now) -> dict[str, Any]:
    row, _ = service.record(db, subject_type=SubjectType.CUSTOMER, subject_id=customer.id, channel=channel.value,
                            purpose=body.purpose.value, opt_in=body.opt_in, text_version=body.text_version,
                            source=ConsentSource.APP, recorded_by=f"customer:{customer.id}", now=now)
    return _view(row)


class CheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_id: SubjectId
    subject_type: SubjectType = SubjectType.CUSTOMER
    channel: Code
    purpose: Code


@internal_router.post("/check")
def check(body: CheckBody, _: InternalService, db: DbSession) -> dict[str, bool]:
    known = body.channel.lower() in {c.value for c in ConsentChannel} and \
        body.purpose.lower() in {p.value for p in ConsentPurpose}
    allowed = known and service.is_allowed(db, body.subject_type, body.subject_id, body.channel, body.purpose)
    return {"allowed": allowed}
