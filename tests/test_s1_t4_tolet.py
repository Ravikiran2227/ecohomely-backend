"""S1-T4 (FINAL_BUILD_PACK section 3.1; PROPOSED contract R1 section 4; E-150 to E-156): ToLet payments and moderation
on the 05 side. SQLite with real transactions; the dev service token (Functions emulator), dev customer-account tokens,
Entra-shaped staff tokens and the mock payment provider. Synthetic data only; no network."""

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.core.config_check import _tolet_errors
from app.db.session import Database
from app.payments.provider import mock_payment_signature, mock_webhook_signature
from app.scheduler import runner
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from app.tolet import service as tolet
from app.tolet.models import ToletEvent, ToletListingState, ToletOrder
from tests.conftest import bearer, make_settings
from tests.gates_support import API, NOW, gates_app, key, reason, seed_staff, who
from tests.production_auth import TENANT

ON = {"tolet_enabled": True, "instant_payments_enabled": True, "instant_pricing_enabled": True,
      "internal_service_auth_provider": "dev"}
SERVICE = bearer("dev-service:ecohomely-functions")
OWNER, OTHER = "cust-1001", "cust-2001"
WEEKLY, MONTHLY = 9_900, 19_900  # the existing live values (P-53), PROVISIONAL


def customer(uid: str) -> dict[str, str]:
    return bearer(f"dev-customer-account:{uid}")


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> Any:
        return self.now


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as session, session.begin():
        for name, role, head in (("cm1", "cm", None), ("dh1", "dh", "D1")):
            session.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                                    display_name=name, active=True))
            session.flush()
            session.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if head:
                session.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=head,
                                                      is_head=True, granted_by="test"))
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _order(client: TestClient, k: int, listing: str = "lst_1", owner: str = OWNER, plan: str = "weekly",
           **extra: Any) -> Any:
    return client.post(f"{API}/internal/tolet/orders", headers={**SERVICE, **key(k)},
                       json={"listing_id": listing, "owner_uid": owner, "plan_code": plan, **extra})


def _verify(client: TestClient, order: dict[str, Any], payment_id: str = "pay_tl_1", owner: str = OWNER,
            signature: str | None = None) -> Any:
    po = order["provider_order_id"]
    return client.post(f"{API}/customer/tolet/orders/{order['order_id']}/verify", headers=customer(owner), json={
        "provider_order_id": po, "provider_payment_id": payment_id,
        "signature": signature if signature is not None else mock_payment_signature(po, payment_id)})


def _review(client: TestClient, k: int, listing: str = "lst_1", owner: str = OWNER, **extra: Any) -> Any:
    body = {"listing_id": listing, "owner_uid": owner, "title": "2BHK near the beach", "area_label": "MVP Colony",
            "pincode": "530017", "photo_count": 4, "plan_code": "free", "event": "created", **extra}
    return client.post(f"{API}/internal/tolet/review-items", headers={**SERVICE, **key(k)}, json=body)


def _events(client: TestClient, after: str = "") -> dict[str, Any]:
    answer = client.get(f"{API}/internal/tolet/events", headers=SERVICE, params={"after": after})
    assert answer.status_code == 200, answer.text
    return answer.json()


def _kinds(db: Database) -> list[str]:
    with db.session_factory() as session:
        return [e.kind for e in session.scalars(select(StaffAuditEvent))]


# --- switches and plans (E-150) ---------------------------------------------------------------------------------


def test_the_routes_are_absent_while_tolet_is_off(db: Database, tmp_path: Path) -> None:
    for off in gates_app(db, tmp_path / "kyc", **{**ON, "tolet_enabled": False}):
        assert off.get(f"{API}/customer/tolet/plans", headers=customer(OWNER)).status_code == 404
        assert off.post(f"{API}/internal/tolet/orders", headers={**SERVICE, **key(1)}, json={}).status_code == 404
        assert off.get(f"{API}/operations/tolet/review-items", headers=who("cm1")).status_code == 404


