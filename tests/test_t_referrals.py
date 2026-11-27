"""Contract 17.3 (referrals): code per customer (E-365), the code at sign-up only (unknown codes ignored, never an
error), refusals (self_referral, recycled_number, refunded, limit_reached), the hold after the referred customer's first
paid completed job, the single-use reward coupon restricted to its customer (E-366), flags and the production refusal.
SQLite, fake verified identities, mock payment provider; no network."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.clock import get_now
from app.customers.identity import VerifiedCustomerIdentity
from app.customers.models import Customer
from app.db.session import Database
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.marketing import referrals
from app.marketing.coupon_models import MarketingCoupon
from app.marketing.referral_models import CustomerReferral, CustomerReferralCode
from app.payments.models import Payment
from app.payments.provider import mock_payment_signature
from app.scheduler import runner
from tests.conftest import FakeCustomerIdentityProvider, bearer, make_settings, production_settings
from tests.gates_support import NOW, gates_app, seed_staff
from tests.production_auth import create_production_app
from tests.test_instant_batch_a import CUSTOMER, OTHER_CUSTOMER, PACKAGE, TOTAL

API = "/api/v1"
SESSION = f"{API}/customer/session"
REFERRAL = f"{API}/customer/referral"
REWARD = 5_000
ON = {"marketing_enabled": True, "coupons_enabled": True, "referrals_enabled": True, "referral_reward_minor": REWARD,
      "bathroom_cleaning_customer_enabled": True, "instant_pricing_enabled": True, "instant_payments_enabled": True,
      "instant_cancellation_enabled": True}
PROD_ON = {"marketing_enabled": True, "coupons_enabled": True, "coupon_min_payable_minor": 200,
           "referrals_enabled": True, "referral_reward_minor": REWARD}
TOKENS = {f"tok-{n}": VerifiedCustomerIdentity(provider="firebase", subject=f"uid-{n}",
                                               phone_number=f"+91987650000{n}") for n in range(1, 6)}


def _rows(db: Database, model: Any) -> list[Any]:
    with db.session_factory() as s:
        rows = list(s.scalars(select(model)))
        s.expunge_all()
        return rows


def _prod(db: Database, **settings: Any) -> TestClient:
    app = create_production_app(db, settings=settings,
                                customer_identity_provider=FakeCustomerIdentityProvider(dict(TOKENS)))
    app.dependency_overrides[get_now] = lambda: NOW
    return TestClient(app, raise_server_exceptions=False)


def _signup(client: TestClient, n: int, code: str | None = None) -> Any:
    body: dict[str, Any] = {"name": f"Person {n}"}
    if code is not None:
        body["referral_code"] = code
    return client.post(SESSION, headers=bearer(f"tok-{n}"), json=body)


# --- sign-up and E-365 ------------------------------------------------------------------------------------------------


def test_the_code_at_sign_up(seeded_database: Database) -> None:
    with _prod(seeded_database, **PROD_ON) as client:
        assert _signup(client, 1).status_code == 201
        mine = client.get(REFERRAL, headers=bearer("tok-1"))
        assert mine.status_code == 200, mine.text
        code = mine.json()["code"]
        assert code.startswith("EH") and len(code) == 10 and mine.json() == {"code": code, "invited_count": 0,
                                                                            "rewards": []}
        assert client.get(REFERRAL, headers=bearer("tok-1")).json()["code"] == code  # stable
        assert _signup(client, 2, code.lower()).status_code == 201  # case-insensitive
        assert _signup(client, 3, "EHNOSUCH99").status_code == 201  # unknown: ignored, never an error
        again = _signup(client, 2, code)  # an existing account: the code is not read again
        assert again.status_code == 200
        assert client.get(REFERRAL, headers=bearer("tok-1")).json()["invited_count"] == 1
        assert client.get(REFERRAL, headers=bearer("tok-2")).json()["rewards"] == []  # nothing about the referrer
    [row] = _rows(seeded_database, CustomerReferral)
    assert row.status == "pending" and row.refuse_reason is None and len(row.referred_phone_sha256) == 64
    assert "+91" not in row.referred_phone_sha256


def test_flags_and_production_refusal(seeded_database: Database) -> None:
    with _prod(seeded_database, **{**PROD_ON, "referrals_enabled": False}) as client:
        assert _signup(client, 1).status_code == 201
        assert client.get(REFERRAL, headers=bearer("tok-1")).status_code == 404
        assert _signup(client, 2, "EHANYTHING").status_code == 201  # ignored while off
    assert _rows(seeded_database, CustomerReferral) == []
    with pytest.raises(ValueError, match="REFERRAL_REWARD_MINOR"):
        production_settings(**{**PROD_ON, "referral_reward_minor": None})
    tasks = {t.name: t for t in runner.TASKS}
    assert tasks["referral_grant"].enabled(make_settings(**ON))
    assert not tasks["referral_grant"].enabled(make_settings(**{**ON, "referral_reward_minor": None}))
    assert not tasks["referral_grant"].enabled(make_settings(marketing_enabled=True, referrals_enabled=True))


def test_self_referral_and_recycled_number_are_refused(seeded_database: Database) -> None:
    with seeded_database.session_factory() as s, s.begin():
        s.add_all([Customer(id="c-a", name="A", active=True, phone_e164="+919000000001"),
                   Customer(id="c-b", name="B", active=True, phone_e164="+919000000002"),
                   Customer(id="c-c", name="C", active=True, phone_e164="+919000000003")])
        s.flush()
        code = referrals.code_for(s, "c-a", NOW)
        own = s.get(Customer, "c-a")
        referrals.record_signup(s, own, code, NOW)  # own code
        s.add(CustomerReferral(referrer_id="c-a", referred_id="c-b",
                               referred_phone_sha256=referrals.phone_hash("+919000000003"), status="pending",
                               created_at=NOW, updated_at=NOW))
        s.flush()
        referrals.record_signup(s, s.get(Customer, "c-c"), code, NOW)  # this phone was referred before
    rows = {r.referred_id: (r.status, r.refuse_reason) for r in _rows(seeded_database, CustomerReferral)}
    assert rows == {"c-a": ("refused", "self_referral"), "c-b": ("pending", None),
                    "c-c": ("refused", "recycled_number")}


# --- E-366: hold and grant --------------------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        s.add(Customer(id="cust-2001", name="Second Customer", active=True))
        s.flush()
        code = referrals.code_for(s, "cust-1001", NOW)
        referrals.record_signup(s, s.get(Customer, "cust-2001"), code, NOW)
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _paid_job(client: TestClient, key: str = "ref-book-1") -> str:
    created = client.post(f"{API}/customer/jobs", headers={**OTHER_CUSTOMER, "Idempotency-Key": key}, json=PACKAGE)
    assert created.status_code == 201, created.text
    body = created.json()
    order = body["payment"]["provider_order_id"]
    paid = client.post(f"{API}/customer/jobs/{body['id']}/payment/verify", headers=OTHER_CUSTOMER, json={
        "provider_order_id": order, "provider_payment_id": f"pay_{key}",
        "signature": mock_payment_signature(order, f"pay_{key}")})
    assert paid.status_code == 200, paid.text
    return body["id"]


def _complete(db: Database, job_id: str, at: datetime = NOW) -> None:
    with db.session_factory() as s, s.begin():
        job = s.get(Job, job_id)
        job.status = "completed"
        s.add(JobEvent(job_id=job_id, event_type="quality_passed", from_status="quality_review",
                       to_status="completed", actor_type="quality_reviewer", actor_id="qr-1", created_at=at))


def _grant(db: Database, now: datetime, **settings: Any) -> dict[str, int]:
    with db.session_factory() as s, s.begin():
        return referrals.grant_referrals(s, make_settings(**{**ON, **settings}), now)


def _state(db: Database) -> tuple[str, str | None]:
    [row] = _rows(db, CustomerReferral)
    return row.status, row.refuse_reason


def test_hold_then_grant_a_single_use_coupon(client: TestClient, db: Database, clock: Clock) -> None:
    assert _grant(db, NOW) == {"held": 0, "granted": 0, "refused": 0}  # no paid job yet
    job_id = _paid_job(client)
    assert _grant(db, NOW)["held"] == 0  # paid, not completed
    _complete(db, job_id)
    assert _grant(db, NOW + timedelta(hours=1))["held"] == 1
    [row] = _rows(db, CustomerReferral)
    assert row.status == "held" and row.job_id == job_id
    held = client.get(REFERRAL, headers=CUSTOMER).json()
    assert held["invited_count"] == 1 and held["rewards"][0]["status"] == "held"
    assert held["rewards"][0]["available_from"].startswith((NOW + timedelta(days=14)).date().isoformat())
    assert _grant(db, NOW + timedelta(days=13))["granted"] == 0  # still in the hold
    assert _grant(db, NOW + timedelta(days=14, hours=1))["granted"] == 1
    assert _grant(db, NOW + timedelta(days=15)) == {"held": 0, "granted": 0, "refused": 0}  # idempotent
    granted = client.get(REFERRAL, headers=CUSTOMER).json()["rewards"]
    assert [r["status"] for r in granted] == ["granted"] and granted[0]["coupon_code"].startswith("RF")
    [coupon] = _rows(db, MarketingCoupon)
    assert (coupon.discount_type, coupon.value, coupon.total_budget_minor, coupon.per_person_limit, coupon.status) == (
        "fixed", REWARD, REWARD, 1, "live")
    assert coupon.eligible["customers"] == ["cust-1001"] and coupon.proposed_by == "system:referral"
    assert client.get(REFERRAL, headers=OTHER_CUSTOMER).json()["rewards"] == []  # referred reward not configured
    clock.now = NOW + timedelta(days=15)
    draft = {"service_id": "bathroom cleaning", "package_id": "bathroom-full-deep", "quantity": 1}
    ok = client.post(f"{API}/customer/coupons/validate", headers=CUSTOMER,
                     json={"code": coupon.code, "job_draft": draft}).json()
    assert ok["valid"] is True and ok["discount_minor"] == REWARD and ok["total_after_discount_minor"] == TOTAL - REWARD
    other = client.post(f"{API}/customer/coupons/validate", headers=OTHER_CUSTOMER,
                        json={"code": coupon.code, "job_draft": draft}).json()
    assert other == {"valid": False, "reason": "not_applicable"}  # restricted to its customer


def test_the_referred_customer_reward_when_configured(client: TestClient, db: Database) -> None:
    _complete(db, _paid_job(client))
    _grant(db, NOW)
    _grant(db, NOW + timedelta(days=15), referral_reward_referred=True)
    rewards = client.get(REFERRAL, headers=OTHER_CUSTOMER).json()["rewards"]
    assert [r["status"] for r in rewards] == ["granted"] and rewards[0]["coupon_code"].startswith("RF")
    assert len(_rows(db, MarketingCoupon)) == 2


def test_a_refund_or_the_limit_refuses_the_reward(client: TestClient, db: Database) -> None:
    job_id = _paid_job(client)
    _complete(db, job_id)
    _grant(db, NOW)
    with db.session_factory() as s, s.begin():
        payment = s.scalar(select(Payment).where(Payment.job_id == job_id))
        payment.refunded_minor, payment.status = 100, "partially_refunded"
    _grant(db, NOW + timedelta(days=15))
    assert _state(db) == ("refused", "refunded") and _rows(db, MarketingCoupon) == []


def test_the_limit_per_referrer(client: TestClient, db: Database) -> None:
    _complete(db, _paid_job(client))
    _grant(db, NOW)
    _grant(db, NOW + timedelta(days=15), referral_max_rewards_per_referrer=1)
    assert _state(db) == ("granted", None)
    with db.session_factory() as s, s.begin():
        s.add(Customer(id="cust-3001", name="Third", active=True))
        s.flush()
        s.add(CustomerReferral(referrer_id="cust-1001", referred_id="cust-3001", status="held", job_id=_rows(
            db, Job)[0].id, available_from=NOW, created_at=NOW, updated_at=NOW))
    _grant(db, NOW + timedelta(days=16), referral_max_rewards_per_referrer=1)
    states = {r.referred_id: (r.status, r.refuse_reason) for r in _rows(db, CustomerReferral)}
    assert states["cust-3001"] == ("refused", "limit_reached")


def test_codes_are_unique_per_customer(db: Database) -> None:
    with db.session_factory() as s, s.begin():
        codes = {referrals.code_for(s, cid, NOW) for cid in ("cust-1001", "cust-2001")}
    assert len(codes) == 2 and len(_rows(db, CustomerReferralCode)) == 2
