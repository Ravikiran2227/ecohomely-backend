"""T-M3 (contract E-72 to E-75, E-80 to E-82; handover 10H, decision D5, rule C2):

- the 50% BALANCE: the server creates the balance order when the partner confirms the scope; the partner cannot start until it
  is captured; the order expires after 15 minutes and is re-issued by the customer's payment read, with a staff alert while it
  is unpaid;
- EXTRA WORK, server-priced: the partner sends catalogue items and quantities and never an amount; the customer decides per
  item; the approved items become ONE `extra` order; declined items are never charged.
SQLite; the mock payment provider; the test clock."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.session import Database
from app.extra_work.models import ExtraWorkItem
from app.jobs.models import Job
from app.payments.models import Refund
from app.pricing.extra_items import EXTRA_WORK_ITEMS, ITEM_LIST_VERSION
from tests.gates_support import reason
from tests.journey_support import (
    ADVANCE, API, BALANCE, CUSTOMER, NOW, OPS, OTHER_CUSTOMER, PARTNER, book_and_pay, mvp_app, pay, payments_of,
    prepare, stage,
)

KEY = {"Idempotency-Key": "00000000-0000-4000-8000-0000000000a1"}


@pytest.fixture
def clock() -> list:
    return [NOW]


@pytest.fixture
def db(seeded_database: Database) -> Database:
    prepare(seeded_database)
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: list) -> Iterator[TestClient]:
    yield from mvp_app(db, tmp_path, clock)


@pytest.fixture
def job(client: TestClient, db: Database) -> str:
    """A paid booking with the partner on site (`arrived`)."""
    booked = book_and_pay(client)
    stage(db, booked["id"], "arrived")
    return booked["id"]


def confirm_scope(client: TestClient, job_id: str, body: dict | None = None):
    return client.post(f"{API}/worker/jobs/{job_id}/confirm-scope", headers=PARTNER, json=body)


def start(client: TestClient, job_id: str):
    return client.post(f"{API}/worker/jobs/{job_id}/start", headers=PARTNER)


def payment_view(client: TestClient, job_id: str) -> dict:
    response = client.get(f"{JOBS_URL(job_id)}/payment", headers=CUSTOMER)
    assert response.status_code == 200, response.text
    return response.json()


def JOBS_URL(job_id: str) -> str:  # noqa: N802
    return f"{API}/customer/jobs/{job_id}"


# --- the balance ---------------------------------------------------------------------------------------------------


def test_confirming_the_scope_creates_the_balance_order_and_start_waits_for_it(client: TestClient, db: Database,
                                                                              job: str) -> None:
    before = payment_view(client, job)
    assert before["due_kind"] is None and [p["kind"] for p in before["payments"]] == ["advance"]
    assert reason(start(client, job)) != "balance_not_paid"  # not in scope_confirmed yet: a status conflict, no order
    confirmed = confirm_scope(client, job)
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "scope_confirmed"
    [advance, balance] = payments_of(db, job)
    assert (advance.kind, balance.kind, balance.sequence, balance.amount_minor, balance.status) == (
        "advance", "balance", 1, BALANCE, "created")
    view = payment_view(client, job)
    assert view["due_kind"] == "balance" and [p["kind"] for p in view["payments"]] == ["advance", "balance"]
    due = view["payments"][1]
    assert (due["amount_minor"], due["status"]) == (BALANCE, "created")
    assert due["checkout"] == {"key_id": due["checkout"]["key_id"], "order_id": balance.provider_order_id,
                               "amount_minor": BALANCE}
    refused = start(client, job)  # FIN-PAY-005: the app cannot skip the balance
    assert refused.status_code == 409 and reason(refused) == "balance_not_paid"
    assert db.session_factory().get(Job, job).status == "scope_confirmed"  # type: ignore[union-attr]
    paid = pay(client, job, balance.provider_order_id)
    assert paid.status_code == 200 and paid.json()["outcome"] == "captured"
    assert payment_view(client, job)["due_kind"] is None
    started = start(client, job)
    assert started.status_code == 200 and started.json()["status"] == "in_progress"
    assert [(p.kind, p.status) for p in payments_of(db, job)] == [("advance", "captured"), ("balance", "captured")]
    assert sum(p.amount_minor for p in payments_of(db, job)) == ADVANCE + BALANCE  # the whole quote


def test_a_scope_that_does_not_match_needs_a_scope_change_and_creates_no_order(client: TestClient, db: Database,
                                                                              job: str) -> None:
    refused = confirm_scope(client, job, {"scope_matches": False})
    assert refused.status_code == 422 and reason(refused) == "scope_change_required"
    assert [p.kind for p in payments_of(db, job)] == ["advance"]
    assert confirm_scope(client, job, {"scope_matches": True, "extra": 1}).status_code == 422
    assert confirm_scope(client, job, {"scope_matches": True}).status_code == 200
    again = confirm_scope(client, job)  # a repeat: the job is no longer `arrived`
    assert again.status_code == 409 and len([p for p in payments_of(db, job) if p.kind == "balance"]) == 1


def test_the_balance_order_expires_after_15_minutes_and_the_customer_read_reissues_it(
        client: TestClient, db: Database, job: str, clock: list) -> None:
    confirm_scope(client, job)
    [_, first] = payments_of(db, job)
    assert (first.expires_at.replace(tzinfo=NOW.tzinfo) - NOW) == timedelta(minutes=15)
    clock[0] = NOW + timedelta(minutes=14, seconds=59)
    assert payment_view(client, job)["due_kind"] == "balance"  # still live: nothing is re-issued
    assert len(payments_of(db, job)) == 2
    clock[0] = NOW + timedelta(minutes=16)
    alerts = client.get(f"{API}/dev/operations/alerts", headers=OPS).json()["items"]
    assert [(a["kind"], a["job_id"]) for a in alerts if a["kind"] == "balance_order_expired"] == [
        ("balance_order_expired", job)]  # staff see the unpaid expired order
    refused = start(client, job)
    assert refused.status_code == 409 and reason(refused) == "balance_not_paid"
    view = payment_view(client, job)  # the read re-issues: a NEW order, the same frozen amount, 15 more minutes
    assert view["due_kind"] == "balance"
    rows = payments_of(db, job)
    assert [(p.kind, p.sequence, p.status, p.amount_minor) for p in rows] == [
        ("advance", 1, "captured", ADVANCE), ("balance", 1, "cancelled", BALANCE), ("balance", 2, "created", BALANCE)]
    assert rows[2].provider_order_id != first.provider_order_id
    assert (rows[2].expires_at.replace(tzinfo=NOW.tzinfo) - clock[0]) == timedelta(minutes=15)
    assert payment_view(client, job)["payments"][2]["checkout"]["order_id"] == rows[2].provider_order_id
    assert len(payments_of(db, job)) == 3  # a second read does not issue a third
    alerts = client.get(f"{API}/dev/operations/alerts", headers=OPS).json()["items"]
    assert not [a for a in alerts if a["kind"] == "balance_order_expired"]  # the live order clears the alert
    assert pay(client, job, rows[2].provider_order_id).json()["outcome"] == "captured"
    assert start(client, job).status_code == 200  # a captured balance of any sequence allows the start


def test_paying_the_old_expired_order_is_refunded_in_full(client: TestClient, db: Database, job: str,
                                                          clock: list) -> None:
    confirm_scope(client, job)
    [_, old] = payments_of(db, job)
    clock[0] = NOW + timedelta(minutes=16)
    payment_view(client, job)  # re-issued: the old order is cancelled
    late = pay(client, job, old.provider_order_id, payment_id="pay_late_balance")
    assert late.status_code == 200 and late.json()["outcome"] == "late_capture"
    with db.session_factory() as session:
        refunds = list(session.scalars(select(Refund).where(Refund.payment_id == old.id)))
    assert [(r.amount_minor, r.reason) for r in refunds] == [(BALANCE, "late_capture")]
    assert reason(start(client, job)) == "balance_not_paid"  # the late payment does not count


def test_another_customer_cannot_read_or_pay_the_balance(client: TestClient, db: Database, job: str) -> None:
    confirm_scope(client, job)
    [_, balance] = payments_of(db, job)
    assert client.get(f"{API}/customer/jobs/{job}/payment", headers=OTHER_CUSTOMER).status_code == 403
    assert pay(client, job, balance.provider_order_id, OTHER_CUSTOMER).status_code == 403
    assert pay(client, job, "order_not_this_job").status_code == 422  # an order that is not this booking's


# --- extra work (rule C2) ----------------------------------------------------------------------------------------------


def proposal(*lines: tuple[str, int]) -> dict:
    return {"items": [{"catalogue_item_id": item, "quantity": quantity} for item, quantity in lines]}


def propose(client: TestClient, job_id: str, body: object, key: dict = KEY):
    return client.post(f"{API}/worker/jobs/{job_id}/extra-work", headers={**PARTNER, **key}, json=body)


MIRROR, GROUT = "extra-mirror-polish", "extra-tile-grout"


def test_the_server_sets_every_price_from_the_item_list(client: TestClient, db: Database, job: str) -> None:
    listed = client.get(f"{API}/worker/jobs/{job}/extra-work", headers=PARTNER).json()
    assert [c["catalogue_item_id"] for c in listed["catalogue"]] == list(EXTRA_WORK_ITEMS)
    assert {c["price_status"] for c in listed["catalogue"]} == {"provisional"}  # test prices until the owner supplies them
    created = propose(client, job, proposal((MIRROR, 2), (GROUT, 3)))
    assert created.status_code == 201, created.text
    items = created.json()["items"]
    mirror, grout = EXTRA_WORK_ITEMS[MIRROR], EXTRA_WORK_ITEMS[GROUT]
    assert [(i["catalogue_item_id"], i["quantity"], i["unit_amount_minor"], i["amount_minor"]) for i in items] == [
        (MIRROR, 2, mirror.amount_minor, 2 * mirror.amount_minor), (GROUT, 3, grout.amount_minor, 3 * grout.amount_minor)]
    assert all(i["status"] == "proposed" and i["total_minor"] == i["amount_minor"] + i["gst_minor"] for i in items)
    assert items[0]["gst_minor"] == (items[0]["amount_minor"] * 1800 + 5000) // 10000  # the quote's GST rule
    with db.session_factory() as session:
        events = [e.details["item_list_version"] for i in session.scalars(select(ExtraWorkItem)) for e in
                  __import__("app.extra_work.service", fromlist=["events_for"]).events_for(session, i.id)]
    assert set(events) == {ITEM_LIST_VERSION}


@pytest.mark.parametrize("body", [
    {"title": "Mirror", "description": "polish", "amount_minor": 10},  # the earlier body: any amount is refused
    {"items": [{"catalogue_item_id": MIRROR, "quantity": 1, "amount_minor": 1}]},  # an amount inside a line
    {"items": [{"catalogue_item_id": MIRROR, "quantity": 1, "unit_amount_minor": 1}]},
    {"items": [{"catalogue_item_id": MIRROR, "quantity": 1}], "total_minor": 1},
    {"items": []}, {"items": [{"catalogue_item_id": MIRROR, "quantity": 0}]},
    {"items": [{"catalogue_item_id": MIRROR, "quantity": 21}]},
    {"items": [{"catalogue_item_id": MIRROR, "quantity": "2"}]},
    {"items": [{"catalogue_item_id": MIRROR, "quantity": 1}] * 6},  # more than 5 lines
    {"items": [{"catalogue_item_id": MIRROR}]}, {},
])
def test_an_amount_or_a_bad_line_is_refused_and_nothing_is_stored(client: TestClient, db: Database, job: str,
                                                                  body: dict) -> None:
    response = propose(client, job, body)
    assert response.status_code == 422, body
    with db.session_factory() as session:
        assert session.scalars(select(ExtraWorkItem)).first() is None


def test_the_earlier_amount_body_is_refused_with_the_reason_price_not_accepted(client: TestClient, job: str) -> None:
    response = propose(client, job, {"title": "Mirror", "description": "polish", "amount_minor": 10})
    assert reason(response) == "price_not_accepted"


def test_work_that_is_not_on_the_list_is_not_available(client: TestClient, job: str) -> None:
    response = propose(client, job, proposal(("extra-free-form-anything", 1)))
    assert response.status_code == 422 and reason(response) == "item_not_on_list"
    assert response.json()["error"]["details"]["catalogue_item_ids"] == ["extra-free-form-anything"]


def test_one_proposal_at_a_time_and_a_replay_answers_the_same_items(client: TestClient, job: str) -> None:
    first = propose(client, job, proposal((MIRROR, 1), (GROUT, 1)))
    assert first.status_code == 201
    replay = propose(client, job, proposal((MIRROR, 1), (GROUT, 1)))
    assert replay.status_code == 200 and replay.json() == first.json()
    other_key = {"Idempotency-Key": "00000000-0000-4000-8000-0000000000a2"}
    blocked = propose(client, job, proposal((MIRROR, 1)), other_key)
    assert blocked.status_code == 409 and reason(blocked) == "extra_work_pending"
    changed = propose(client, job, proposal((MIRROR, 5)))  # the same key, another request
    assert changed.status_code == 409


def test_extra_work_is_only_on_site_and_only_for_the_assigned_partner(client: TestClient, db: Database, job: str) -> None:
    other = {"Authorization": "Bearer dev:w-2002:employee"}
    assert client.post(f"{API}/worker/jobs/{job}/extra-work", headers={**other, **KEY},
                       json=proposal((MIRROR, 1))).status_code == 403
    stage(db, job, "accepted")
    early = propose(client, job, proposal((MIRROR, 1)))
    assert early.status_code == 409 and reason(early) == "job_not_accepting_extra_work"


def decide(client: TestClient, job_id: str, item_id: str, decision: str, who=CUSTOMER):
    return client.post(f"{API}/customer/jobs/{job_id}/extra-work/{item_id}/decision", headers=who,
                       json={"decision": decision})


def test_approved_items_become_one_extra_order_and_declined_items_are_never_charged(
        client: TestClient, db: Database, job: str) -> None:
    items = propose(client, job, proposal((MIRROR, 2), (GROUT, 1))).json()["items"]
    first, second = items
    assert decide(client, job, first["id"], "approved").status_code == 200
    assert [p.kind for p in payments_of(db, job)] == ["advance"]  # not yet: one item is still undecided
    assert decide(client, job, second["id"], "declined").status_code == 200
    extra = [p for p in payments_of(db, job) if p.kind == "extra"]
    assert [(p.sequence, p.amount_minor, p.status) for p in extra] == [(1, first["total_minor"], "created")]
    view = payment_view(client, job)
    assert view["due_kind"] == "extra"
    assert view["payments"][-1]["kind"] == "extra" and view["payments"][-1]["amount_minor"] == first["total_minor"]
    with db.session_factory() as session:
        rows = {i.id: i for i in session.scalars(select(ExtraWorkItem))}
    assert (rows[first["id"]].charge_status, rows[first["id"]].payment_id) == ("awaiting_payment", extra[0].id)
    assert (rows[second["id"]].charge_status, rows[second["id"]].payment_id, rows[second["id"]].status) == (
        "not_collected", None, "declined")
    paid = pay(client, job, extra[0].provider_order_id, payment_id="pay_extra_1")
    assert paid.status_code == 200 and paid.json()["outcome"] == "captured"
    with db.session_factory() as session:
        assert session.get(ExtraWorkItem, first["id"]).charge_status == "collected"  # type: ignore[union-attr]
        assert session.get(ExtraWorkItem, second["id"]).charge_status == "not_collected"  # type: ignore[union-attr]
    captured = sum(p.amount_minor for p in payments_of(db, job) if p.status == "captured")
    assert captured == ADVANCE + first["total_minor"]  # the quote's advance + item 1; item 2 never charged
    assert decide(client, job, first["id"], "declined").status_code == 409  # a decision is final


def test_when_every_item_is_declined_no_order_is_created(client: TestClient, db: Database, job: str) -> None:
    items = propose(client, job, proposal((MIRROR, 1), (GROUT, 1))).json()["items"]
    for item in items:
        assert decide(client, job, item["id"], "declined").status_code == 200
    assert [p.kind for p in payments_of(db, job)] == ["advance"]
    assert payment_view(client, job)["due_kind"] is None


def test_only_the_owner_decides_and_a_new_proposal_can_follow_a_decision(client: TestClient, db: Database,
                                                                         job: str) -> None:
    items = propose(client, job, proposal((MIRROR, 1))).json()["items"]
    assert decide(client, job, items[0]["id"], "approved", OTHER_CUSTOMER).status_code == 403
    assert decide(client, job, items[0]["id"], "approved").status_code == 200
    again = propose(client, job, proposal((GROUT, 2)), {"Idempotency-Key": "00000000-0000-4000-8000-0000000000a3"})
    assert again.status_code == 201  # the first batch is decided: a second proposal is allowed
    third = decide(client, job, again.json()["items"][0]["id"], "approved")
    assert third.status_code == 200
    assert [(p.sequence, p.status) for p in payments_of(db, job) if p.kind == "extra"] == [(1, "created"), (2, "created")]


def test_an_expired_extra_order_is_reissued_with_the_same_items(client: TestClient, db: Database, job: str,
                                                                clock: list) -> None:
    item = propose(client, job, proposal((MIRROR, 1))).json()["items"][0]
    decide(client, job, item["id"], "approved")
    [order] = [p for p in payments_of(db, job) if p.kind == "extra"]
    clock[0] = NOW + timedelta(minutes=16)
    view = payment_view(client, job)
    assert view["due_kind"] == "extra"
    rows = [p for p in payments_of(db, job) if p.kind == "extra"]
    assert [(p.sequence, p.status, p.amount_minor) for p in rows] == [
        (1, "cancelled", item["total_minor"]), (2, "created", item["total_minor"])]
    with db.session_factory() as session:
        assert session.get(ExtraWorkItem, item["id"]).payment_id == rows[1].id  # type: ignore[union-attr]
    assert pay(client, job, rows[1].provider_order_id, payment_id="pay_extra_2").json()["outcome"] == "captured"
    with db.session_factory() as session:
        assert session.get(ExtraWorkItem, item["id"]).charge_status == "collected"  # type: ignore[union-attr]
    assert order.id != rows[1].id
