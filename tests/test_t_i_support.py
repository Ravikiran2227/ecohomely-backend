"""T-I (contract E-122 to E-125): support tickets with their SLA, "My work" and the command centre. SQLite; the test clock;
dev customer/partner tokens and Entra-shaped staff tokens."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.support import service
from app.support.models import SupportTicket
from tests.gates_support import NOW, key, reason, who
from tests.journey_support import API, CUSTOMER, OTHER_CUSTOMER, PARTNER, mvp_app, prepare

IST = service.IST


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


def ticket(client: TestClient, n: int = 1, who_=CUSTOMER, base: str = "customer", **body):
    return client.post(f"{API}/{base}/tickets", headers={**who_, **key(n)},
                       json={"category": "booking", "description": "My booking is late", **body})


# --- the SLA clock ---------------------------------------------------------------------------------------------------


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A moment in IST: 2030-01-<day> (2030-01-07 is a Monday)."""
    return datetime(2030, 1, day, hour, minute, tzinfo=IST).astimezone(UTC)


@pytest.mark.parametrize("start, hours, expected", [
    (at(7, 10), 2, at(7, 12)),  # Monday morning: two hours later
    (at(7, 17), 2, at(8, 10)),  # Monday 17:00: one hour left, one more on Tuesday 09:00 -> 10:00
    (at(7, 20), 2, at(8, 11)),  # after closing: counted from Tuesday 09:00
    (at(12, 17), 2, at(14, 10)),  # Saturday 17:00 -> Sunday is not a working day -> Monday 09:00 + 1 h
    (at(13, 11), 2, at(14, 11)),  # Sunday 11:00: from Monday 09:00 -> 11:00
    (at(7, 8, 30), 2, at(7, 11)),  # before opening: from 09:00
])
def test_business_hours_skip_nights_and_sundays(start: datetime, hours: int, expected: datetime) -> None:
    assert service.add_business_hours(start, hours, service.Sla()) == expected


def test_safety_is_fifteen_minutes_and_resolution_48_hours() -> None:
    sla = service.Sla()
    first, resolution = service.due_times("safety", at(13, 3), sla)  # Sunday 03:00: the safety clock is calendar time
    assert first == at(13, 3) + timedelta(minutes=15) and resolution == at(13, 3) + timedelta(hours=48)
    first, _ = service.due_times("booking", at(13, 3), sla)
    assert first == at(14, 11)  # a normal ticket waits for business hours


# --- owner tickets (E-124) ----------------------------------------------------------------------------------------------


def test_a_customer_raises_a_ticket_with_an_sla_and_reads_only_their_own(client: TestClient, clock: list) -> None:
    created = ticket(client)
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["status"], body["category"], body["sla_state"]) == ("open", "booking", "ok")
    due = datetime.fromisoformat(body["sla_due_at"])
    assert due >= NOW  # first response within 2 BUSINESS hours of the test clock
    detail = client.get(f"{API}/customer/tickets/{body['id']}", headers=CUSTOMER).json()
    assert detail["description"] == "My booking is late" and detail["messages"] == []
    assert client.get(f"{API}/customer/tickets/{body['id']}", headers=OTHER_CUSTOMER).status_code == 404
    assert [t["id"] for t in client.get(f"{API}/customer/tickets", headers=CUSTOMER).json()["items"]] == [body["id"]]
    assert client.get(f"{API}/customer/tickets", headers=OTHER_CUSTOMER).json()["items"] == []


def test_create_is_idempotent_and_validated(client: TestClient) -> None:
    first = ticket(client, 1)
    again = ticket(client, 1)
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]
    different = ticket(client, 1, description="Something else")
    assert different.status_code == 409 and reason(different) == "idempotency_key_reused"
    bad = ticket(client, 2, category="gossip")
    assert bad.status_code == 422 and reason(bad) == "category_invalid"
    assert ticket(client, 3, description="").status_code == 422
    assert client.post(f"{API}/customer/tickets", headers=CUSTOMER, json={"category": "booking",
                                                                           "description": "x"}).status_code == 422  # no key
    for n, category in enumerate(("booking", "payment", "refund", "safety", "partner_conduct", "customer_conduct",
                                  "account", "mpin_reset", "other")):
        assert ticket(client, 10 + n, category=category).status_code == 201, category


