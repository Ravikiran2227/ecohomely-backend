"""Stage 3 FIN-PAY-006 (contract section 16.2, C8; T2-85..T2-87): Regular online payment on the 05 side. SQLite with real
transactions; the dev service token (Functions emulator), dev customer-account tokens, Entra-shaped staff tokens and
the mock payment provider. Synthetic data only; no network."""

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.payments.provider import mock_payment_signature, mock_webhook_signature
from app.regular_pay.models import RegularPaymentEvent, RegularPaymentOrder
from app.regular_rm.models import RegularRmBooking
from tests.conftest import bearer
from tests.gates_support import API, NOW, gates_app, key, reason, seed_staff, who

ON = {"regular_online_payment_enabled": True, "instant_payments_enabled": True, "instant_pricing_enabled": True,
      "internal_service_auth_provider": "dev"}
SERVICE = bearer("dev-service:ecohomely-functions")
OWNER, OTHER = "uid-c1", "uid-c2"


def customer(uid: str) -> dict[str, str]:
    return bearer(f"dev-customer-account:{uid}")


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> Any:
        return self.now


def _rm(booking: str, status: str = "completed", payment: str = "unpaid", total: int = 50_000,
        extra: str | None = None, source: str = "server", uid: str = OWNER) -> RegularRmBooking:
    return RegularRmBooking(booking_id=booking, seq=5, last_event_id=f"rb-{booking}-5", last_action="complete",
                            occurred_at=NOW - timedelta(hours=1), customer_uid=uid, partner_uid="uid-p1",
                            status=status, profession="Plumber", city="Visakhapatnam", price_source=source,
                            amount_minor=total, total_minor=total, payment_status=payment,
                            additional_work_status=extra, received_at=NOW - timedelta(hours=1))


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        s.add_all([_rm("rb-done"), _rm("rb-paid", payment="paid"), _rm("rb-cancel", status="cancelled"),
                   _rm("rb-legacy", source="legacy"), _rm("rb-extra", extra="requested"),
                   _rm("rb-other", uid=OTHER), _rm("rb-working", status="working")])
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _order(client: TestClient, k: int, booking: str = "rb-done", uid: str = OWNER, amount: int = 50_000,
           **extra: Any) -> Any:
    return client.post(f"{API}/internal/regular/orders", headers={**SERVICE, **key(k)},
                       json={"booking_id": booking, "customer_uid": uid, "amount_minor": amount, **extra})


def _verify(client: TestClient, order: dict[str, Any], payment_id: str = "pay_rg_1", uid: str = OWNER,
            signature: str | None = None) -> Any:
    po = order["provider_order_id"]
    return client.post(f"{API}/customer/regular/orders/{order['order_id']}/verify", headers=customer(uid), json={
        "provider_order_id": po, "provider_payment_id": payment_id,
        "signature": signature if signature is not None else mock_payment_signature(po, payment_id)})


def _webhook(client: TestClient, provider_order: str, payment_id: str, amount: int, event_id: str) -> Any:
    raw = json.dumps({"entity": "event", "event": "payment.captured", "contains": ["payment"], "payload": {
        "payment": {"entity": {"id": payment_id, "order_id": provider_order, "amount": amount, "currency": "INR",
                               "status": "captured"}}}}).encode()
    return client.post(f"{API}/webhooks/mock", content=raw, headers={
        "Content-Type": "application/json", "X-Razorpay-Signature": mock_webhook_signature(raw),
        "X-Razorpay-Event-Id": event_id})


def _events(client: TestClient, after: str = "") -> dict[str, Any]:
    answer = client.get(f"{API}/internal/regular/payment-events", headers=SERVICE, params={"after": after})
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_the_routes_are_absent_while_off(db: Database, tmp_path: Path) -> None:
    for off in gates_app(db, tmp_path / "kyc", **{**ON, "regular_online_payment_enabled": False}):
        assert _order(off, 1).status_code == 404
        assert off.get(f"{API}/internal/regular/payment-events", headers=SERVICE).status_code == 404
        assert off.get(f"{API}/operations/regular/payments", headers=who("fo1")).status_code == 404


def test_an_order_is_server_amount_reserve_first_and_idempotent(client: TestClient, db: Database,
                                                                clock: Clock) -> None:
    assert client.post(f"{API}/internal/regular/orders", headers={**SERVICE, **key(1)},
                       json={"booking_id": "rb-done", "customer_uid": OWNER}).status_code == 422  # amount required
    assert client.post(f"{API}/internal/regular/orders", headers=key(1), json={}).status_code == 401  # service only
    assert _order(client, 1, amount=0).status_code == 422
    first = _order(client, 1)
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["amount_minor"] == 50_000 and body["currency"] == "INR" and body["reused"] is False
    assert body["expires_at"] == (NOW + timedelta(minutes=15)).isoformat() and body["key_id"] == "mock_key_id"
    assert _order(client, 1).json() == body  # same key: the same answer
    again = _order(client, 2)
    assert again.status_code == 200 and again.json()["order_id"] == body["order_id"] and again.json()["reused"] is True
    assert reason(_order(client, 3, amount=60_000)) == "booking_not_payable"  # open order, other amount
    clock.now = NOW + timedelta(minutes=16)
    fresh = _order(client, 4)
    assert fresh.status_code == 201 and fresh.json()["order_id"] != body["order_id"]
    with db.session_factory() as s:
        states = sorted(o.status for o in s.scalars(select(RegularPaymentOrder)))
    assert states == ["created", "expired"]


