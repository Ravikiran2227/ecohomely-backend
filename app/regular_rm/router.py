"""ANL-RM-001 (contract section 16.4; T2-83/T2-84; DECISIONS T-133..): the one-way intake of Regular booking events.

    POST /internal/regular/events   service realm (ADR-28), header Idempotency-Key = body event_id = rb-<booking>-<seq>

Rules:
- Each event is a full snapshot of one booking (schema 1). 05 keeps the highest `seq` per booking: an older event is
  still stored in the timeline (`regular_rm_events`) but does not change the snapshot (delivery order is not
  guaranteed). A repeat of the same event id answers 200 again (`run_once`); the same id with another body is 409.
- 200 `{event_id, booking_id, seq, applied, stored_seq}`. Refusals are final for the sender (400/409/413/422).
- Unknown fields are refused (422): the payload may hold no address, coordinates, phone, name or free text.
- The read model is never written back to Firestore and never mixed with Instant jobs (hard rule 8)."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from app.consent.service_auth import InternalService
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.idempotency.service import run_once
from app.regular_rm.models import RegularRmBooking, RegularRmEvent
from app.service_area.router import _refusals_roll_back
from app.workers.dependencies import DbSession

ACTIONS = ("create", "accept", "reject", "on_the_way", "arrived", "working", "mark_paid", "confirm_paid", "confirm",
           "cancel", "partner_cancel", "additional_work_request", "additional_work_accept", "additional_work_decline",
           "invoice_link", "complete", "expire", "payment_captured")
TYPES = tuple(f"regular.booking.{a}" for a in ACTIONS)
EVENT_ID = r"^rb-[A-Za-z0-9_-]{1,100}-[1-9][0-9]{0,8}$"
BookingId = Annotated[str, StringConstraints(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]
Uid = Annotated[str, StringConstraints(max_length=128, pattern=r"^\S*$")]
Code = Annotated[str, StringConstraints(min_length=1, max_length=32, pattern=r"^[a-z0-9_]+$")]
Text = Annotated[str, StringConstraints(max_length=100)]
Minor = Annotated[int, Field(ge=0, le=10_000_000_000)]

router = APIRouter(prefix="/internal/regular", tags=["internal"])


class RegularEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: Annotated[str, StringConstraints(pattern=EVENT_ID)]
    schema_: Literal[1] = Field(alias="schema")
    type: Literal[TYPES]  # type: ignore[valid-type]
    seq: Annotated[int, Field(ge=1, le=999_999_999)]
    occurred_at: AwareDatetime
    booking_id: BookingId
    customer_uid: Uid = ""
    partner_uid: Uid = ""
    status: Code
    job_stage: Code | None = None
    profession: Text = ""
    city: Text = ""
    scheduled_at: AwareDatetime | None = None
    time_slot_hour: Annotated[int, Field(ge=0, le=23)] | None = None
    booked_at: AwareDatetime | None = None
    price_source: Literal["server", "legacy"]
    amount_minor: Minor | None = None
    additional_work_minor: Minor | None = None
    total_minor: Minor | None = None
    additional_work_status: Code | None = None
    payment_status: Literal["paid", "unpaid"]
    payment_source: Literal["online", "partner_claim"] | None = None
    customer_payment_confirmed: bool = False
    cancelled_by: Code | None = None
    cancellation_reason_code: Annotated[str, StringConstraints(min_length=1, max_length=64,
                                                               pattern=r"^[a-z0-9_]+$")] | None = None
    invoice_linked: bool = False
    completed_with_otp: bool = False


def _snapshot(body: RegularEvent) -> dict[str, Any]:
    return {"seq": body.seq, "last_event_id": body.event_id, "last_action": body.type.rsplit(".", 1)[1],
            "occurred_at": body.occurred_at, "customer_uid": body.customer_uid or None,
            "partner_uid": body.partner_uid or None, "status": body.status, "job_stage": body.job_stage,
            "profession": body.profession or None, "city": body.city or None, "scheduled_at": body.scheduled_at,
            "time_slot_hour": body.time_slot_hour, "booked_at": body.booked_at, "price_source": body.price_source,
            "amount_minor": body.amount_minor, "additional_work_minor": body.additional_work_minor,
            "total_minor": body.total_minor, "additional_work_status": body.additional_work_status,
            "payment_status": body.payment_status, "payment_source": body.payment_source,
            "customer_payment_confirmed": body.customer_payment_confirmed, "cancelled_by": body.cancelled_by,
            "cancellation_reason_code": body.cancellation_reason_code, "invoice_linked": body.invoice_linked,
            "completed_with_otp": body.completed_with_otp}


def apply(db: Any, body: RegularEvent, now: Any) -> dict[str, Any]:
    if body.event_id != f"rb-{body.booking_id}-{body.seq}":
        raise ApiError(ErrorCode.VALIDATION, "event_id must be rb-<booking_id>-<seq>.",
                       details={"reason": "event_id_mismatch"})
    if db.scalar(select(RegularRmEvent.event_id).where(RegularRmEvent.booking_id == body.booking_id,
                                                       RegularRmEvent.seq == body.seq)) is not None:
        raise ApiError(ErrorCode.CONFLICT, "This booking already has an event with this seq.",
                       details={"reason": "seq_taken"})
    action = body.type.rsplit(".", 1)[1]
    db.add(RegularRmEvent(event_id=body.event_id, booking_id=body.booking_id, seq=body.seq, action=action,
                          status=body.status, occurred_at=body.occurred_at, received_at=now))
    row = db.get(RegularRmBooking, body.booking_id)
    applied = row is None or body.seq > row.seq
    if row is None:
        db.add(RegularRmBooking(booking_id=body.booking_id, received_at=now, **_snapshot(body)))
    elif applied:
        for k, v in _snapshot(body).items():
            setattr(row, k, v)
        row.received_at = now
    db.flush()
    return {"event_id": body.event_id, "booking_id": body.booking_id, "seq": body.seq, "applied": applied,
            "stored_seq": body.seq if applied else row.seq}


@router.post("/events")
def receive_event(body: RegularEvent, caller: InternalService, db: DbSession, now: Now, response: Response,
                  key: Annotated[str, Header(alias="Idempotency-Key", pattern=EVENT_ID)]) -> dict[str, Any]:
    if key != body.event_id:
        raise ApiError(ErrorCode.VALIDATION, "Idempotency-Key must equal event_id.",
                       details={"reason": "key_mismatch"})

    def produce() -> tuple[int, Any]:
        return 200, apply(db, body, now)

    with _refusals_roll_back(db):
        code, payload, _replayed = run_once(db, scope="internal.regular.event", actor=caller.name, key=key,
                                            body=body.model_dump(mode="json", by_alias=True), now=now,
                                            produce=produce)
    response.status_code = code
    return payload
