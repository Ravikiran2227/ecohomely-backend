"""Admin-set Instant money rules (owner, 2026-12-22). Pure logic: integer paise and basis points, no I/O.

NOT YET WIRED into quotes, cancellation or the admin API: that needs the settings table (a migration) and database tests.
- First three bookings are discounted (30%, 20%, 10% as the owner's starting values; admin-editable).
- A customer cannot cancel once cleaning has started.
- A cancellation may keep a deduction of 10% to 30%, set by the admin. There is NO default percentage.
"""

from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.jobs.enums import JobStatus

MIN_DEDUCTION_BPS, MAX_DEDUCTION_BPS = 1000, 3000
# The statuses before cleaning starts. An allow-list: any other status (and any new one) cannot be cancelled.
CANCELLABLE = frozenset(s.value for s in (
    JobStatus.PAYMENT_PENDING, JobStatus.REQUESTED, JobStatus.VALIDATED, JobStatus.READY_FOR_DISPATCH, JobStatus.OFFERED,
    JobStatus.ASSIGNED, JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED, JobStatus.SCOPE_CONFIRMED))


class InstantRules(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    booking_discounts_bps: tuple[int, ...] = Field(default=(3000, 2000, 1000), max_length=10)
    cancellation_deduction_bps: int | None = Field(default=None, ge=MIN_DEDUCTION_BPS, le=MAX_DEDUCTION_BPS)

    @field_validator("booking_discounts_bps")
    @classmethod
    def _range(cls, value: Sequence[int]) -> Sequence[int]:
        if any(not 0 <= v <= 5000 for v in value):
            raise ValueError("a booking discount is between 0% and 50%")
        return value


def booking_discount_minor(rules: InstantRules, earlier_bookings: int, subtotal_minor: int) -> int:
    """Discount for the customer's next booking. `earlier_bookings` counts bookings that were not cancelled, so a
    cancelled booking does not use up a discount. Rounded down to the paisa."""
    if earlier_bookings < 0 or subtotal_minor < 0:
        raise ValueError("counts and amounts cannot be negative")
    if earlier_bookings >= len(rules.booking_discounts_bps):
        return 0
    return subtotal_minor * rules.booking_discounts_bps[earlier_bookings] // 10_000


def cancellation_refund_minor(rules: InstantRules, status: str, paid_minor: int) -> int:
    """What a customer gets back on cancelling. Raises once cleaning has started. Without an admin-set deduction the
    refund is full. The deduction is rounded down (in the customer's favour)."""
    if status not in CANCELLABLE:
        raise ValueError("cleaning has started: this booking cannot be cancelled")
    if paid_minor < 0:
        raise ValueError("amounts cannot be negative")
    return paid_minor - paid_minor * (rules.cancellation_deduction_bps or 0) // 10_000
