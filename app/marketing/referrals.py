"""Customer referrals (contract 17.3, GRW-REF-001). Behind MARKETING_ENABLED + COUPONS_ENABLED + REFERRALS_ENABLED.

    GET /customer/referral                      E-365  the customer's own code, invited count and rewards; nothing
                                                       about any other person
    `referral_code` on POST /customer/session   sign-up (contract 17.3 note; field named by T): read only when the
                                                       call CREATES the account; an unknown code is ignored silently
                                                       (sign-up never fails because of it, and it is no code oracle)
    task `referral_grant`                       E-366  pending -> held -> granted | refused

Qualifying event: the referred customer's first job that was paid (a captured payment) and completed; the reward waits
REFERRAL_HOLD_DAYS after the completion and is refused if that job had any refund by then. The reward is a single-use
coupon (17.2 type) made by the system from the REFERRAL_REWARD_* settings, restricted to its customer, Instant only;
its "approvals" are the settings the owner configured (`settings:REFERRAL_REWARD_MINOR` / `settings:REFERRAL_MAX_REWARDS`),
and production refuses REFERRALS_ENABLED while REFERRAL_REWARD_MINOR is unset (no production default)."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.core.clock import Now
from app.customers.identity import CurrentCustomer
from app.customers.models import Customer
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.marketing.coupon_models import MarketingCoupon
from app.marketing.coupon_models import CouponStatus as CS
from app.marketing.referral_models import CustomerReferral, CustomerReferralCode
from app.workers.dependencies import DbSession

customer_router = APIRouter(prefix="/customer", tags=["customer"])
DEPARTMENT = "D8"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
SYSTEM = "system:referral"
OFFER_SOURCE = "settings:REFERRAL_REWARD_MINOR"
BUDGET_SOURCE = "settings:REFERRAL_MAX_REWARDS"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _aware(value).astimezone(UTC).isoformat()


def phone_hash(phone: str | None) -> str | None:
    return None if not phone else hashlib.sha256(phone.encode()).hexdigest()


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "marketing_enabled", False) and getattr(settings, "coupons_enabled", False)
                and getattr(settings, "referrals_enabled", False))


def code_for(db: Session, customer_id: str, now: datetime) -> str:
    """The customer's code, created once (a concurrent first read re-reads the winner)."""
    existing = db.get(CustomerReferralCode, customer_id)
    if existing is not None:
        return existing.code
    for _ in range(5):
        code = "EH" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        try:
            with db.begin_nested():
                db.add(CustomerReferralCode(customer_id=customer_id, code=code, created_at=now))
                db.flush()
            return code
        except IntegrityError:
            winner = db.get(CustomerReferralCode, customer_id)
            if winner is not None:
                return winner.code
    raise RuntimeError("could not allocate a referral code")


def record_signup(db: Session, customer: Customer, code: str | None, now: datetime) -> None:
    """At account creation only. Unknown code: nothing recorded. Refused at once (recorded, audited):
    `self_referral` (the code is the new customer's own, or the referrer holds the same phone) and `recycled_number`
    (this phone was already referred before, under another account)."""
    if not code:
        return
    row = db.scalar(select(CustomerReferralCode).where(CustomerReferralCode.code == code.strip().upper()))
    if row is None:
        return
    referrer = db.get(Customer, row.customer_id)
    digest = phone_hash(customer.phone_e164)
    reason = None
    if referrer is None or referrer.id == customer.id or (
            customer.phone_e164 and referrer.phone_e164 == customer.phone_e164):
        reason = "self_referral"
    elif digest is not None and db.scalar(select(CustomerReferral.id).where(
            CustomerReferral.referred_phone_sha256 == digest).limit(1)) is not None:
        reason = "recycled_number"
    db.add(CustomerReferral(referrer_id=row.customer_id, referred_id=customer.id, referred_phone_sha256=digest,
                            status="refused" if reason else "pending", refuse_reason=reason, created_at=now,
                            updated_at=now))
    db.flush()
    audit(db, kind="referral.refused" if reason else "referral.recorded", actor=f"customer:{customer.id}",
          subject=f"referral:{customer.id}", now=now, roles=(), department=DEPARTMENT, reason_code=reason)


# --- the grant (E-366) --------------------------------------------------------------------------------------------------


def _first_paid_completed(db: Session, customer_id: str) -> tuple[Job, datetime] | None:
    from app.payments.models import Payment

    paid = select(Payment.job_id).where(Payment.status.in_(("captured", "partially_refunded", "refunded")))
    jobs = list(db.scalars(select(Job).where(Job.customer_id == customer_id, Job.id.in_(paid))
                           .order_by(Job.created_at, Job.id)))
    if not jobs or jobs[0].status != "completed":
        return None  # the FIRST paid job decides; until it completes nothing is held
    job = jobs[0]
    done = db.scalar(select(func.min(JobEvent.created_at)).where(JobEvent.job_id == job.id,
                                                                 JobEvent.to_status == "completed"))
    return job, _aware(done or job.updated_at)