def test_the_plans_come_from_config(client: TestClient, db: Database, tmp_path: Path) -> None:
    plans = client.get(f"{API}/customer/tolet/plans", headers=customer(OWNER))
    assert plans.status_code == 200
    assert plans.json()["items"] == [
        {"plan_code": "weekly", "price_minor": WEEKLY, "currency": "INR", "photo_limit": 6, "duration_days": 7,
         "price_status": "provisional"},
        {"plan_code": "monthly", "price_minor": MONTHLY, "currency": "INR", "photo_limit": None, "duration_days": 30,
         "price_status": "provisional"}]
    assert client.get(f"{API}/customer/tolet/plans").status_code == 401
    for other in gates_app(db, tmp_path / "kyc2", **ON, tolet_weekly_price_minor=12_300):
        assert other.get(f"{API}/customer/tolet/plans", headers=customer(OWNER)).json()["items"][0]["price_minor"] == 12_300


# --- orders (E-151) ---------------------------------------------------------------------------------------------


def test_an_order_carries_no_amount_and_is_reserved_first(client: TestClient, db: Database) -> None:
    for extra in ({"amount_minor": 1}, {"paymentStatus": "paid"}, {"active_until": "2031-01-01"}):
        refused = _order(client, 1, **extra)
        assert refused.status_code == 422 and reason(refused) == "amount_not_allowed", extra
    unknown = _order(client, 2, plan="gold")
    assert unknown.status_code == 422 and reason(unknown) == "plan_unknown"
    assert client.post(f"{API}/internal/tolet/orders", headers=key(3), json={}).status_code == 401
    assert client.post(f"{API}/internal/tolet/orders", headers={**customer(OWNER), **key(3)},
                       json={"listing_id": "lst_1", "owner_uid": OWNER, "plan_code": "weekly"}).status_code == 401
    created = _order(client, 4)
    assert created.status_code == 201, created.text
    order = created.json()
    assert (order["amount_minor"], order["currency"], order["plan_code"], order["key_id"]) == (
        WEEKLY, "INR", "weekly", "mock_key_id")
    assert order["expires_at"].startswith("2030-01-01T06:15:00")
    assert _order(client, 4).status_code == 200  # replay of the key
    again = _order(client, 5)
    assert again.status_code == 201 and again.json()["order_id"] == order["order_id"]  # one open order, one charge
    assert _order(client, 6, plan="monthly").json()["amount_minor"] == MONTHLY
    stolen = _order(client, 7, owner=OTHER)
    assert stolen.status_code == 409 and reason(stolen) == "listing_not_owned"
    assert "tolet.order_created" in _kinds(db)


# --- verify (E-152) and reads (E-153) ---------------------------------------------------------------------------


def test_verify_captures_once_and_extends_the_paid_period(client: TestClient, db: Database, clock: Clock) -> None:
    order = _order(client, 1).json()
    assert reason(_verify(client, order, owner=OTHER)) == "order_not_found"
    forged = _verify(client, order, signature="0" * 64)
    assert forged.status_code == 422 and forged.json()["error"]["details"][0]["type"] == "signature_invalid"
    assert "tolet.signature_invalid" in _kinds(db)
    paid = _verify(client, order)
    assert paid.status_code == 200, paid.text
    body = paid.json()
    assert (body["status"], body["outcome"], body["listing_id"]) == ("captured", "captured", "lst_1")
    assert body["active_until"].startswith("2030-01-08T06:00:00")
    assert _verify(client, order).json()["outcome"] == "duplicate"
    other = _verify(client, order, payment_id="pay_tl_other")
    assert other.status_code == 409 and reason(other) == "already_captured"
    clock.now = NOW + timedelta(days=2)
    monthly = _order(client, 2, plan="monthly").json()
    renewed = _verify(client, monthly, payment_id="pay_tl_2").json()
    assert renewed["active_until"].startswith("2030-02-07T06:00:00")  # from the running end, + 30 days
    items = client.get(f"{API}/customer/tolet/orders", headers=customer(OWNER),
                       params={"listing_id": "lst_1"}).json()["items"]
    assert [(i["plan_code"], i["status"]) for i in items] == [("monthly", "captured"), ("weekly", "captured")]
    assert client.get(f"{API}/customer/tolet/orders", headers=customer(OTHER)).json() == {"items": []}


