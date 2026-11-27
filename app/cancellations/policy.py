"""The cancellation policy (Instant Cycle 2, contract §3).

Version 1: free cancellation until 2 hours before the scheduled start
(`cancel_free_until`, frozen on the job at booking). A customer cancelling
after that is a LATE cancellation.

OWNER DECISION (Cycle 2 remaining work, 2026-11-11): the cancellation fee is
ZERO for the MVP and every cancellation under this policy is refunded in
full (what was paid, less anything already refunded); `late` is still
reported so the apps and Operations can see it. No automatic no-show charge
or refund either. Changing that needs a new Owner rule, a new policy
version and a code change here — deliberately NOT a configuration switch.
"""

from datetime import datetime, timedelta
from enum import StrEnum

POLICY_VERSION = 1
FREE_WINDOW = timedelta(hours=2)
FEE_ACTIVE = False  # Owner decision: no fee for the MVP; see the module docstring.


# T-M3 (handover 10H / Sprint Pack section 1; TEST values, the owner confirms): the MVP cancellation rules, applied while
# INSTANT_GATES_ENFORCED (`app.cancellations.service.cancel_job_mvp`). Version 2 adds the provisional CALL-OUT FEE kept when
# a customer cancels after the partner started travelling; the fee amount is `INSTANT_CALL_OUT_FEE_MINOR`.
MVP_POLICY_VERSION = 2
FEE_TABLE_VERSION = "callout-test-v1"


class CustomerCancellationReason(StrEnum):
    CHANGE_OF_PLANS = "change_of_plans"
    BOOKED_BY_MISTAKE = "booked_by_mistake"
    SCHEDULE_CONFLICT = "schedule_conflict"
    FOUND_ALTERNATIVE = "found_alternative"
    # T-M3: the Sprint Pack list (the earlier values stay accepted)
    CHANGED_MIND = "changed_mind"
    WRONG_SERVICE = "wrong_service"
    WRONG_ADDRESS = "wrong_address"
    FOUND_OTHER = "found_other"
    PRICE = "price"
    OTHER = "other"


class SystemCancellationReason(StrEnum):
    PAYMENT_EXPIRED = "payment_expired"  # unpaid within INSTANT_PAYMENT_EXPIRY_MINUTES


class OperationsCancellationReason(StrEnum):
    # T-M3 (contract E-92, Sprint Pack): fault and platform codes, with their refund outcome in `cancel_job_mvp`
    PARTNER_FAULT = "partner_fault"
    PARTNER_NO_SHOW = "partner_no_show"
    PLATFORM_FAULT = "platform_fault"
    NO_PARTNER_ASSIGNED = "no_partner_assigned"
    DUPLICATE_REQUEST = "duplicate_request"
    OUT_OF_AREA = "out_of_area"
    SAFETY_CONCERN = "safety_concern"
    CUSTOMER_REQUEST = "customer_request"
    NO_PROFESSIONAL_AVAILABLE = "no_professional_available"
    OUTSIDE_SERVICE_AREA = "outside_service_area"
    PAYMENT_ISSUE = "payment_issue"
    DUPLICATE_BOOKING = "duplicate_booking"
    OTHER = "other"


# Fault of the partner or of ECOHOMELY: a full AUTOMATIC refund before the partner starts travel; from `en_route` onward a staff
# review and a two-person refund request (E-95).
FAULT_REASONS = frozenset({OperationsCancellationReason.PARTNER_FAULT.value,
                           OperationsCancellationReason.PARTNER_NO_SHOW.value,
                           OperationsCancellationReason.PLATFORM_FAULT.value})


def free_until(scheduled_at: datetime) -> datetime:
    return scheduled_at - FREE_WINDOW


def fee_minor(late: bool, paid_minor: int) -> int:
    """The cancellation fee. 0 while no fee is approved (FEE_ACTIVE)."""
    if not FEE_ACTIVE:
        return 0
    raise NotImplementedError("No Owner-approved cancellation fee rule exists.")  # pragma: no cover