def test_a_ticket_may_name_only_the_owners_own_job(client: TestClient, db: Database) -> None:
    from tests.journey_support import book_and_pay

    job = book_and_pay(client)["id"]
    assert ticket(client, 1, job_id=job).status_code == 201
    other = ticket(client, 2, who_=OTHER_CUSTOMER, job_id=job)
    assert other.status_code == 403
    assert ticket(client, 3, job_id="job-nope").status_code == 404


def test_a_partner_has_their_own_tickets(client: TestClient) -> None:
    created = ticket(client, 1, who_=PARTNER, base="worker", category="mpin_reset", description="I forgot my MPIN")
    assert created.status_code == 201, created.text
    assert client.get(f"{API}/worker/tickets", headers=PARTNER).json()["items"][0]["category"] == "mpin_reset"
    assert client.get(f"{API}/customer/tickets/{created.json()['id']}", headers=CUSTOMER).status_code == 404
    assert client.get(f"{API}/worker/tickets/{created.json()['id']}",
                      headers={"Authorization": "Bearer dev:w-2002:employee"}).status_code == 404


# --- staff (E-125) -----------------------------------------------------------------------------------------------------


def staff(client: TestClient, method: str, path: str, name: str = "cs1", **kwargs):
    return client.request(method, f"{API}/operations{path}", headers={**who(name), **kwargs.pop("headers", {})}, **kwargs)


def test_staff_reply_assign_and_resolve_with_audit_and_the_first_response_sla(client: TestClient, db: Database,
                                                                               clock: list) -> None:
    tid = ticket(client).json()["id"]
    listed = staff(client, "GET", "/tickets?status=open").json()
    assert [t["id"] for t in listed["items"]] == [tid] and listed["total"] == 1
    assert staff(client, "GET", f"/tickets/{tid}", "au1").status_code == 200  # the auditor views
    for name in ("tr1", "fo1"):
        assert staff(client, "GET", "/tickets", name).status_code == 403, name
    assert staff(client, "POST", f"/tickets/{tid}/messages", "au1", json={"body": "hi"}).status_code == 403  # view only
    clock[0] = NOW + timedelta(minutes=30)
    reply = staff(client, "POST", f"/tickets/{tid}/messages", json={"body": "  We are looking into it  "})
    assert reply.status_code == 201, reply.text
    body = reply.json()
    assert body["status"] == "pending" and body["first_response_at"] is not None  # waiting for the customer
    assert [m["author_type"] for m in body["messages"]] == ["staff"]
    assert datetime.fromisoformat(body["sla_due_at"]) > datetime.fromisoformat(body["created_at"]) + timedelta(hours=40)  # now the 48 h
    assigned = staff(client, "POST", f"/tickets/{tid}/assign", json={"assignee_id": "stf-cs1"})
    assert assigned.status_code == 200 and assigned.json()["assignee_id"] == "stf-cs1"
    assert staff(client, "POST", f"/tickets/{tid}/assign", json={"assignee_id": "stf-nobody"}).status_code == 404
    no_reason = staff(client, "POST", f"/tickets/{tid}/status", json={"status": "resolved"})
    assert no_reason.status_code == 422 and reason(no_reason) == "reason_required"
    resolved = staff(client, "POST", f"/tickets/{tid}/status", json={"status": "resolved", "reason_code": "answered"})
    assert resolved.status_code == 200 and resolved.json()["status"] == "resolved" and resolved.json()["sla_due_at"] is None
    # the owner replies: the ticket is back in the queue
    back = client.post(f"{API}/customer/tickets/{tid}/messages", headers=CUSTOMER, json={"body": "Still not here"})
    assert back.status_code == 201 and back.json()["status"] == "open"
    closed = staff(client, "POST", f"/tickets/{tid}/status", json={"status": "closed", "reason_code": "done"})
    assert closed.status_code == 200
    late = client.post(f"{API}/customer/tickets/{tid}/messages", headers=CUSTOMER, json={"body": "hello?"})
    assert late.status_code == 409 and reason(late) == "ticket_closed"
    assert staff(client, "POST", f"/tickets/{tid}/messages", json={"body": "x"}).status_code == 409
    with db.session_factory() as session:
        kinds = [(e.kind, e.actor) for e in session.scalars(select(StaffAuditEvent))]
    assert kinds == [("ticket.replied", "stf-cs1"), ("ticket.assigned", "stf-cs1"), ("ticket.status_changed", "stf-cs1"),
                     ("ticket.status_changed", "stf-cs1")]