@pytest.mark.parametrize(("booking", "why"), [
    ("rb-paid", "paid"), ("rb-cancel", "not_completed"), ("rb-legacy", "not_server_priced"),
    ("rb-extra", "additional_work_pending"), ("rb-other", "not_participant")])
def test_the_read_model_refuses_what_it_proves_wrong(client: TestClient, booking: str, why: str) -> None:
    refused = _order(client, 1, booking=booking)
    assert refused.status_code == 409 and refused.json()["error"]["details"]["why"] == why


def test_amount_check_only_on_a_completed_snapshot(client: TestClient) -> None:
    mismatch = _order(client, 1, amount=49_999)
    assert mismatch.status_code == 409 and mismatch.json()["error"]["details"]["why"] == "amount_mismatch"
    assert _order(client, 2, booking="rb-working", amount=49_999).status_code == 201  # snapshot may lag: callable wins
    assert _order(client, 3, booking="rb-unknown", amount=12_345).status_code == 201  # not in the read model yet


def test_verify_captures_once_and_feeds_the_outbox(client: TestClient, db: Database) -> None:
    order = _order(client, 1).json()
    assert _verify(client, order, uid=OTHER).status_code == 404  # another customer's order
    bad = _verify(client, order, signature="00" * 32)
    assert bad.status_code == 422
    taken = _verify(client, order)
    assert taken.status_code == 200 and taken.json() == {"order_id": order["order_id"], "status": "captured",
                                                         "outcome": "captured", "booking_id": "rb-done"}
    assert _verify(client, order).json()["outcome"] == "duplicate"
    assert reason(_verify(client, order, payment_id="pay_rg_2")) == "already_captured"
    assert reason(_order(client, 2)) == "already_captured"
    page = _events(client)
    assert page["events"] == [{"event_id": "rpe-1", "type": "regular.payment_captured", "booking_id": "rb-done",
                               "order_id": order["order_id"], "amount_minor": 50_000, "captured_at": NOW.isoformat()}]
    assert page["next_cursor"] == "1" and _events(client, "1") == {"events": [], "next_cursor": "1"}
    kinds = []
    with db.session_factory() as s:
        kinds = sorted(e.kind for e in s.scalars(select(StaffAuditEvent).where(StaffAuditEvent.kind.like("regular.%"))))
    assert kinds == ["regular.captured", "regular.order_created", "regular.signature_invalid"]


def test_a_pending_capture_and_an_expired_order(client: TestClient, clock: Clock) -> None:
    order = _order(client, 1).json()
    pending = _verify(client, order, payment_id="pay_authorized_1")
    assert pending.json()["outcome"] == "capture_pending" and pending.json()["status"] == "created"
    clock.now = NOW + timedelta(minutes=20)
    assert reason(_verify(client, order, payment_id="pay_authorized_2")) == "order_expired"
    late = _verify(client, order, payment_id="pay_late_1")  # captured by the provider: the money was taken
    assert late.json()["outcome"] == "captured"


def test_the_webhook_captures_and_checks_the_amount(client: TestClient, db: Database) -> None:
    order = _order(client, 1).json()
    assert _webhook(client, order["provider_order_id"], "pay_wh_bad", 100, "evt_1").json()["status"] == "processed"
    assert _events(client)["events"] == []  # wrong amount: nothing captured
    assert _webhook(client, order["provider_order_id"], "pay_wh_1", 50_000, "evt_2").json()["status"] == "processed"
    assert _webhook(client, order["provider_order_id"], "pay_wh_1", 50_000, "evt_2").json()["status"] == "duplicate"
    assert _verify(client, order, payment_id="pay_wh_1").json()["outcome"] == "duplicate"  # then the client callback
    assert [e["order_id"] for e in _events(client)["events"]] == [order["order_id"]]
    with db.session_factory() as s:
        assert s.scalar(select(RegularPaymentOrder.capture_source)) == "webhook"
        assert "regular.amount_mismatch" in set(s.scalars(select(StaffAuditEvent.kind)))


def test_a_second_capture_is_recorded_for_a_refund(client: TestClient, db: Database, clock: Clock) -> None:
    first = _order(client, 1).json()
    clock.now = NOW + timedelta(minutes=16)
    second = _order(client, 2).json()
    assert _verify(client, second, payment_id="pay_two").json()["outcome"] == "captured"
    assert _webhook(client, first["provider_order_id"], "pay_one", 50_000, "evt_9").json()["status"] == "processed"
    assert len(_events(client)["events"]) == 2  # the Functions writer opens its `second_capture` item
    listed = client.get(f"{API}/operations/regular/payments", headers=who("fo1"), params={"status": "captured"}).json()
    assert [i["second_capture"] for i in listed["items"]] == [True, True] and listed["captured_minor"] == 100_000
    assert "customer_uid" not in str(listed) and OWNER not in str(listed)
    with db.session_factory() as s:
        assert "regular.second_capture" in set(s.scalars(select(StaffAuditEvent.kind)))
        assert s.scalar(select(RegularPaymentEvent.seq).order_by(RegularPaymentEvent.seq.desc())) == 2


def test_staff_view_scope(client: TestClient) -> None:
    _order(client, 1)
    assert client.get(f"{API}/operations/regular/payments", headers=who("fa1")).json()["total"] == 1
    assert client.get(f"{API}/operations/regular/payments", headers=who("au1")).status_code == 200
    assert reason(client.get(f"{API}/operations/regular/payments", headers=who("cs1"))) == "department_scope"
    assert client.get(f"{API}/operations/regular/payments", headers=who("fo1"),
                      params={"booking_id": "rb-x"}).json()["total"] == 0