def _reward_coupon(db: Session, customer_id: str, settings: Any, now: datetime) -> MarketingCoupon:
    amount = int(settings.referral_reward_minor)
    coupon = MarketingCoupon(
        id=f"cp-{uuid4().hex[:16]}", code="RF" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(10)),
        discount_type="fixed", value=amount, eligible={"products": ["instant"], "customers": [customer_id]},
        valid_from=now, valid_to=now + timedelta(days=settings.referral_reward_valid_days), per_person_limit=1,
        total_budget_minor=amount, min_order_minor=settings.referral_reward_min_order_minor, spent_minor=0,
        campaign_id=None, status=CS.LIVE.value, proposed_by=SYSTEM, offer_decided_by=OFFER_SOURCE,
        offer_decided_at=now, budget_decided_by=BUDGET_SOURCE, budget_decided_at=now, version=1, created_at=now,
        updated_at=now)
    db.add(coupon)
    db.flush()
    audit(db, kind="coupon.referral_reward", actor=SYSTEM, subject=coupon.id, now=now, roles=(),
          department=DEPARTMENT, after={"customer_id": customer_id, "value": amount})
    return coupon


def grant_referrals(db: Session, settings: Any, now: datetime) -> dict[str, int]:
    from app.payments.models import Payment

    counts = {"held": 0, "granted": 0, "refused": 0}
    for row in list(db.scalars(select(CustomerReferral).where(CustomerReferral.status == "pending"))):
        found = _first_paid_completed(db, row.referred_id)
        if found is not None:
            job, done = found
            row.status, row.job_id, row.updated_at = "held", job.id, now
            row.available_from = done + timedelta(days=settings.referral_hold_days)
            counts["held"] += 1
    db.flush()
    for row in list(db.scalars(select(CustomerReferral).where(CustomerReferral.status == "held"))):
        if _aware(row.available_from) > now:
            continue
        refunded = db.scalar(select(func.coalesce(func.sum(Payment.refunded_minor), 0)).where(
            Payment.job_id == row.job_id)) or 0
        referrer = db.get(Customer, row.referrer_id)
        granted = db.scalar(select(func.count()).select_from(CustomerReferral).where(
            CustomerReferral.referrer_id == row.referrer_id, CustomerReferral.status == "granted")) or 0
        reason = ("refunded" if refunded > 0 else "referrer_inactive" if referrer is None or not referrer.active
                  else "limit_reached" if granted >= settings.referral_max_rewards_per_referrer else None)
        if reason is not None:
            row.status, row.refuse_reason, row.updated_at = "refused", reason, now
            counts["refused"] += 1
        else:
            # Both coupons first: the row changes in one flush (the grant CHECK pairs `granted` with its reward).
            referrer_coupon = _reward_coupon(db, row.referrer_id, settings, now)
            referred_coupon = (_reward_coupon(db, row.referred_id, settings, now)
                               if settings.referral_reward_referred else None)
            row.referrer_coupon_id = referrer_coupon.id
            row.referred_coupon_id = None if referred_coupon is None else referred_coupon.id
            row.status, row.updated_at = "granted", now
            counts["granted"] += 1
        db.flush()
        audit(db, kind=f"referral.{row.status}", actor=SYSTEM, subject=f"referral:{row.referred_id}", now=now,
              roles=(), department=DEPARTMENT, reason_code=row.refuse_reason)
    return counts


def run_grants(database: Any, settings: Any, now: datetime) -> dict[str, int]:
    with database.session_factory() as db:
        result = grant_referrals(db, settings, now)
        db.commit()
    return result


# --- E-365 ----------------------------------------------------------------------------------------------------------


def _usable(coupon: MarketingCoupon | None) -> str | None:
    return coupon.code if coupon is not None and coupon.status == CS.LIVE.value else None


@customer_router.get("/referral")
def my_referral(customer: CurrentCustomer, db: DbSession, now: Now, request: Request) -> dict[str, Any]:
    """E-365: `{code, invited_count, rewards[{status: held|granted|refused, coupon_code?, available_from?}]}`. Pending
    invitations count in `invited_count` only. A granted reward shows its coupon code while the coupon is live. No
    name, phone or id of any other person."""
    code = code_for(db, customer.id, now)
    mine = list(db.scalars(select(CustomerReferral).where(CustomerReferral.referrer_id == customer.id)
                           .order_by(CustomerReferral.id)))
    rewards: list[dict[str, Any]] = []
    for row in mine:
        if row.status == "pending":
            continue
        item: dict[str, Any] = {"status": row.status}
        if row.status == "held":
            item["available_from"] = _iso(row.available_from)
        if row.status == "granted":
            item["coupon_code"] = _usable(db.get(MarketingCoupon, row.referrer_coupon_id))
        rewards.append(item)
    own = db.scalar(select(CustomerReferral).where(CustomerReferral.referred_id == customer.id))
    if own is not None and own.referred_coupon_id is not None:
        rewards.append({"status": "granted", "coupon_code": _usable(db.get(MarketingCoupon, own.referred_coupon_id))})
    return {"code": code, "invited_count": len(mine), "rewards": rewards}


__all__ = ["customer_router", "record_signup", "grant_referrals", "run_grants", "enabled", "code_for"]
