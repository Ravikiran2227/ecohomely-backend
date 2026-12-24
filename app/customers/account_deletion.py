"""M8 (store compliance): account-deletion ELIGIBILITY for the Customer App.

READ ONLY. This module answers whether the authenticated customer could ask
for their account to be deleted; it never deletes, anonymises, deactivates or
changes anything, and there is no deletion command yet.

Owner decisions (M8):

- Self-service deletion from the app (Option A), but NOT enabled: the exact
  data-retention policy (what is erased, anonymised or kept, and for how
  long) has not been approved, so no irreversible step exists. Until a
  deletion command is approved and implemented, `available` is always false.
- Active-booking protection: deletion is blocked while any of the customer's
  bookings is unfinished. Finished: `TERMINAL_STATUSES` — COMPLETED and,
  since Instant Cycle 2, CANCELLED and NO_SHOW. The backend decides this,
  never the app.
- Existing records are kept: customers are deactivated, never deleted, while
  jobs reference them, and evidence keeps its 180-day retention
  (`app/evidence/retention.py`); nothing here changes either.

The future command (`POST /customer/account/deletion`, documented in
`docs/customer_app_booking_api.md`) needs separate Owner approval of the
retention policy, a recent-sign-in (re-verified OTP) check and, if the
schema changes, a separately approved migration."""

from typing import Literal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.jobs.enums import TERMINAL_STATUSES
from app.jobs.models import Job

# No deletion command exists: the retention policy is not approved (M8).
DELETION_AVAILABLE = False

BlockReason = Literal["not_available", "active_bookings"]


class AccountDeletionStatus(BaseModel):
    """`GET /customer/account/deletion`.

    `available`: the backend accepts deletion requests at all (false until
    the retention policy is approved). `active_bookings`: the customer's
    bookings that are not completed yet. `eligible`: a request would be
    accepted now (available and no active booking). `blocked_by`: every
    reason it would not, in a stable order."""

    available: bool
    eligible: bool
    active_bookings: int
    blocked_by: list[BlockReason]


def active_booking_count(db: Session, customer_id: str) -> int:
    """The customer's bookings that are not finished (`TERMINAL_STATUSES`)."""
    return db.scalar(select(func.count()).select_from(Job).where(
        Job.customer_id == customer_id, Job.status.not_in([t.value for t in TERMINAL_STATUSES]))) or 0


# --- Requirements for the future deletion command (T-M2, finding F7, handover v1.23 10F) ------------------------------
#
# Every table with a foreign key to `customers.id` is listed here; `tests/test_t_m2_f7_deletion_requirements.py` fails
# when a new one appears unclassified, so nothing can silently block (RESTRICT) or survive a deletion.
#
# HANDLED: the deletion command must run the named step before it removes or anonymises the customer.
# KEPT_PENDING_POLICY: what happens to these rows is the retention policy (Owner / legal; not decided here).

def erase_waitlist_rows(db: Session, customer_id: str) -> int:
    """F7: delete the customer's service-area waitlist entries (E-31). They hold only the pincode interest and the
    consent fields; the consent proof itself is kept by the append-only consent ledger. The foreign key is RESTRICT
    and NOT NULL, so the rows cannot be anonymised and would otherwise block the deletion. Returns the count."""
    from sqlalchemy import delete

    from app.service_area.status_models import ServiceAreaWaitlist

    result = db.execute(delete(ServiceAreaWaitlist).where(ServiceAreaWaitlist.customer_id == customer_id))
    return int(result.rowcount or 0)


DELETION_HANDLED: dict[str, str] = {"service_area_waitlist": "erase_waitlist_rows"}
KEPT_PENDING_POLICY: dict[str, str] = {
    "jobs": "bookings, prices and payments: kept; customers are deactivated, never deleted, while jobs reference them",
    "evidence_legal_holds": "a legal hold outlives the account; release is a staff decision",
    "job_share_links": "trip-share links hang on the job (kept with it); a link is revoked when the trip ends, only a token hash is stored",
    # Listed so the gap is on record; nothing is erased yet. OPEN: the owner and legal must set retention for these.
    "customer_subscriptions": "OPEN: AMC subscriptions (bookings and money)",
    "customer_referral_codes": "OPEN: the customer's referral code",
    "customer_referrals": "OPEN: referral links and rewards",
    "marketing_leads": "OPEN: a converted lead, which holds contact details until erased",
}


def deletion_status(db: Session, customer_id: str) -> AccountDeletionStatus:
    active = active_booking_count(db, customer_id)
    blocked: list[BlockReason] = []
    if not DELETION_AVAILABLE:
        blocked.append("not_available")
    if active:
        blocked.append("active_bookings")
    return AccountDeletionStatus(available=DELETION_AVAILABLE, eligible=not blocked, active_bookings=active,
                                 blocked_by=blocked)
