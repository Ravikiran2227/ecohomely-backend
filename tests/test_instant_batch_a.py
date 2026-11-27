"""Instant Cycle 2 — Migration Batch A: frozen price, payment orders and
attempts (mock provider), webhook signature + idempotency, refunds, job
status v2 (`payment_pending`, `cancelled`, `no_show`) and the cancellation
workflow (policy v1, NO fee active). SQLite (create_all); no network, no
real provider, no credentials."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.cancellations import policy
from app.core.clock import get_now
from app.customers.models import Customer
from app.db.session import Database, real_sqlite_transactions
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.main import create_app
from app.offers.models import JobOffer
from app.payments.models import Payment, PaymentAttempt, PaymentWebhookEvent, Refund
from app.payments.provider import mock_payment_signature, mock_webhook_signature
from app.pricing import price_book
from tests.conftest import bearer, make_settings

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)  # 11:30 IST
SCHEDULED = datetime(2030, 1, 2, 4, 30, tzinfo=UTC)  # 2030-01-02 10:00 IST
CUSTOMER = bearer("dev-customer-account:cust-1001")
OTHER_CUSTOMER = bearer("dev-customer-account:cust-2001")
OPS = bearer("dev-operations:ops-1")
WORKER = bearer("dev:w-1001:vendor_worker")
API = "/api/v1"
JOBS = f"{API}/customer/jobs"
PACKAGE: dict[str, Any] = {
    "service_id": "bathroom cleaning", "package_id": "bathroom-full-deep", "quantity": 1,
    "scheduled_at": "2030-01-02T10:00:00+05:30", "address": "22 Brigade Road", "area": "Ashok Nagar",
    "latitude": 12.9716, "longitude": 77.6070,
}
LEGACY: dict[str, Any] = {
    "service_id": "cleaning", "package_name": "Deep Home Cleaning", "scheduled_at": "2030-01-02T10:00:00+05:30",
    "estimated_duration_minutes": 240, "address": "22 Brigade Road", "area": "Ashok Nagar",
    "latitude": 12.9716, "longitude": 77.6070,
}
# bathroom-full-deep v1 PROVISIONAL placeholder (price_book.py) at the default 18% GST.
SUBTOTAL, GST = 99_900, 17_982
TOTAL = SUBTOTAL + GST
ADVANCE = (TOTAL + 1) // 2  # T-M1b: the order paid at booking is the 50% advance (split rule 50_50_v1)
BALANCE = TOTAL - ADVANCE


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(autouse=True)
def _real_transactions(seeded_database: Database) -> None:
    real_sqlite_transactions(seeded_database.engine)  # F3: reservations are undone with a refused request


@pytest.fixture(autouse=True)
def _customers(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-2001", name="Second Customer", active=True))


def _client(db: Database, clock: Clock, **flags: object) -> Iterator[TestClient]:
    app = create_app(make_settings(bathroom_cleaning_customer_enabled=True, **flags), database=db,
                     auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = clock
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


ALL_ON = {"instant_pricing_enabled": True, "instant_payments_enabled": True, "instant_cancellation_enabled": True}


@pytest.fixture
def on(seeded_database: Database, clock: Clock) -> Iterator[TestClient]:
    yield from _client(seeded_database, clock, **ALL_ON)


@pytest.fixture
def off(seeded_database: Database, clock: Clock) -> Iterator[TestClient]:
    yield from _client(seeded_database, clock)


def _book(client: TestClient, body: dict[str, Any] = PACKAGE, key: str = "batch-a-0001",
          headers: dict[str, str] = CUSTOMER) -> Any:
    return client.post(JOBS, headers={**headers, "Idempotency-Key": key}, json=body)


def _job(db: Database, job_id: str) -> Job:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        session.expunge(job)
        return job


def _rows(db: Database, model: Any, **where: Any) -> list[Any]:
    with db.session_factory() as session:
        rows = list(session.scalars(select(model).filter_by(**where)))
        session.expunge_all()
        return rows


def _events(db: Database, job_id: str) -> list[str]:
    return [e.event_type for e in sorted(_rows(db, JobEvent, job_id=job_id), key=lambda e: e.id)]


def _set(db: Database, job_id: str, **values: Any) -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, job_id)
        assert job is not None
        for name, value in values.items():
            setattr(job, name, value)


def _verify(client: TestClient, job_id: str, order_id: str, payment_id: str = "pay_test_1",
            signature: str | None = None) -> Any:
    return client.post(f"{JOBS}/{job_id}/payment/verify", headers=CUSTOMER, json={
        "provider_order_id": order_id, "provider_payment_id": payment_id,
        "signature": signature if signature is not None else mock_payment_signature(order_id, payment_id)})


def _webhook(client: TestClient, event: dict[str, Any], event_id: str | None = "evt_1",
             signature: str | None = None, provider: str = "mock") -> Any:
    raw = json.dumps(event).encode()
    headers = {"Content-Type": "application/json",
               "X-Razorpay-Signature": signature if signature is not None else mock_webhook_signature(raw)}
    if event_id is not None:
        headers["X-Razorpay-Event-Id"] = event_id
    return client.post(f"{API}/webhooks/{provider}", content=raw, headers=headers)


def _captured_event(order_id: str, payment_id: str = "pay_test_1", amount: int = ADVANCE) -> dict[str, Any]:
    return {"entity": "event", "event": "payment.captured", "contains": ["payment"], "payload": {"payment": {
        "entity": {"id": payment_id, "order_id": order_id, "amount": amount, "currency": "INR",
                   "status": "captured"}}}}


def _paid_booking(client: TestClient, key: str = "batch-a-paid") -> dict[str, Any]:
    created = _book(client, key=key).json()
    assert _verify(client, created["id"], created["payment"]["provider_order_id"]).status_code == 200
    return created


# --- Flags --------------------------------------------------------------------------------------------


def test_flags_default_off() -> None:
    settings = make_settings()
    assert settings.instant_payments_enabled is False and settings.instant_cancellation_enabled is False


def test_payments_need_pricing() -> None:
    with pytest.raises(ValidationError, match="INSTANT_PAYMENTS_ENABLED needs INSTANT_PRICING_ENABLED"):
        make_settings(instant_payments_enabled=True)


def test_production_payments_need_razorpay() -> None:
    from tests.conftest import production_settings

    with pytest.raises(ValidationError):
        production_settings(instant_payments_enabled=True, instant_pricing_enabled=True)


def test_no_cancellation_fee_is_active() -> None:
    assert policy.FEE_ACTIVE is False
    assert policy.fee_minor(late=True, paid_minor=TOTAL) == 0
    assert policy.free_until(SCHEDULED) == SCHEDULED - timedelta(hours=2)


@pytest.mark.parametrize("method,path", [
    ("get", "/customer/jobs/job-1/payment"), ("post", "/customer/jobs/job-1/payment/verify"),
    ("get", "/customer/jobs/job-1/cancellation"), ("post", "/customer/jobs/job-1/cancel"),
    ("post", "/webhooks/mock"), ("get", "/dev/operations/payments"),
    ("post", "/dev/operations/payments/p-1/refunds"), ("post", "/dev/operations/jobs/job-1/cancel"),
    ("post", "/dev/operations/jobs/job-1/no-show"),
])
def test_flags_off_routes_do_not_exist(off: TestClient, method: str, path: str) -> None:
    assert getattr(off, method)(f"{API}{path}", headers=CUSTOMER).status_code == 404


def test_flags_off_booking_is_unchanged(off: TestClient, seeded_database: Database) -> None:
    body = _book(off).json()
    assert body["status"] == "requested"
    assert "price" not in body and "payment" not in body
    job = _job(seeded_database, body["id"])
    assert job.total_minor is None and job.cancel_free_until is None
    assert _events(seeded_database, body["id"]) == ["requested"]
    detail = off.get(f"{JOBS}/{body['id']}", headers=CUSTOMER).json()
    assert not {"price", "payment", "cancellation"} & set(detail)


# --- Frozen price -------------------------------------------------------------------------------------


def test_pricing_on_freezes_the_quote_on_the_job(seeded_database: Database, clock: Clock) -> None:
    client = next(_client(seeded_database, clock, instant_pricing_enabled=True))
    body = _book(client).json()
    assert body["status"] == "requested" and "payment" not in body
    assert body["price"] == {"currency": "INR", "subtotal_minor": SUBTOTAL, "gst_rate_bps": 1800, "gst_minor": GST,
                             "total_minor": TOTAL, "status": "provisional", "advance_minor": ADVANCE,
                             "balance_minor": BALANCE, "split_rule": "50_50_v1"}
    job = _job(seeded_database, body["id"])
    assert (job.price_book_version, job.price_status, job.total_minor) == (
        price_book.PRICE_BOOK_VERSION, "provisional", TOTAL)


def test_the_frozen_price_never_changes_with_the_book(on: TestClient, seeded_database: Database,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    body = _book(on).json()
    monkeypatch.setattr(price_book, "PRICE_BOOK", tuple(
        price_book.PackagePriceEntry(e.package_id, e.version, e.currency, e.base_minor * 2, None, e.status)
        for e in price_book.PRICE_BOOK))
    assert on.get(f"{JOBS}/{body['id']}", headers=CUSTOMER).json()["price"]["total_minor"] == TOTAL


def test_four_service_bookings_have_no_price_or_payment(on: TestClient, seeded_database: Database) -> None:
    body = _book(on, body=LEGACY).json()
    assert body["status"] == "requested" and "price" not in body and "payment" not in body
    assert _rows(seeded_database, Payment, job_id=body["id"]) == []


def test_price_columns_are_all_or_none_and_consistent(seeded_database: Database) -> None:
    for values in ({"total_minor": 1}, {"price_book_version": "v", "price_status": "final", "subtotal_minor": 10,
                                        "gst_rate_bps": 1800, "gst_minor": 2, "total_minor": 13,
                                        "price_currency": "INR"}):
        with pytest.raises(IntegrityError):
            _set(seeded_database, "job-1005", **values)


# --- Payment order and checkout -----------------------------------------------------------------------


def test_payments_on_creates_payment_pending_with_an_order(on: TestClient, seeded_database: Database) -> None:
    response = _book(on)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "payment_pending"
    payment = body["payment"]
    assert payment["provider"] == "mock" and payment["key_id"] == "mock_key_id"
    assert payment["amount_minor"] == ADVANCE and payment["currency"] == "INR" and payment["status"] == "created"
    assert payment["provider_order_id"].startswith("order_mock_")
    assert _events(seeded_database, body["id"]) == ["payment_pending"]
    detail = on.get(f"{JOBS}/{body['id']}", headers=CUSTOMER).json()
    assert detail["stage"]["code"] == "awaiting_payment"
    assert detail["payment"] == {"status": "created", "kind": "advance", "amount_minor": ADVANCE, "refunded_minor": 0, "currency": "INR"}
    timeline = on.get(f"{JOBS}/{body['id']}/timeline", headers=CUSTOMER).json()["items"]
    assert [i["code"] for i in timeline] == ["booking_created"]


def test_replay_returns_the_same_order(on: TestClient, seeded_database: Database) -> None:
    first, again = _book(on), _book(on)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["payment"]["provider_order_id"] == first.json()["payment"]["provider_order_id"]
    assert len(_rows(seeded_database, Payment)) == 1


def test_payment_pending_is_never_validated(on: TestClient) -> None:
    job_id = _book(on).json()["id"]
    response = on.post(f"{API}/dev/operations/jobs/{job_id}/validate", headers=OPS)
    assert response.status_code == 409
    assert response.json()["error"]["details"]["current_status"] == "payment_pending"


def test_unpriced_package_is_refused_with_payments_on(on: TestClient, monkeypatch: pytest.MonkeyPatch,
                                                      seeded_database: Database) -> None:
    monkeypatch.setattr(price_book, "PRICE_BOOK", ())
    response = _book(on)
    assert response.status_code == 422 and response.json()["error"]["details"][0]["type"] == "price_unavailable"
    assert _rows(seeded_database, Job, package_id="bathroom-full-deep") == []


def test_provider_failure_creates_nothing(on: TestClient, monkeypatch: pytest.MonkeyPatch,
                                          seeded_database: Database) -> None:
    from app.payments.provider import MockPaymentProvider, PaymentProviderError

    def down(*_: Any, **__: Any) -> Any:
        raise PaymentProviderError("down")

    monkeypatch.setattr(MockPaymentProvider, "create_order", down)
    response = _book(on)
    assert response.status_code == 503, response.text
    assert _rows(seeded_database, Job, package_id="bathroom-full-deep") == [] and _rows(seeded_database, Payment) == []


def test_checkout_verify_captures_and_requests_the_job(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    order = created["payment"]["provider_order_id"]
    response = _verify(on, created["id"], order)
    assert response.status_code == 200, response.text
    assert response.json()["outcome"] == "captured"
    assert response.json()["booking"]["stage"]["code"] == "request_received"
    job = _job(seeded_database, created["id"])
    assert job.status == "requested"
    assert _events(seeded_database, created["id"]) == ["payment_pending", "payment_captured"]
    [payment] = _rows(seeded_database, Payment, job_id=created["id"])
    assert (payment.status, payment.provider_payment_id) == ("captured", "pay_test_1")
    view = on.get(f"{JOBS}/{created['id']}/payment", headers=CUSTOMER).json()
    assert view["payment"]["status"] == "captured" and view["checkout"] is None
    # Replay: recorded as a duplicate, nothing changes.
    assert _verify(on, created["id"], order).json()["outcome"] == "duplicate"
    assert [a.outcome for a in _rows(seeded_database, PaymentAttempt)] == ["captured", "duplicate"]
    # Ops can now validate it (the existing intake path).
    timeline = on.get(f"{JOBS}/{created['id']}/timeline", headers=CUSTOMER).json()["items"]
    assert [i["code"] for i in timeline] == ["booking_created", "payment_received"]


def test_invalid_signature_is_refused_and_recorded(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    response = _verify(on, created["id"], created["payment"]["provider_order_id"], signature="0" * 64)
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["type"] == "signature_invalid"
    assert _job(seeded_database, created["id"]).status == "payment_pending"
    [attempt] = _rows(seeded_database, PaymentAttempt)
    assert (attempt.outcome, attempt.signature_verified) == ("signature_invalid", False)


def test_another_bookings_order_is_refused(on: TestClient) -> None:
    created = _book(on).json()
    response = _verify(on, created["id"], "order_mock_other")
    assert response.status_code == 422 and response.json()["error"]["details"][0]["type"] == "order_mismatch"


def test_payment_routes_enforce_ownership(on: TestClient) -> None:
    job_id = _book(on).json()["id"]
    assert on.get(f"{JOBS}/{job_id}/payment", headers=OTHER_CUSTOMER).status_code == 403
    assert on.get(f"{JOBS}/job-missing/payment", headers=CUSTOMER).status_code == 404
    assert on.get(f"{JOBS}/{job_id}/payment", headers=OPS).status_code in (401, 403)


def test_a_booking_without_payment_has_nothing_to_verify(on: TestClient) -> None:
    job_id = _book(on, body=LEGACY).json()["id"]
    assert _verify(on, job_id, "order_x").status_code == 409


# --- Webhooks -----------------------------------------------------------------------------------------


def test_webhook_captures_once_and_is_idempotent(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    event = _captured_event(created["payment"]["provider_order_id"])
    first = _webhook(on, event)
    assert first.status_code == 200 and first.json() == {"status": "processed"}
    assert _job(seeded_database, created["id"]).status == "requested"
    again = _webhook(on, event)  # redelivery, same event id
    assert again.json() == {"status": "duplicate"}
    assert len(_rows(seeded_database, PaymentWebhookEvent)) == 1
    assert [a.outcome for a in _rows(seeded_database, PaymentAttempt)] == ["captured"]
    # A different event for the same payment (e.g. order.paid) is a recorded duplicate.
    assert _webhook(on, event, event_id="evt_2").json() == {"status": "processed"}
    assert [a.outcome for a in _rows(seeded_database, PaymentAttempt)] == ["captured", "duplicate"]


def test_webhook_signature_is_required(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    event = _captured_event(created["payment"]["provider_order_id"])
    assert _webhook(on, event, signature="bad").status_code == 401
    raw = json.dumps(event).encode()
    assert on.post(f"{API}/webhooks/mock", content=raw).status_code == 401
    assert _rows(seeded_database, PaymentWebhookEvent) == [] and _rows(seeded_database, PaymentAttempt) == []
    assert _job(seeded_database, created["id"]).status == "payment_pending"


def test_webhook_amount_mismatch_never_captures(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    assert _webhook(on, _captured_event(created["payment"]["provider_order_id"], amount=1)).status_code == 200
    assert _job(seeded_database, created["id"]).status == "payment_pending"
    assert [a.outcome for a in _rows(seeded_database, PaymentAttempt)] == ["amount_mismatch"]


def test_webhook_unknown_order_and_event_are_ignored(on: TestClient) -> None:
    assert _webhook(on, _captured_event("order_unknown")).json() == {"status": "ignored"}
    assert _webhook(on, {"event": "account.updated", "payload": {}}, event_id="evt_9").json() == {"status": "ignored"}
    assert _webhook(on, _captured_event("order_unknown"), provider="razorpay").status_code == 404


def test_webhook_payment_failed_is_recorded(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    event = {"event": "payment.failed", "payload": {"payment": {"entity": {
        "id": "pay_fail_1", "order_id": created["payment"]["provider_order_id"], "error_code": "BAD_REQUEST_ERROR"}}}}
    assert _webhook(on, event).json() == {"status": "processed"}
    [attempt] = _rows(seeded_database, PaymentAttempt)
    assert (attempt.outcome, attempt.error_code) == ("failed", "BAD_REQUEST_ERROR")
    assert _job(seeded_database, created["id"]).status == "payment_pending"


def test_webhook_without_event_id_dedupes_on_the_body(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    event = _captured_event(created["payment"]["provider_order_id"])
    assert _webhook(on, event, event_id=None).json() == {"status": "processed"}
    assert _webhook(on, event, event_id=None).json() == {"status": "duplicate"}


# --- Customer cancellation ----------------------------------------------------------------------------


def test_cancel_unpaid_booking_cancels_the_order(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    terms = on.get(f"{JOBS}/{created['id']}/cancellation", headers=CUSTOMER).json()
    assert terms["cancellable"] is True and terms["paid_minor"] == 0 and terms["refund_minor"] == 0
    response = on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER, json={"reason": "change_of_plans"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stage"]["code"] == "cancelled"
    assert body["cancellation"]["reason"] == "change_of_plans" and body["cancellation"]["fee_minor"] == 0
    assert body["payment"]["status"] == "cancelled"
    assert _events(seeded_database, created["id"]) == ["payment_pending", "cancelled"]
    # Idempotent.
    assert on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER,
                   json={"reason": "change_of_plans"}).status_code == 200
    assert _events(seeded_database, created["id"]) == ["payment_pending", "cancelled"]


def test_late_capture_after_cancellation_is_refunded(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER, json={"reason": "booked_by_mistake"})
    assert _webhook(on, _captured_event(created["payment"]["provider_order_id"])).status_code == 200
    [payment] = _rows(seeded_database, Payment)
    assert (payment.status, payment.refunded_minor) == ("refunded", ADVANCE)
    [refund] = _rows(seeded_database, Refund)
    assert (refund.reason, refund.requested_by_type, refund.status) == ("late_capture", "system", "processed")
    assert _job(seeded_database, created["id"]).status == "cancelled"


def test_cancel_paid_booking_refunds_in_full_without_fee(on: TestClient, seeded_database: Database,
                                                         clock: Clock) -> None:
    created = _paid_booking(on)
    clock.now = SCHEDULED - timedelta(hours=1)  # inside the 2-hour window: LATE, but no fee is active
    terms = on.get(f"{JOBS}/{created['id']}/cancellation", headers=CUSTOMER).json()
    assert terms == {"booking_id": created["id"], "cancellable": True, "blocked_reason": None, "policy_version": 1,
                     "free_until": "2030-01-02T02:30:00+00:00", "late": True, "fee_active": False, "fee_minor": 0,
                     "paid_minor": ADVANCE, "refund_minor": ADVANCE, "currency": "INR"}
    body = on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER, json={"reason": "schedule_conflict"}).json()
    assert body["payment"] == {"status": "refunded", "kind": "advance", "amount_minor": ADVANCE, "refunded_minor": ADVANCE, "currency": "INR"}
    [refund] = _rows(seeded_database, Refund)
    assert (refund.amount_minor, refund.reason, refund.requested_by_type, refund.requested_by_id) == (
        ADVANCE, "cancellation", "customer", "cust-1001")
    job = _job(seeded_database, created["id"])
    assert (job.status, job.cancellation_fee_minor, job.cancelled_by_type, job.cancellation_policy_version) == (
        "cancelled", 0, "customer", 1)
    [event] = [e for e in _rows(seeded_database, JobEvent, job_id=created["id"]) if e.event_type == "cancelled"]
    assert event.details == {"reason": "schedule_conflict", "late": True, "fee_minor": 0, "refund_minor": ADVANCE}


def test_customer_cannot_cancel_after_the_visit_started(on: TestClient, seeded_database: Database) -> None:
    created = _paid_booking(on)
    _set(seeded_database, created["id"], status="en_route", assigned_worker_id="w-1001")
    terms = on.get(f"{JOBS}/{created['id']}/cancellation", headers=CUSTOMER).json()
    assert (terms["cancellable"], terms["blocked_reason"]) == (False, "service_started")
    response = on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER, json={"reason": "other"})
    assert response.status_code == 409 and response.json()["error"]["details"]["reason"] == "service_started"
    assert _rows(seeded_database, Refund) == []


def test_customer_cancel_validates_owner_and_reason(on: TestClient) -> None:
    job_id = _book(on).json()["id"]
    assert on.post(f"{JOBS}/{job_id}/cancel", headers=OTHER_CUSTOMER, json={"reason": "other"}).status_code == 403
    assert on.post(f"{JOBS}/{job_id}/cancel", headers=CUSTOMER, json={"reason": "free text"}).status_code == 422
    assert on.post(f"{JOBS}/{job_id}/cancel", headers=CUSTOMER, json={"reason": "other", "x": 1}).status_code == 422


def test_new_bookings_freeze_the_cancellation_policy(on: TestClient, seeded_database: Database) -> None:
    job = _job(seeded_database, _book(on, body=LEGACY).json()["id"])
    assert job.cancellation_policy_version == 1
    assert job.cancel_free_until.replace(tzinfo=UTC) == SCHEDULED - timedelta(hours=2)


# --- Operations cancellation, no-show, refunds --------------------------------------------------------


def test_ops_cancel_withdraws_the_pending_offer_and_refunds(on: TestClient, seeded_database: Database) -> None:
    created = _paid_booking(on)
    _set(seeded_database, created["id"], status="offered")
    with seeded_database.session_factory() as session, session.begin():
        session.add(JobOffer(id="offer-b-1", job_id=created["id"], worker_id="w-1001", offered_at=NOW,
                             expires_at=NOW + timedelta(minutes=30), status="pending", priority="normal"))
    response = on.post(f"{API}/dev/operations/jobs/{created['id']}/cancel", headers=OPS,
                       json={"reason": "no_professional_available"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "cancelled" and body["cancellation"]["cancelled_by"] == "operations"
    assert body["payment_status"] == "refunded"
    [offer] = _rows(seeded_database, JobOffer, id="offer-b-1")
    assert offer.status == "cancelled"
    [refund] = _rows(seeded_database, Refund)
    assert (refund.requested_by_type, refund.requested_by_id, refund.amount_minor) == ("operations", "ops-1", ADVANCE)
    [event] = [e for e in _rows(seeded_database, JobEvent, job_id=created["id"]) if e.event_type == "cancelled"]
    assert event.actor_type == "system" and event.details["requested_by"] == "ops-1"


def test_accepted_job_cancelled_shows_cancelled_to_its_worker(on: TestClient, seeded_database: Database) -> None:
    created = _paid_booking(on)
    _set(seeded_database, created["id"], status="accepted", assigned_worker_id="w-1001")
    assert on.post(f"{API}/dev/operations/jobs/{created['id']}/cancel", headers=OPS,
                   json={"reason": "customer_request"}).status_code == 200
    mine = on.get(f"{API}/worker/jobs/{created['id']}", headers=WORKER)
    assert mine.status_code == 200 and mine.json()["status"] == "cancelled"
    assert mine.json()["payment_status"] == "refunded"
    assert on.post(f"{API}/worker/jobs/{created['id']}/start-journey", headers=WORKER).status_code == 409


def test_worker_sees_paid_online(on: TestClient, seeded_database: Database) -> None:
    created = _paid_booking(on)
    _set(seeded_database, created["id"], status="accepted", assigned_worker_id="w-1001")
    assert on.get(f"{API}/worker/jobs/{created['id']}", headers=WORKER).json()["payment_status"] == "captured"
    legacy = on.get(f"{API}/worker/jobs/job-1001", headers=WORKER).json()
    assert "payment_status" not in legacy


def test_no_show_only_from_en_route_or_arrived(on: TestClient, seeded_database: Database) -> None:
    created = _paid_booking(on)
    url = f"{API}/dev/operations/jobs/{created['id']}/no-show"
    assert on.post(url, headers=OPS).status_code == 409
    _set(seeded_database, created["id"], status="arrived", assigned_worker_id="w-1001")
    body = on.post(url, headers=OPS).json()
    assert body["status"] == "no_show" and body["no_show_at"] == NOW.isoformat()
    assert _rows(seeded_database, Refund) == []  # no automatic refund: an Owner decision
    detail = on.get(f"{JOBS}/{created['id']}", headers=CUSTOMER).json()
    assert detail["stage"]["code"] == "missed" and detail["professional"]["first_name"] == "Ravi"


def test_ops_refunds_are_bounded_and_idempotent(on: TestClient, seeded_database: Database) -> None:
    created = _paid_booking(on)
    [payment] = _rows(seeded_database, Payment)
    url = f"{API}/dev/operations/payments/{payment.id}/refunds"

    def refund(amount: int, key: str, reason: str = "goodwill") -> Any:
        return on.post(url, headers={**OPS, "Idempotency-Key": key}, json={"amount_minor": amount, "reason": reason})

    first = refund(10_000, "refund-0001")
    assert first.status_code == 201, first.text
    assert refund(10_000, "refund-0001").json()["id"] == first.json()["id"]  # replay
    assert refund(5_000, "refund-0001").status_code == 409  # same key, different refund
    assert refund(10_000, "refund-0002").status_code == 201  # a second equal partial refund
    assert refund(TOTAL, "refund-0003").status_code == 409  # exceeds the refundable balance
    assert refund(1, "refund-0004", reason="cancellation").status_code == 422  # system-only reason
    view = on.get(f"{API}/dev/operations/jobs/{created['id']}/payment", headers=OPS).json()
    assert (view["status"], view["refunded_minor"], view["refundable_minor"]) == (
        "partially_refunded", 20_000, ADVANCE - 20_000)
    assert len(view["refunds"]) == 2 and [a["outcome"] for a in view["attempts"]] == ["captured"]
    page = on.get(f"{API}/dev/operations/payments?status=partially_refunded", headers=OPS).json()
    assert page["total"] == 1 and page["items"][0]["id"] == payment.id
    # Cancelling refunds only what is left.
    on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER, json={"reason": "other"})
    assert _rows(seeded_database, Payment)[0].refunded_minor == ADVANCE


def test_ops_refund_of_an_unpaid_order_is_refused(on: TestClient, seeded_database: Database) -> None:
    _book(on)
    [payment] = _rows(seeded_database, Payment)
    response = on.post(f"{API}/dev/operations/payments/{payment.id}/refunds",
                       headers={**OPS, "Idempotency-Key": "rf-x-0001"}, json={"amount_minor": 1, "reason": "other"})
    assert response.status_code == 409


def test_pending_refund_settled_by_webhook(on: TestClient, seeded_database: Database,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    from app.payments.provider import MockPaymentProvider, ProviderRefund

    created = _paid_booking(on)
    monkeypatch.setattr(MockPaymentProvider, "create_refund", lambda self, payment_id, amount, receipt=None:
                        ProviderRefund(id="rfnd_pending_1", payment_id=payment_id, amount_minor=amount,
                                       status="pending"))
    on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER, json={"reason": "other"})
    assert _rows(seeded_database, Refund)[0].status == "pending"
    failed = {"event": "refund.failed", "payload": {"refund": {"entity": {"id": "rfnd_pending_1"}}}}
    assert _webhook(on, failed, event_id="evt_rf").json() == {"status": "processed"}
    [payment] = _rows(seeded_database, Payment)
    assert (payment.status, payment.refunded_minor, _rows(seeded_database, Refund)[0].status) == (
        "captured", 0, "failed")


def test_ops_job_response_carries_price_and_cancellation(on: TestClient) -> None:
    created = _book(on).json()
    on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER, json={"reason": "other"})
    body = on.get(f"{API}/dev/operations/jobs/{created['id']}", headers=OPS).json()
    assert body["price"]["total_minor"] == TOTAL and body["cancellation"]["cancelled_by"] == "customer"
    legacy = on.get(f"{API}/dev/operations/jobs/job-1001", headers=OPS).json()
    assert not {"price", "cancellation", "no_show_at", "payment_status"} & set(legacy)


def test_cancelled_bookings_do_not_block_account_deletion(on: TestClient) -> None:
    before = on.get(f"{API}/customer/account/deletion", headers=CUSTOMER).json()["active_bookings"]
    created = _book(on).json()
    assert on.get(f"{API}/customer/account/deletion", headers=CUSTOMER).json()["active_bookings"] == before + 1
    on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER, json={"reason": "other"})
    assert on.get(f"{API}/customer/account/deletion", headers=CUSTOMER).json()["active_bookings"] == before
