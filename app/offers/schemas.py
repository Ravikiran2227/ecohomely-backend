from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_serializer, field_validator, model_validator

from app.earnings.fee_table import CURRENCY as FEE_CURRENCY
from app.earnings.fee_table import fee_for
from app.eligibility.service import service_id_for
from app.jobs.enums import JobPriority
from app.jobs.models import Job
from app.offers.models import JobOffer, OfferStatus


def _utc(value: datetime) -> datetime:
    """Naive values (SQLite) are stored as UTC."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class Money(BaseModel):
    """Instant contract v1: money is always integer minor units (paise) plus
    an ISO 4217 currency code. Never a float."""

    amount_minor: int
    currency: str


class OfferJobSummary(BaseModel):
    """Instant contract v1 (`docs/instant_api_contract_v1.md`): what a worker
    needs to decide on an offer, and nothing more. Customer-safe by
    construction: the locality (`Job.area`) only — never the street address,
    house number, customer name, phone, instructions or coordinates. The full
    job stays behind acceptance (`GET /worker/jobs/{id}` is unchanged).

    `distance_km`: straight-line distance from the worker's known base
    location. No base location is stored for workers (schema), so it is
    null in Cycle 1.

    S1-T6 (E-52 EXTEND, contract S15): `fee_minor` is the partner's fixed fee for this job from the fee table
    (`app/earnings/fee_table.py`, the same rule the earnings ledger credits on completion: 0 for a follow-up re-clean,
    which earns no fee); `payout` carries the same amount as Money. Only the partner's own fee, never the customer
    price. The fee values are PROVISIONAL test values until the owner sets them."""

    service_id: str
    service_name: str
    package_name: str | None
    area: str | None
    scheduled_at: datetime | None
    estimated_duration_minutes: int
    distance_km: float | None
    payout: Money | None
    fee_minor: int | None = None

    @field_serializer("scheduled_at")
    def _as_utc(self, value: datetime | None) -> str | None:
        return None if value is None else _utc(value).astimezone(UTC).isoformat()

    @classmethod
    def from_job(cls, job: Job) -> "OfferJobSummary":
        fee = partner_fee_minor(job)
        return cls(
            service_id=service_id_for(job.service_category),
            service_name=job.service_category,
            package_name=job.package_name or None,
            area=job.area or None,
            scheduled_at=job.scheduled_at,
            estimated_duration_minutes=job.estimated_duration_minutes,
            distance_km=None,
            payout=None if fee is None else Money(amount_minor=fee, currency=FEE_CURRENCY),
            fee_minor=fee,
        )


def partner_fee_minor(job: Job) -> int | None:
    """The partner's fixed fee for `job` as the earnings ledger credits it (`app/earnings/ledger.credit_job`): every
    job in 05 is an Instant job; a follow-up re-clean earns nothing (0). None if the fee table has no entry."""
    if job.re_clean_of_job_id is not None:
        return 0
    entry = fee_for("instant")  # = app.earnings.ledger.MODEL (not imported: the ledger registers listeners)
    return None if entry is None else entry.fee_minor


class OfferResponse(BaseModel):
    """Maps field-for-field to the app's `WorkerJobOffer`. Instant contract
    v1 adds `job_summary`: populated by the worker offer routes
    (`app/offers/router.py`); null in every other offer representation
    (Operations, dispatch, schedule), which carry their own job facts."""

    id: str
    job_id: str
    worker_id: str
    offered_at: datetime
    expires_at: datetime
    status: OfferStatus
    priority: JobPriority
    response_at: datetime | None
    rejection_reason: str | None
    job_summary: OfferJobSummary | None = None

    @field_serializer("offered_at", "expires_at", "response_at")
    def _as_utc(self, value: datetime | None) -> str | None:
        return None if value is None else _utc(value).astimezone(UTC).isoformat()

    @classmethod
    def from_offer(cls, offer: JobOffer, job: Job | None = None) -> "OfferResponse":
        """`job`: the offer's job, for the worker-facing `job_summary`."""
        return cls(
            id=offer.id,
            job_id=offer.job_id,
            worker_id=offer.worker_id,
            offered_at=offer.offered_at,
            expires_at=offer.expires_at,
            status=OfferStatus(offer.status),
            priority=JobPriority(offer.priority),
            response_at=offer.response_at,
            rejection_reason=offer.rejection_reason,
            job_summary=OfferJobSummary.from_job(job) if job is not None else None,
        )


class OfferListResponse(BaseModel):
    items: list[OfferResponse]


REJECT_REASON_CODES = ("too_far", "busy", "not_my_service", "other")


class RejectOfferRequest(BaseModel):
    """The app collects a free-text reason (required, non-blank, as before) OR, since T-M2 (handover 10F decision,
    E-54), a quick-pick `reason_code`: `too_far`, `busy`, `not_my_service` or `other`. The free-text `reason` stays
    as it was and is required when there is no code or the code is `other`; with another code it is optional.
    No penalty is attached to a rejection."""

    reason: str | None = Field(default=None, max_length=500)
    reason_code: Literal["too_far", "busy", "not_my_service", "other"] | None = None

    @model_validator(mode="after")
    def _reason_rules(self) -> "RejectOfferRequest":
        text = (self.reason or "").strip()
        if not text and self.reason_code in (None, "other"):
            raise ValueError("A reason is required to reject an offer." if self.reason_code is None
                             else "A reason is required when the reason_code is other.")
        self.reason = text or None
        return self

    @property
    def stored_reason(self) -> str:
        """What the offer keeps as its rejection reason: the free text, else the code."""
        return self.reason or (self.reason_code or "")
