"""Contract 17.2 (coupons; C2, C3): proposal with every amount, two approvals by two different people (offer by the head
of D8, budget by FA, never the proposer), customer validation (one generic answer, rate limit), the booking discount
on the total with the split recomputed and the partner fee untouched, the budget compare-and-set with the automatic stop,
the per-person limit, redemption sync (captured, cancelled before payment, full refund), queue kinds and the flags.
SQLite, mock payment provider; no network."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from app.jobs.models import Job
from app.marketing.coupon_models import CouponAttempt, CouponRedemption, MarketingCoupon
from app.payments.models import Payment
from app.scheduler import runner
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from tests.conftest import make_settings, production_settings
from tests.gates_support import NOW, gates_app, reason, seed_staff, who
from tests.production_auth import TENANT
from tests.test_instant_batch_a import CUSTOMER, OTHER_CUSTOMER, PACKAGE, TOTAL, _verify
from tests.test_t_mkt_agencies import _setup_extra_staff

API = "/api/v1"
OPS = f"{API}/operations"
VALIDATE = f"{API}/customer/coupons/validate"
JOBS = f"{API}/customer/jobs"
ON = {"marketing_enabled": True, "coupons_enabled": True, "bathroom_cleaning_customer_enabled": True,
      "instant_pricing_enabled": True, "instant_payments_enabled": True, "instant_cancellation_enabled": True}
COUPON = {"code": "WELCOME10", "discount_type": "percent", "value": 10, "valid_from": "2029-12-31T00:00:00+00:00",
          "valid_to": "2030-02-01T00:00:00+00:00", "per_person_limit": 1, "total_budget_minor": 100_000,
          "eligible": {"products": ["instant"]}}
DRAFT = {"service_id": "bathroom cleaning", "package_id": "bathroom-full-deep", "quantity": 1}
DISCOUNT = TOTAL * 10 // 100
AFTER = TOTAL - DISCOUNT
ADVANCE_AFTER = (AFTER + 1) // 2


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    _setup_extra_staff(seeded_database)
    from app.customers.models import Customer

    with seeded_database.session_factory() as s, s.begin():
        s.add(Customer(id="cust-2001", name="Second Customer", active=True))
        s.add(StaffMember(id="stf-dhfa", entra_tenant_id=TENANT, entra_object_id="oid-dhfa", display_name="dhfa",
                          active=True))
        s.flush()
        for role in ("dh", "fa"):
            s.add(StaffRoleGrant(id=f"g-dhfa-{role}", staff_id="stf-dhfa", role=role, granted_by="test"))
        s.add(StaffDepartmentAssignment(id="d-dhfa", staff_id="stf-dhfa", department="D8", is_head=True,
                                        granted_by="test"))
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


_keys = iter(range(10_000, 99_999))


def _key() -> dict[str, str]:
    return {"Idempotency-Key": f"coupon-key-{next(_keys)}"}


def _propose(client: TestClient, **change: Any) -> dict[str, Any]:
    made = client.post(f"{OPS}/coupons", headers={**who("mk1"), **_key()}, json={**COUPON, **change})
    assert made.status_code == 201, made.text
    return made.json()


def _decide(client: TestClient, cid: str, name: str, kind: str, decision: str = "approve", **extra: Any) -> Any:
    return client.post(f"{OPS}/coupons/{cid}/decision", headers=who(name),
                       json={"kind": kind, "decision": decision, **extra})


def _live(client: TestClient, **change: Any) -> dict[str, Any]:
    coupon = _propose(client, **change)
    assert _decide(client, coupon["id"], "dh8", "coupon_offer").status_code == 200
    done = _decide(client, coupon["id"], "fa1", "coupon_budget")
    assert done.status_code == 200 and done.json()["status"] == "live", done.text
    return done.json()


def _validate(client: TestClient, code: str = "WELCOME10", headers: dict[str, str] = CUSTOMER) -> Any:
    return client.post(VALIDATE, headers=headers, json={"code": code, "job_draft": DRAFT})


def _book(client: TestClient, code: str | None = "WELCOME10", key: str = "coupon-book-1",
          headers: dict[str, str] = CUSTOMER) -> Any:
    body = {**PACKAGE, **({"coupon_code": code} if code is not None else {})}
    return client.post(JOBS, headers={**headers, "Idempotency-Key": key}, json=body)


def _rows(db: Database, model: Any) -> list[Any]:
    with db.session_factory() as s:
        rows = list(s.query(model))
        s.expunge_all()
        return rows


# --- flags ------------------------------------------------------------------------------------------------------------


def test_flags_default_off_and_production_needs_the_minimum(db: Database, tmp_path: Path, clock: Clock) -> None:
    settings = make_settings()
    assert settings.coupons_enabled is False and settings.coupon_min_payable_minor is None
    off = next(gates_app(db, tmp_path / "kyc2", now=clock, **{**ON, "coupons_enabled": False}))
    assert off.get(f"{OPS}/coupons", headers=who("mk1")).status_code == 404
    assert _validate(off).status_code == 404
    refused = _book(off)  # a code while coupons are off: the same generic refusal
    assert refused.status_code == 422 and reason(refused) == "coupon_not_applicable"
    assert _book(off, code=None).status_code == 201  # without a code nothing changed
    with pytest.raises(ValueError, match="COUPON_MIN_PAYABLE_MINOR"):
        production_settings(coupons_enabled=True)
    assert production_settings(coupons_enabled=True, coupon_min_payable_minor=500).coupons_enabled
    tasks = {t.name: t for t in runner.TASKS}
    assert tasks["coupon_redemption_sync"].enabled(make_settings(**ON))
    assert not tasks["coupon_redemption_sync"].enabled(make_settings(marketing_enabled=True))


# --- proposal and approvals -------------------------------------------------------------------------------------------


def test_proposal_rules(client: TestClient) -> None:
    for name in ("dh8", "fa1", "sm1", "cs1"):
        refused = client.post(f"{OPS}/coupons", headers={**who(name), **_key()}, json=COUPON)
        assert refused.status_code == 403 and reason(refused) == "department_scope", name
    coupon = _propose(client)
    assert (coupon["status"], coupon["spent_minor"], coupon["code"]) == ("proposed", 0, "WELCOME10")
    again = client.post(f"{OPS}/coupons", headers={**who("mk1"), **_key()}, json={**COUPON, "code": "welcome10"})
    assert again.status_code == 409 and reason(again) == "code_exists"
    for change, why in (({"valid_to": COUPON["valid_from"]}, "window_invalid"),
                        ({"value": 101}, "value_invalid"),
                        ({"eligible": {"products": ["regular"]}}, "product_not_enabled"),
                        ({"campaign_id": "cmp-none"}, "campaign_unknown")):
        bad = client.post(f"{OPS}/coupons", headers={**who("mk1"), **_key()}, json={**COUPON, "code": "X1234", **change})
        assert bad.status_code == 422 and reason(bad) == why, why
    replay_key = _key()
    first = client.post(f"{OPS}/coupons", headers={**who("mk1"), **replay_key}, json={**COUPON, "code": "SAME1"})
    second = client.post(f"{OPS}/coupons", headers={**who("mk1"), **replay_key}, json={**COUPON, "code": "SAME1"})
    assert first.status_code == 201 and second.status_code == 200 and first.json()["id"] == second.json()["id"]


def test_two_different_approvers_neither_the_proposer(client: TestClient, db: Database) -> None:
    coupon = _propose(client)
    cid = coupon["id"]
    assert _decide(client, cid, "mk1", "coupon_offer").status_code == 403  # the proposer is not a D8 head
    assert _decide(client, cid, "dh8", "coupon_budget").status_code == 403  # the budget is Finance's
    assert _decide(client, cid, "fa1", "coupon_offer").status_code == 403
    assert _decide(client, cid, "dhfa", "coupon_offer").json()["status"] == "proposed"
    same = _decide(client, cid, "dhfa", "coupon_budget")  # the same person cannot take both decisions
    assert same.status_code == 409 and reason(same) == "separation_of_duties"
    twice = _decide(client, cid, "dh8", "coupon_offer")
    assert twice.status_code == 409 and reason(twice) == "already_decided"
    assert _validate(client).json() == {"valid": False, "reason": "not_applicable"}  # not live yet
    live = _decide(client, cid, "fa1", "coupon_budget").json()
    assert live["status"] == "live" and live["offer_decided_by"] == "stf-dhfa" and live["budget_decided_by"] == "stf-fa1"
    other = _propose(client, code="OTHER20")
    no_reason = _decide(client, other["id"], "fa1", "coupon_budget", decision="reject")
    assert no_reason.status_code == 422 and reason(no_reason) == "reason_required"
    rejected = _decide(client, other["id"], "fa1", "coupon_budget", decision="reject", reason_code="too_costly")
    assert rejected.json()["status"] == "rejected"
    assert _decide(client, other["id"], "dh8", "coupon_offer").status_code == 409
    from app.workspace.catalog import _coupons

    with db.session_factory() as s:
        assert _coupons("coupon_offer")(s, NOW, make_settings(**ON)) == []  # both decided or rejected
        assert _coupons("coupon_budget")(s, NOW, make_settings()) == []  # off: no items
    third = _propose(client, code="THIRD30")
    with db.session_factory() as s:
        [item] = _coupons("coupon_offer")(s, NOW, make_settings(**ON))
        assert (item.department, item.proposer) == ("D8", "stf-mk1") and item.ref == third["id"]


# --- validate and book ------------------------------------------------------------------------------------------------


def test_validate_and_book_with_the_discount(client: TestClient, db: Database) -> None:
    coupon = _live(client)
    assert _book(client, key="coupon-book-novalid").status_code == 422  # never validated: refused
    checked = _validate(client, " welcome10 ")
    assert checked.status_code == 200, checked.text
    assert checked.json() == {"valid": True, "discount_minor": DISCOUNT, "total_after_discount_minor": AFTER,
                              "advance_minor": ADVANCE_AFTER}
    booked = _book(client)
    assert booked.status_code == 201, booked.text
    price = booked.json()["price"]
    assert (price["total_minor"], price["discount_minor"], price["total_after_discount_minor"]) == (
        TOTAL, DISCOUNT, AFTER)
    assert price["advance_minor"] + price["balance_minor"] == AFTER and price["advance_minor"] == ADVANCE_AFTER
    assert booked.json()["payment"]["amount_minor"] == ADVANCE_AFTER
    replay = _book(client)
    assert replay.status_code == 200 and replay.json()["id"] == booked.json()["id"]
    [red] = _rows(db, CouponRedemption)
    assert (red.status, red.discount_minor, red.customer_id) == ("reserved", DISCOUNT, "cust-1001")
    [row] = [c for c in _rows(db, MarketingCoupon) if c.id == coupon["id"]]
    assert row.spent_minor == DISCOUNT
    assert all(len(a.code_sha256) == 64 and "WELCOME" not in a.code_sha256 for a in _rows(db, CouponAttempt))
    plain = _book(client, code=None, key="coupon-book-plain")
    assert "discount_minor" not in plain.json()["price"]  # additive: absent without a coupon
    second = _validate(client)  # per-person limit 1: used
    assert second.json() == {"valid": False, "reason": "not_applicable"}
    refused = _book(client, key="coupon-book-2")
    assert refused.status_code == 422 and reason(refused) == "coupon_not_applicable"
    assert len(_rows(db, CouponRedemption)) == 1


def test_every_refusal_is_generic_and_attempts_are_rate_limited(client: TestClient) -> None:
    _live(client, eligible={"products": ["instant"], "pincodes": ["530002"]})
    for code in ("NOPE1", "WELCOME10"):  # unknown, and a pincode the draft does not name
        assert _validate(client, code).json() == {"valid": False, "reason": "not_applicable"}
    for _ in range(3):
        _validate(client, "NOPE2")
    limited = _validate(client)
    assert limited.status_code == 429 and reason(limited) == "rate_limited"
    assert _validate(client, headers=OTHER_CUSTOMER).status_code == 200  # per customer


def test_budget_exhaustion_stops_the_coupon(client: TestClient, db: Database) -> None:
    coupon = _live(client, total_budget_minor=DISCOUNT + DISCOUNT // 2)
    assert _validate(client).json()["valid"] is True
    assert _book(client).status_code == 201
    [row] = [c for c in _rows(db, MarketingCoupon) if c.id == coupon["id"]]
    assert (row.status, row.stop_reason, row.stopped_by) == ("stopped", "budget_exhausted", "system")
    assert _validate(client, headers=OTHER_CUSTOMER).json()["valid"] is False


def test_a_fixed_discount_never_goes_below_the_minimum_payable(client: TestClient) -> None:
    _live(client, code="BIGFIX", discount_type="fixed", value=TOTAL * 2, total_budget_minor=TOTAL * 3)
    body = _validate(client, "BIGFIX").json()
    assert body["total_after_discount_minor"] == 100 and body["discount_minor"] == TOTAL - 100  # test value 100


def test_stop_and_lists(client: TestClient) -> None:
    coupon = _live(client)
    for name in ("sm1", "fa1"):
        assert client.post(f"{OPS}/coupons/{coupon['id']}/stop", headers=who(name),
                           json={"reason_code": "x"}).status_code == 403
    for name in ("mk1", "dh8", "fa1", "fo1", "au1"):
        assert client.get(f"{OPS}/coupons", headers=who(name)).status_code == 200, name
    assert client.get(f"{OPS}/coupons", headers=who("sm1")).status_code == 403
    stopped = client.post(f"{OPS}/coupons/{coupon['id']}/stop", headers=who("dh8"), json={"reason_code": "ended"})
    assert stopped.json()["status"] == "stopped"
    assert _validate(client).json()["valid"] is False
    assert client.post(f"{OPS}/coupons/{coupon['id']}/stop", headers=who("mk1"),
                       json={"reason_code": "ended"}).status_code == 409


# --- redemption sync --------------------------------------------------------------------------------------------------


def _cancel(db: Database, job_id: str) -> None:
    with db.session_factory() as s, s.begin():
        job = s.get(Job, job_id)
        assert job is not None
        job.status, job.cancelled_at, job.cancellation_reason, job.cancelled_by_type = (
            "cancelled", NOW, "customer_request", "customer")


def test_redemptions_follow_payment_and_cancellation(client: TestClient, db: Database) -> None:
    coupon = _live(client, per_person_limit=5)
    _validate(client)
    paid = _book(client, key="coupon-book-paid").json()
    assert _verify(client, paid["id"], paid["payment"]["provider_order_id"]).status_code == 200
    _validate(client)
    unpaid = _book(client, key="coupon-book-unpaid").json()
    _cancel(db, unpaid["id"])
    listed = client.get(f"{OPS}/coupons/{coupon['id']}/redemptions", headers=who("fa1"))
    assert listed.status_code == 200, listed.text
    body = listed.json()
    states = {i["job_id"]: (i["status"], i["cancel_reason"]) for i in body["items"]}
    assert states == {paid["id"]: ("redeemed", None), unpaid["id"]: ("cancelled", "released_unpaid")}
    assert body["spent_minor"] == DISCOUNT and body["totals_minor"]["redeemed"] == DISCOUNT  # released once
    assert {i["customer"] for i in body["items"]} == {"Test C."}  # masked
    again = client.get(f"{OPS}/coupons/{coupon['id']}/redemptions", headers=who("fa1")).json()
    assert again["spent_minor"] == DISCOUNT  # idempotent: not released twice
    with db.session_factory() as s, s.begin():  # a partial refund keeps the redemption
        for p in s.query(Payment).filter(Payment.job_id == paid["id"]):
            p.status, p.refunded_minor = "partially_refunded", 100
    partial = client.get(f"{OPS}/coupons/{coupon['id']}/redemptions", headers=who("fa1")).json()
    assert {i["job_id"]: i["status"] for i in partial["items"]}[paid["id"]] == "redeemed"
    with db.session_factory() as s, s.begin():  # a full refund cancels it and returns it to the budget (C2)
        for p in s.query(Payment).filter(Payment.job_id == paid["id"]):
            p.status, p.refunded_minor = "refunded", p.amount_minor
    refunded = client.get(f"{OPS}/coupons/{coupon['id']}/redemptions", headers=who("fa1")).json()
    assert {i["job_id"]: i["cancel_reason"] for i in refunded["items"]}[paid["id"]] == "full_refund"
    assert refunded["spent_minor"] == 0
    again = client.get(f"{OPS}/coupons/{coupon['id']}/redemptions", headers=who("fa1")).json()
    assert again["spent_minor"] == 0  # released once


def test_reconciliation_shows_the_coupon_discount_of_the_day(client: TestClient, db: Database) -> None:
    """Project-head decision 19 Nov 2026: the coupon_discount is recorded in coupon_redemptions and reconciliation
    until a general ledger exists."""
    from app.reconciliation.service import coupon_discounts, ist_date

    _live(client)
    _validate(client)
    paid = _book(client).json()
    assert _verify(client, paid["id"], paid["payment"]["provider_order_id"]).status_code == 200
    with db.session_factory() as s:
        assert coupon_discounts(s, ist_date(NOW)) == {"redemptions": 1, "discount_minor": DISCOUNT,
                                                      "returned_on_full_refund_minor": 0}
        assert coupon_discounts(s, ist_date(NOW + timedelta(days=1)))["redemptions"] == 0
    with db.session_factory() as s, s.begin():
        from app.marketing.coupons import sync_redemptions

        for p in s.query(Payment).filter(Payment.job_id == paid["id"]):
            p.status, p.refunded_minor = "refunded", p.amount_minor
        sync_redemptions(s, NOW)
    with db.session_factory() as s:
        assert coupon_discounts(s, ist_date(NOW))["returned_on_full_refund_minor"] == DISCOUNT


def test_the_split_check_holds_in_the_database(client: TestClient, db: Database) -> None:
    from sqlalchemy.exc import IntegrityError

    _live(client)
    _validate(client)
    booked = _book(client).json()
    with pytest.raises(IntegrityError), db.session_factory() as s, s.begin():
        job = s.get(Job, booked["id"])
        job.advance_minor, job.balance_minor = TOTAL - (TOTAL // 2), TOTAL // 2  # ignores the discount
    with pytest.raises(IntegrityError), db.session_factory() as s, s.begin():
        s.get(Job, booked["id"]).discount_minor = TOTAL


def test_the_window_bounds_validation(client: TestClient, clock: Clock) -> None:
    _live(client)
    clock.now = NOW + timedelta(days=60)
    assert _validate(client).json()["valid"] is False