def test_an_unpaid_order_activates_nothing(client: TestClient, db: Database, clock: Clock) -> None:
    order = _order(client, 1).json()
    pending = _verify(client, order, payment_id="pay_authorized_1").json()
    assert (pending["outcome"], pending["status"], pending["active_until"]) == ("capture_pending", "created", None)
    assert _verify(client, order, payment_id="pay_failed_1").json()["outcome"] == "failed"
    clock.now = NOW + timedelta(minutes=15)
    late = _verify(client, order, payment_id="pay_authorized_2")
    assert late.status_code == 409 and reason(late) == "order_expired"
    listed = client.get(f"{API}/customer/tolet/orders", headers=customer(OWNER)).json()["items"]
    assert [i["status"] for i in listed] == ["expired"]  # computed from the clock
    taken = _verify(client, order, payment_id="pay_tl_late").json()  # the provider took the money: still activates
    assert (taken["outcome"], taken["status"]) == ("captured", "captured")
    with db.session_factory() as session:
        assert session.get(ToletListingState, "lst_1").active_until is not None  # type: ignore[union-attr]


def _webhook(client: TestClient, provider_order: str, payment_id: str, amount: int, event_id: str) -> Any:
    raw = json.dumps({"entity": "event", "event": "payment.captured", "contains": ["payment"], "payload": {
        "payment": {"entity": {"id": payment_id, "order_id": provider_order, "amount": amount, "currency": "INR",
                               "status": "captured"}}}}).encode()
    return client.post(f"{API}/webhooks/mock", content=raw, headers={
        "Content-Type": "application/json", "X-Razorpay-Signature": mock_webhook_signature(raw),
        "X-Razorpay-Event-Id": event_id})


def test_the_webhook_captures_a_tolet_order(client: TestClient, db: Database) -> None:
    good = _order(client, 1).json()
    short = _order(client, 2, listing="lst_2").json()
    assert _webhook(client, short["provider_order_id"], "pay_wh_s", 100, "evt_1").status_code == 200
    assert _webhook(client, good["provider_order_id"], "pay_wh_1", WEEKLY, "evt_2").status_code == 200
    assert _webhook(client, good["provider_order_id"], "pay_wh_1", WEEKLY, "evt_3").status_code == 200
    with db.session_factory() as session:
        states = {o.listing_id: o.status for o in session.scalars(select(ToletOrder))}
    assert states == {"lst_1": "captured", "lst_2": "created"}  # a wrong amount activates nothing
    assert [e["type"] for e in _events(client)["events"]] == ["tolet.payment_captured"]
    assert _verify(client, good, payment_id="pay_wh_1").json()["outcome"] == "duplicate"


# --- review items and moderation (E-154 .. E-156) ---------------------------------------------------------------


def test_review_items_refuse_contact_data(client: TestClient) -> None:
    for extra in ({"title": "Call 98765 43210 now"}, {"area_label": "mail me a@b.in"}):
        refused = _review(client, 1, **extra)
        assert refused.status_code == 422 and reason(refused) == "contact_in_text", extra
    assert _review(client, 2, photo_count=-1).status_code == 422
    assert _review(client, 3, pincode="12").status_code == 422
    created = _review(client, 4)
    assert created.status_code == 201 and created.json()["review_item_id"].startswith("tri-")
    assert _review(client, 4).json() == created.json()  # replay
    assert reason(_review(client, 5, owner=OTHER)) == "listing_not_owned"


def test_the_queue_roles_scope_and_no_owner_data(client: TestClient) -> None:
    _review(client, 1)
    queue = client.get(f"{API}/operations/tolet/review-items", headers=who("cm1"))
    assert queue.status_code == 200, queue.text
    [item] = queue.json()["items"]
    assert (item["listing_id"], item["status"], item["photo_count"]) == ("lst_1", "open", 4)
    assert (item["moderation_state"], item["moderated_by"], item["moderated_at"]) == ("visible", None, None)  # S2-1
    assert OWNER not in queue.text and "owner" not in queue.text
    assert client.get(f"{API}/operations/tolet/review-items", headers=who("au1")).status_code == 200
    assert client.get(f"{API}/operations/tolet/review-items", headers=who("dh1")).status_code == 200
    scoped = client.get(f"{API}/operations/tolet/review-items", headers=who("dh7"))
    assert scoped.status_code == 403 and reason(scoped) == "department_scope"
    assert client.get(f"{API}/operations/tolet/review-items", headers=who("cs1")).status_code == 403


