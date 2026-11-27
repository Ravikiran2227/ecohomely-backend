"""Stage 3 CUS-SUB-001 (contract section 16.1, E-380, C7): AMC / customer subscriptions, pay per visit. SQLite with real
transactions, dev customer-account tokens, Entra-shaped staff tokens and the mock payment provider. Synthetic data
only; no network."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.amc import plans as amc_plans
from app.amc import service as amc
from app.amc.models import CustomerSubscription, CustomerSubscriptionVisit
from app.audit.models import StaffAuditEvent
from app.customers.models import Customer
from app.db.session import Database
from app.jobs.models import Job
from app.payments.models import Payment
from app.pricing import price_book
from app.scheduler import runner
from tests.conftest import bearer, make_settings, production_settings
from tests.gates_support import API, NOW, gates_app, key, reason, seed_staff, who

ON = {"customer_subscriptions_enabled": True, "instant_payments_enabled": True, "instant_pricing_enabled": True,
      "instant_scheduled_booking_enabled": True, "bathroom_cleaning_customer_enabled": True}
CUSTOMER, OTHER = bearer("dev-customer-account:cust-1001"), bearer("dev-customer-account:cust-2001")
BODY: dict[str, Any] = {"plan_code": "bathroom-basic-monthly", "latitude": 17.7231, "longitude": 83.3013,
                        "pincode": "530002", "preferred_weekday": 3, "preferred_window": "morning",
                        "address": "12 Beach Road", "area": "Siripuram"}
BASIC_TOTAL = 49_900 + 8_982  # bathroom-basic v1 PROVISIONAL placeholder + 18% GST
FIRST_VISIT = datetime(2030, 1, 3, 3, 30, tzinfo=UTC)  # NOW is Tue 1 Jan 2030 11:30 IST -> Thu 3 Jan 09:00 IST


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        s.add(Customer(id="cust-2001", name="Other Person", active=True))
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _subscribe(client: TestClient, k: int = 1, headers: dict[str, str] = CUSTOMER, **change: Any) -> Any:
    return client.post(f"{API}/customer/subscriptions", headers={**headers, **key(k)}, json={**BODY, **change})


def _run(db: Database, clock: Clock, **flags: Any) -> dict[str, Any]:
    code, report = runner._amc_visit_create(db, make_settings(**{**ON, **flags}), clock)
    assert code in (0, 1)
    return report


def _rows(db: Database, model: Any, **where: Any) -> list[Any]:
    with db.session_factory() as s:
        rows = list(s.scalars(select(model).filter_by(**where)))
        s.expunge_all()
        return rows


def _kinds(db: Database, subject: str) -> list[str]:
    return [e.kind for e in _rows(db, StaffAuditEvent, subject=subject)]


# --- E-380a plans ------------------------------------------------------------------------------------------------


def test_plans_come_from_configuration_with_the_price_book_price(client: TestClient) -> None:
    got = client.get(f"{API}/customer/subscription-plans?pincode=530002", headers=CUSTOMER)
    assert got.status_code == 200, got.text
    plans = {p["plan_code"]: p for p in got.json()["plans"]}
    assert set(plans) == {"bathroom-basic-monthly", "bathroom-deep-quarterly"} and got.json()["payment"] == "per_visit"
    basic = plans["bathroom-basic-monthly"]
    assert (basic["per_visit_price_minor"], basic["per_visit_advance_minor"], basic["price_status"],
            basic["plan_status"], basic["period"]) == (BASIC_TOTAL, (BASIC_TOTAL + 1) // 2, "provisional",
                                                       "provisional", "monthly")
    assert client.get(f"{API}/customer/subscription-plans?pincode=123", headers=CUSTOMER).status_code == 422


def test_the_routes_are_absent_while_switched_off(db: Database, tmp_path: Path, clock: Clock) -> None:
    off = next(gates_app(db, tmp_path / "kyc2", now=clock, **{**ON, "customer_subscriptions_enabled": False}))
    assert off.get(f"{API}/customer/subscription-plans", headers=CUSTOMER).status_code == 404
    assert off.get(f"{API}/operations/customer-subscriptions", headers=who("io1")).status_code == 404
    tasks = {t.name: t for t in runner.TASKS}
    assert tasks["amc_visit_create"].enabled(make_settings(**ON))
    for flag in ("customer_subscriptions_enabled", "instant_payments_enabled", "instant_scheduled_booking_enabled"):
        assert not tasks["amc_visit_create"].enabled(make_settings(**{**ON, flag: False}))


# --- E-380b subscribe ----------------------------------------------------------------------------------------------


def test_subscribe_creates_an_active_subscription_and_never_takes_an_amount(client: TestClient, db: Database) -> None:
    for money in ("amount_minor", "price", "per_visit_price_minor", "total"):
        refused = _subscribe(client, 9, **{money: 1})
        assert refused.status_code == 422 and reason(refused) == "amount_not_allowed", refused.text
    assert reason(_subscribe(client, 8, plan_code="gold-plan")) == "plan_unknown"
    created = _subscribe(client)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == "active" and body["id"].startswith("cs-") and len(body["next_visits"]) == 3
    visits = [datetime.fromisoformat(v["scheduled_at"]) for v in body["next_visits"]]
    assert visits[0] == FIRST_VISIT
    assert all(v.astimezone(amc.SCHEDULE_TIMEZONE).weekday() == 3 for v in visits)  # the preferred weekday
    assert all(timedelta(days=28) <= b - a <= timedelta(days=36) for a, b in zip(visits, visits[1:]))  # monthly
    again = _subscribe(client)  # the same key and body: the first result, nothing new
    assert again.status_code == 200 and again.json() == body
    assert reason(_subscribe(client, 1, area="Elsewhere")) == "idempotency_key_reused"
    dup = _subscribe(client, 2)  # the same plan and address under a new key
    assert dup.status_code == 409 and reason(dup) == "subscription_exists"
    assert _subscribe(client, 3, plan_code="bathroom-deep-quarterly").status_code == 201  # another plan is fine
    assert _subscribe(client, 4, latitude=17.7300).status_code == 201  # another address is fine
    assert len(_rows(db, CustomerSubscription)) == 3 and "amc.created" in _kinds(db, body["id"])


def test_an_unpriced_plan_cannot_be_taken(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(price_book, "PRICE_BOOK", tuple(e for e in price_book.PRICE_BOOK
                                                        if e.package_id != "bathroom-full-deep"))
    plans = {p["plan_code"]: p for p in client.get(f"{API}/customer/subscription-plans", headers=CUSTOMER).json()[
        "plans"]}
    assert plans["bathroom-deep-quarterly"]["price_status"] == "unpriced"
    assert plans["bathroom-deep-quarterly"]["per_visit_price_minor"] is None
    refused = _subscribe(client, plan_code="bathroom-deep-quarterly")
    assert refused.status_code == 422 and reason(refused) == "plan_not_priced"


# --- E-380c/d own reads, pause, cancel -----------------------------------------------------------------------------


def test_reads_are_own_only_and_pause_and_cancel_follow_the_rules(client: TestClient, db: Database) -> None:
    sub = _subscribe(client).json()["id"]
    assert [s["id"] for s in client.get(f"{API}/customer/subscriptions", headers=CUSTOMER).json()["items"]] == [sub]
    assert client.get(f"{API}/customer/subscriptions", headers=OTHER).json()["items"] == []
    hidden = client.get(f"{API}/customer/subscriptions/{sub}", headers=OTHER)
    assert hidden.status_code == 404 and reason(hidden) == "subscription_not_found"
    assert client.post(f"{API}/customer/subscriptions/{sub}/cancel", headers={**OTHER, **key(50)},
                       json={"reason_code": "moving"}).status_code == 404

    def pause(until: str, k: int) -> Any:
        return client.post(f"{API}/customer/subscriptions/{sub}/pause", headers={**CUSTOMER, **key(k)},
                           json={"until": until})

    assert reason(pause("2030-01-01", 10)) == "pause_until_invalid"  # today (IST) is not after today
    assert reason(pause("2030-06-01", 11)) == "pause_until_invalid"  # over AMC_PAUSE_MAX_DAYS (90)
    paused = pause("2030-02-10", 12)
    assert paused.status_code == 200 and paused.json()["status"] == "paused"
    assert paused.json()["paused_until"] == "2030-02-10"
    assert pause("2030-02-10", 12).json() == paused.json()  # a replay answers the first result
    cancel = client.post(f"{API}/customer/subscriptions/{sub}/cancel", headers={**CUSTOMER, **key(13)},
                         json={"reason_code": "moving"})
    assert cancel.status_code == 200 and cancel.json()["status"] == "cancelled" and cancel.json()["next_visits"] == []
    again = client.post(f"{API}/customer/subscriptions/{sub}/cancel", headers={**CUSTOMER, **key(14)},
                        json={"reason_code": "other"})
    assert again.status_code == 409 and reason(again) == "already_cancelled"
    assert reason(pause("2030-02-20", 15)) == "already_cancelled"
    assert client.post(f"{API}/customer/subscriptions/{sub}/cancel", headers={**CUSTOMER, **key(16)},
                       json={"reason_code": "because"}).status_code == 422  # known reason codes only
    assert _kinds(db, sub) == ["amc.created", "amc.paused", "amc.cancelled"]
    assert _subscribe(client, 17).status_code == 201  # cancelled: the same plan and address may be taken again


# --- the scheduler task -----------------------------------------------------------------------------------------


def test_a_visit_becomes_a_normal_scheduled_paid_booking_seven_days_ahead(client: TestClient, db: Database,
                                                                          clock: Clock) -> None:
    sub = _subscribe(client).json()["id"]
    report = _run(db, clock)
    assert report["failed"] == [] and len(report["created"]) == 1, report
    [job] = _rows(db, Job, id=report["created"][0])
    scheduled = job.scheduled_at if job.scheduled_at.tzinfo else job.scheduled_at.replace(tzinfo=UTC)
    assert (job.customer_id, job.booking_timing, job.status, job.package_id, scheduled) == (
        "cust-1001", "scheduled", "payment_pending", "bathroom-basic", FIRST_VISIT)
    assert job.idempotency_key == f"amc-{sub}-1" and job.total_minor == BASIC_TOTAL  # the frozen price-book price
    [payment] = _rows(db, Payment, job_id=job.id)
    assert (payment.kind, payment.amount_minor, payment.status) == ("advance", (BASIC_TOTAL + 1) // 2, "created")
    again = _run(db, clock)  # nothing twice
    assert {k: again[k] for k in ("resumed", "created", "skipped", "failed")} == {
        "resumed": [], "created": [], "skipped": [], "failed": []}
    detail = client.get(f"{API}/customer/subscriptions/{sub}", headers=CUSTOMER).json()
    assert detail["visits"] == [{"visit_number": 1, "scheduled_at": FIRST_VISIT.isoformat(), "outcome": "created",
                                 "skip_reason": None, "job_id": job.id, "job_status": "payment_pending",
                                 "payment_status": "created"}]
    assert datetime.fromisoformat(detail["next_visits"][0]["scheduled_at"]) > FIRST_VISIT + timedelta(days=27)
    assert "amc.visit_created" in _kinds(db, sub)
    # Never charged automatically: unpaid past the payment window, the existing payment expiry cancels the visit.
    clock.now = NOW + timedelta(minutes=16)
    runner._payment_expiry(db, make_settings(**ON), clock)
    [payment] = _rows(db, Payment, job_id=job.id)
    assert payment.status == "cancelled" and _rows(db, Job, id=job.id)[0].status != "payment_pending"
    assert len(_rows(db, Payment)) == 1  # no second order was ever opened


def test_paused_visits_are_skipped_and_the_subscription_resumes_on_its_date(client: TestClient, db: Database,
                                                                            clock: Clock) -> None:
    sub = _subscribe(client).json()["id"]
    assert client.post(f"{API}/customer/subscriptions/{sub}/pause", headers={**CUSTOMER, **key(2)},
                       json={"until": "2030-01-05"}).status_code == 200
    report = _run(db, clock)  # visit 1 (3 Jan) falls inside the pause
    assert report["skipped"] == [{"subscription_id": sub, "reason": "paused"}] and report["created"] == []
    clock.now = datetime(2030, 1, 5, 0, 0, tzinfo=UTC)  # 5 Jan 05:30 IST: the pause ends today
    report = _run(db, clock)
    assert report["resumed"] == [sub]
    [row] = _rows(db, CustomerSubscription, id=sub)
    assert (row.status, row.paused_until, row.visits_done) == ("active", None, 1)
    assert _kinds(db, sub) == ["amc.created", "amc.paused", "amc.visit_skipped", "amc.resumed"]


def test_a_visit_the_booking_rules_refuse_is_skipped_with_the_reason(client: TestClient, db: Database, clock: Clock,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _subscribe(client).json()["id"]
    monkeypatch.setattr(price_book, "PRICE_BOOK", ())  # the package lost its price after the customer subscribed
    report = _run(db, clock)
    assert report["skipped"] == [{"subscription_id": sub, "reason": "price_unavailable"}], report
    [visit] = _rows(db, CustomerSubscriptionVisit, subscription_id=sub)
    assert (visit.outcome, visit.job_id, visit.skip_reason) == ("skipped", None, "price_unavailable")
    assert _rows(db, Job, customer_id="cust-1001") == []  # nothing half-created


def test_too_late_and_inactive_customers_skip_and_a_provider_failure_retries(client: TestClient, db: Database,
                                                                             clock: Clock,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _subscribe(client).json()["id"]
    from app.payments.provider import MockPaymentProvider, PaymentProviderError

    def broken(*_a: Any, **_k: Any) -> Any:
        raise PaymentProviderError("provider down")

    monkeypatch.setattr(MockPaymentProvider, "create_order", broken)
    report = _run(db, clock)
    assert report["failed"] == [sub] and report["created"] == [] and report["skipped"] == []
    assert _rows(db, CustomerSubscriptionVisit) == [] and _rows(db, Job, customer_id="cust-1001") == []
    monkeypatch.undo()
    clock.now = FIRST_VISIT - timedelta(hours=2)  # after downtime: less than the 4 h scheduled notice is left
    assert _run(db, clock)["skipped"] == [{"subscription_id": sub, "reason": "too_late"}]
    with db.session_factory() as s, s.begin():
        s.get(Customer, "cust-1001").active = False
        row = s.get(CustomerSubscription, sub)
        row.next_visit_at = clock.now + timedelta(days=2)
    assert _run(db, clock)["skipped"] == [{"subscription_id": sub, "reason": "customer_inactive"}]
    assert [v.visit_number for v in _rows(db, CustomerSubscriptionVisit, subscription_id=sub)] == [1, 2]


# --- E-380e staff ------------------------------------------------------------------------------------------------


def test_staff_see_masked_subscriptions_by_department(client: TestClient, db: Database) -> None:
    sub = _subscribe(client).json()["id"]
    for name in ("io1", "fo1", "fa1", "au1", "dh4", "dh7"):
        got = client.get(f"{API}/operations/customer-subscriptions?status=active&pincode=530002", headers=who(name))
        assert got.status_code == 200, (name, got.text)
        [item] = got.json()["items"]
        assert item["id"] == sub and item["customer"] == "Test C." and item["visits_created"] == 0
        assert not {"address", "latitude", "longitude", "customer_id"} & set(item)
    for name in ("cs1", "pm1", "dh2", "vo1"):
        refused = client.get(f"{API}/operations/customer-subscriptions", headers=who(name))
        assert refused.status_code == 403 and reason(refused) == "department_scope", name
    assert client.get(f"{API}/operations/customer-subscriptions?status=cancelled",
                      headers=who("io1")).json()["items"] == []


# --- production refusal ------------------------------------------------------------------------------------------


def test_production_refuses_provisional_plans(monkeypatch: pytest.MonkeyPatch) -> None:
    assert amc_plans.has_provisional_plans()
    with pytest.raises(ValueError, match="CUSTOMER_SUBSCRIPTIONS_ENABLED"):
        production_settings(customer_subscriptions_enabled=True)
    final_price = price_book.PackagePriceEntry("bathroom-basic", 1, "INR", 1, None, "final")
    monkeypatch.setattr(price_book, "PRICE_BOOK", (final_price,))
    plan = amc_plans.AmcPlan("p", "bathroom cleaning", "bathroom-basic", 1, 1, 1, "monthly", "final")
    assert not amc_plans.has_provisional_plans((plan,))
    assert amc_plans.has_provisional_plans((plan, amc_plans.AmcPlan("q", "bathroom cleaning", "bathroom-heavy-duty",
                                                                    1, 1, 1, "monthly", "final")))  # no price
    assert date(2030, 1, 3).weekday() == 3  # the fixture's first visit is a Thursday