def test_a_head_of_support_acts_only_for_d9(client: TestClient) -> None:
    tid = ticket(client).json()["id"]
    assert staff(client, "POST", f"/tickets/{tid}/messages", "dh4", json={"body": "x"}).status_code == 403  # heads D4
    assert staff(client, "POST", f"/tickets/{tid}/messages", "cs1", json={"body": "x"}).status_code == 201


def test_staff_create_a_ticket_on_behalf_of_a_customer(client: TestClient, db: Database) -> None:
    body = {"customer_id": "cust-1001", "category": "safety", "subject": "Customer called about safety"}
    made = staff(client, "POST", "/tickets", headers=key(1), json=body)
    assert made.status_code == 201, made.text
    ticket_ = made.json()
    assert ticket_["created_by"] == "stf-cs1" and ticket_["owner_id"] == "cust-1001"
    assert datetime.fromisoformat(ticket_["sla_due_at"]) - datetime.fromisoformat(ticket_["created_at"]) == timedelta(minutes=15)
    assert client.get(f"{API}/customer/tickets/{ticket_['id']}", headers=CUSTOMER).status_code == 200  # the customer sees it
    again = staff(client, "POST", "/tickets", headers=key(1), json=body)
    assert again.status_code == 200 and again.json()["id"] == ticket_["id"]
    assert staff(client, "POST", "/tickets", headers=key(2), json={**body, "customer_id": "cust-nobody"}).status_code == 404
    assert staff(client, "POST", "/tickets", "io1", headers=key(3), json=body).status_code == 403
    assert staff(client, "POST", "/tickets", headers=key(4), json={**body, "category": "gossip"}).status_code == 422


def test_the_sla_state_warns_at_80_percent_and_breaches_at_100(client: TestClient, db: Database, clock: list) -> None:
    tid = ticket(client).json()["id"]
    with db.session_factory() as session:
        t = session.get(SupportTicket, tid)
        assert t is not None
        created, due = datetime.fromisoformat(t.created_at.isoformat()), service.sla_due_at(t)
    assert due is not None
    span = due.astimezone(UTC) - created.replace(tzinfo=created.tzinfo or UTC)
    states = {}
    for label, fraction in (("early", 0.5), ("warning", 0.85), ("breached", 1.2)):
        clock[0] = (created.replace(tzinfo=created.tzinfo or UTC)) + span * fraction
        states[label] = staff(client, "GET", f"/tickets/{tid}", "au1").json()["sla_state"]
    assert states == {"early": "ok", "warning": "warning", "breached": "breached"}


# --- My work (E-122) and the command centre (E-123) -----------------------------------------------------------------------


def test_my_work_lists_what_needs_me_most_urgent_first(client: TestClient, clock: list) -> None:
    from tests.journey_support import book_and_pay

    ticket(client, 1)  # a ticket for CS
    book_and_pay(client)  # a paid booking nobody validated yet: not a staff work item
    clock[0] = NOW + timedelta(days=3)  # the ticket is far past its SLA
    mine = staff(client, "GET", "/my-work", "cs1").json()
    assert [i["kind"] for i in mine["items"]] == ["ticket"] and mine["items"][0]["sla_state"] == "breached"
    assert mine["total"] == 1 and mine["items"][0]["ref"].startswith("tk-")
    # another role sees other things: a QR has none of these, an IO sees the unassigned job only after release
    assert staff(client, "GET", "/my-work", "qr1").json()["items"] == []
    assert staff(client, "GET", "/my-work?limit=1&offset=1", "cs1").json()["items"] == []  # paging
    assert client.get(f"{API}/operations/my-work").status_code == 401


def test_the_command_centre_counts_and_hides_finance_from_other_roles(client: TestClient, clock: list) -> None:
    ticket(client, 1)
    clock[0] = NOW + timedelta(days=3)
    centre = staff(client, "GET", "/command-center", "au1")
    assert centre.status_code == 200, centre.text
    body = centre.json()
    assert body["departments"]["D9"]["tickets_open"] == 1 and body["departments"]["D9"]["tickets_past_sla"] == 1
    assert body["kpis"]["tickets_past_sla"] == 1 and "D7" in body["departments"]  # the auditor sees finance figures
    assert staff(client, "GET", "/command-center", "dh4").status_code == 200
    assert "D7" not in staff(client, "GET", "/command-center", "dh4").json()["departments"]  # a head of D4: no finance
    for name in ("cs1", "io1", "fo1"):
        assert staff(client, "GET", "/command-center", name).status_code == 403, name