def test_moderation_hides_restores_and_tells_functions(client: TestClient, db: Database) -> None:
    _review(client, 1)
    url = f"{API}/operations/tolet/listings/lst_1/moderation"
    assert client.post(url, headers=who("au1"), json={"action": "hide", "reason_code": "spam"}).status_code == 403
    noted = client.post(url, headers=who("cm1"), json={"action": "hide", "reason_code": "other"})
    assert noted.status_code == 422 and reason(noted) == "note_required"
    unknown = client.post(f"{API}/operations/tolet/listings/lst_x/moderation", headers=who("cm1"),
                          json={"action": "hide", "reason_code": "spam"})
    assert unknown.status_code == 404 and reason(unknown) == "listing_unknown"
    hidden = client.post(url, headers=who("cm1"), json={"action": "hide", "reason_code": "spam"})
    assert hidden.status_code == 200 and hidden.json()["moderation_state"] == "hidden" and hidden.json()["changed"]
    assert client.post(url, headers=who("dh1"), json={"action": "hide", "reason_code": "spam"}).json()["changed"] is False
    assert client.get(f"{API}/operations/tolet/review-items", headers=who("cm1")).json()["items"] == []
    blocked = _order(client, 1)
    assert blocked.status_code == 409 and reason(blocked) == "listing_hidden"
    restored = client.post(url, headers=who("dh1"), json={"action": "restore", "reason_code": "appeal_ok",
                                                           "note": "checked photos"})
    assert restored.json()["moderation_state"] == "visible"
    events = _events(client)["events"]
    assert [(e["type"], e["payload"]["moderation_state"]) for e in events] == [
        ("tolet.moderation_changed", "hidden"), ("tolet.moderation_changed", "visible")]
    assert _kinds(db).count("tolet.moderated") == 3


def test_keep_closes_the_item_without_a_change(client: TestClient) -> None:
    _review(client, 1)
    kept = client.post(f"{API}/operations/tolet/listings/lst_1/moderation", headers=who("cm1"),
                       json={"action": "keep", "reason_code": "looks_fine"})
    assert kept.json() == {**kept.json(), "moderation_state": "visible", "changed": False}
    reviewed = client.get(f"{API}/operations/tolet/review-items", headers=who("cm1"),
                          params={"status": "reviewed"}).json()["items"]
    assert [i["decision"] for i in reviewed] == ["keep"]
    assert _events(client)["events"] == []


# --- the outbox and expiry --------------------------------------------------------------------------------------


def test_the_outbox_cursor(client: TestClient) -> None:
    assert _events(client) == {"events": [], "next_cursor": ""}
    _verify(client, _order(client, 1).json())
    first = _events(client)
    [event] = first["events"]
    assert event["type"] == "tolet.payment_captured" and event["payload"]["owner_uid"] == OWNER
    assert set(event["payload"]) == {"listing_id", "owner_uid", "order_id", "plan_code", "active_until"}
    assert _events(client, first["next_cursor"]) == {"events": [], "next_cursor": first["next_cursor"]}
    assert client.get(f"{API}/internal/tolet/events", headers=SERVICE, params={"after": "x"}).status_code == 422
    assert client.get(f"{API}/internal/tolet/events", headers=customer(OWNER)).status_code == 401


def test_the_expiry_task_tells_functions_once_per_period(client: TestClient, db: Database) -> None:
    _verify(client, _order(client, 1).json())
    stale = _order(client, 2, listing="lst_2").json()
    assert tolet.expire(db, NOW + timedelta(minutes=15)) == {"listings": [], "orders": [stale["order_id"]]}
    end = NOW + timedelta(days=7)
    assert tolet.expire(db, end - timedelta(seconds=1))["listings"] == []
    assert tolet.expire(db, end)["listings"] == ["lst_1"]
    assert tolet.expire(db, end + timedelta(days=1))["listings"] == []
    assert [e["type"] for e in _events(client)["events"]] == ["tolet.payment_captured", "tolet.expired"]
    with db.session_factory() as session:
        assert len(list(session.scalars(select(ToletEvent)))) == 2


def test_the_scheduler_and_config_rules() -> None:
    task = {t.name: t for t in runner.TASKS}["tolet_expiry"]
    assert task.enabled(make_settings(tolet_enabled=True)) and not task.enabled(make_settings())
    on = make_settings(tolet_enabled=True)
    assert len(_tolet_errors(on, "staging")) == 2 and _tolet_errors(on, "development") == []
    priced = make_settings(tolet_enabled=True, tolet_weekly_price_minor=1, tolet_monthly_price_minor=2)
    assert _tolet_errors(priced, "production") == [] and _tolet_errors(make_settings(), "production") == []
