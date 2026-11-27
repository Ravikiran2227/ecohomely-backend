"""C1 section 3 T item 3, parity batch A (OLD_ADMIN_PARITY PM-06, PM-07, PM-10, PM-11, PM-15, PM-27): masked customer
and partner lists and 360 views, partner suspension and two-person re-activation, the Regular booking board from the
read model, global search. SQLite; Entra-shaped staff tokens; synthetic data (test-range numbers); no network."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.activation.models import WorkerStatusEvent
from app.audit.models import StaffAuditEvent
from app.customers.models import Customer
from app.db.session import Database
from app.jobs.models import Job
from app.regular_rm.models import RegularRmBooking, RegularRmEvent
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from app.workers.models import Worker
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who
from tests.production_auth import TENANT

OPS = f"{API}/operations"
PHONE = "+919800000101"


def _rm(booking: str, status: str, scheduled: timedelta, payment: str = "unpaid") -> RegularRmBooking:
    return RegularRmBooking(booking_id=booking, seq=2, last_event_id=f"rb-{booking}-2", last_action="create",
                            occurred_at=NOW - timedelta(hours=3), customer_uid="uid-c1", partner_uid=None,
                            status=status, profession="Plumber", city="Visakhapatnam", scheduled_at=NOW + scheduled,
                            price_source="server", total_minor=50_000, payment_status=payment,
                            received_at=NOW - timedelta(hours=3))


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        for name, role, head in (("sa1", "sa", None), ("bo1", "bo", None), ("dh9", "dh", "D9")):
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name, active=True))
            s.flush()
            s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if head:
                s.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=head,
                                                is_head=True, granted_by="test"))
        c = s.get(Customer, "cust-1001")
        c.phone_e164, c.auth_provider, c.auth_subject, c.name = PHONE, "firebase", "uid-c1", "Test Customer"
        s.get(Job, "job-1001").customer_id = "cust-1001"
        s.get(Job, "job-1002").status = "completed"
        s.get(Job, "job-1004").status = "completed"
        s.add(Worker(id="w-3003", workforce_type="vendor_worker", name="New Partner", phone="+919800000303",
                     service_category="Cleaning", active=False))
        s.add(WorkerStatusEvent(worker_id="w-2002", event_type="activated", reason="gate6", actor_id="stf-io1",
                                created_at=NOW - timedelta(days=3)))
        s.add_all([_rm("rb1", "pending", timedelta(hours=-1)), _rm("rb2", "completed", timedelta(days=-1), "paid"),
                   _rm("rb3", "accepted", timedelta(days=1))])
        s.add_all([RegularRmEvent(event_id="rb-rb1-1", booking_id="rb1", seq=1, action="create", status="pending",
                                  occurred_at=NOW - timedelta(hours=4), received_at=NOW - timedelta(hours=4))])
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=lambda: NOW, regular_read_model_enabled=True)


def test_customer_list_masking_scope_and_phone_lookup(client: TestClient, db: Database) -> None:
    found = client.get(f"{OPS}/customers", headers=who("cs1"), params={"q": "98000 00101"})
    assert found.status_code == 200, found.text
    [row] = found.json()["items"]
    assert row["customer_id"] == "cust-1001" and row["name_masked"] == "Test C." and "00101" not in str(row["phone_masked"])
    assert client.get(f"{OPS}/customers", headers=who("cs1"), params={"q": "98000"}).json()["total"] == 0  # no partial
    assert [i["customer_id"] for i in client.get(f"{OPS}/customers", headers=who("au1"),
                                                 params={"q": "tes"}).json()["items"]] == ["cust-1001"]
    blocked = client.get(f"{OPS}/customers", headers=who("cs1"), params={"state": "blocked"}).json()["items"]
    assert [i["customer_id"] for i in blocked] == ["cust-1002"]
    assert reason(client.get(f"{OPS}/customers", headers=who("io1"))) == "department_scope"
    with db.session_factory() as s:
        [event] = s.scalars(select(StaffAuditEvent).where(StaffAuditEvent.kind == "customer.phone_lookup")).all()
    assert event.after == {"matches": 1} and "0101" not in str(event.after)


def test_customer_360_keeps_instant_and_regular_apart(client: TestClient) -> None:
    body = client.get(f"{OPS}/customers/cust-1001/360", headers=who("dh9")).json()
    assert body["instant"]["jobs_total"] == 1 and body["instant"]["recent"][0]["job_id"] == "job-1001"
    assert body["regular"]["total"] == 3 and body["regular"]["source"] == "read_model"
    exceptions = {r["booking_id"]: r["exception"] for r in body["regular"]["recent"]}
    assert exceptions == {"rb1": "not_accepted_before_start", "rb2": None, "rb3": None}
    assert PHONE not in str(body) and body["audit"] == {"record_type": "customer", "record_id": "cust-1001"}
    assert reason(client.get(f"{OPS}/customers/cust-1001/360", headers=who("pm1"))) == "department_scope"
    assert reason(client.get(f"{OPS}/customers/nope/360", headers=who("cs1"))) == "customer_not_found"


def test_partner_list_and_360(client: TestClient) -> None:
    listed = client.get(f"{OPS}/partners", headers=who("pm1"), params={"q": "ravi"}).json()
    assert [i["worker_id"] for i in listed["items"]] == ["w-1001"] and listed["items"][0]["name_masked"] == "Ravi K."
    assert client.get(f"{OPS}/partners", headers=who("vo1"), params={"active": False}).json()["total"] == 1
    body = client.get(f"{OPS}/partners/w-2002/360", headers=who("io1")).json()
    assert body["partner"]["worker_id"] == "w-2002" and body["ratings"]["regular"] == {"source": "not_in_05"}
    assert body["jobs"] == {"open": 0, "completed": 2} and body["status_history"][0]["event_type"] == "activated"
    assert "9123456780" not in str(body)
    assert reason(client.get(f"{OPS}/partners/w-2002/360", headers=who("cs1"))) == "department_scope"


def test_suspend_and_two_person_reactivation(client: TestClient, db: Database) -> None:
    url = f"{OPS}/partners/w-2002"
    body = {"reason_code": "conduct_review"}
    assert reason(client.post(f"{url}/suspend", headers=who("io1"), json=body)) == "department_scope"
    assert reason(client.post(f"{url}/suspend", headers=who("pm1"), json={**body, "note": "ph 9800000101"})) == "contact_in_text"
    assert client.post(f"{url}/suspend", headers=who("pm1"), json=body).json()["active"] is False
    assert reason(client.post(f"{url}/suspend", headers=who("pm1"), json=body)) == "already_inactive"
    assert reason(client.post(f"{url}/reactivate", headers=who("pm1"), json=body)) == "department_scope"
    assert client.post(f"{url}/reactivate", headers=who("dh2"), json={"reason_code": "cleared"}).json()["active"] is True
    assert client.post(f"{url}/suspend", headers=who("dh2"), json=body).status_code == 200
    assert reason(client.post(f"{url}/reactivate", headers=who("dh2"), json=body)) == "two_person_rule"
    assert client.post(f"{url}/reactivate", headers=who("sa1"), json={"reason_code": "cleared"}).status_code == 200
    assert reason(client.post(f"{OPS}/partners/w-3003/reactivate", headers=who("dh2"), json=body)) == "never_activated"
    with db.session_factory() as s, s.begin():
        s.get(Job, "job-1001").status = "accepted"
    blocked = client.post(f"{OPS}/partners/w-1001/suspend", headers=who("pm1"), json=body)
    assert blocked.status_code == 409  # an accepted job is still open for w-1001 (existing activation rule)
    with db.session_factory() as s:
        kinds = s.scalars(select(StaffAuditEvent.kind).where(StaffAuditEvent.kind.like("partner.%"))).all()
        assert sorted(kinds) == ["partner.reactivated", "partner.reactivated", "partner.suspended", "partner.suspended"]
        assert s.get(Worker, "w-1001").active is True


def test_regular_board_and_timeline(client: TestClient, db: Database, tmp_path: Path) -> None:
    board = client.get(f"{OPS}/regular/bookings", headers=who("bo1"), params={"exceptions": True}).json()
    assert [i["booking_id"] for i in board["items"]] == ["rb1"]
    assert client.get(f"{OPS}/regular/bookings", headers=who("cs1")).json()["total"] == 3
    detail = client.get(f"{OPS}/regular/bookings/rb1", headers=who("bo1")).json()
    assert detail["timeline"] == [{"seq": 1, "action": "create", "status": "pending",
                                   "occurred_at": (NOW - timedelta(hours=4)).isoformat()}]
    assert reason(client.get(f"{OPS}/regular/bookings/rb9", headers=who("bo1"))) == "booking_unknown"
    assert reason(client.get(f"{OPS}/regular/bookings", headers=who("io1"))) == "department_scope"
    for off in gates_app(db, tmp_path / "kyc2", now=lambda: NOW):
        assert reason(off.get(f"{OPS}/regular/bookings", headers=who("bo1"))) == "read_model_off"


def test_search_is_role_scoped(client: TestClient) -> None:
    cs = client.get(f"{OPS}/search", headers=who("cs1"), params={"q": "job-10"}).json()["sections"]
    assert {"jobs", "customers", "tickets", "regular_bookings"} <= set(cs) and "partners" not in cs
    assert {j["job_id"] for j in cs["jobs"]} >= {"job-1001", "job-1002"}
    io = client.get(f"{OPS}/search", headers=who("io1"), params={"q": "Ravi"}).json()["sections"]
    assert "customers" not in io and [p["worker_id"] for p in io["partners"]] == ["w-1001"]
    phone = client.get(f"{OPS}/search", headers=who("cs1"), params={"q": PHONE}).json()
    assert phone["q_kind"] == "phone" and "jobs" not in phone["sections"]
    assert [c["customer_id"] for c in phone["sections"]["customers"]] == ["cust-1001"]
    assert client.get(f"{OPS}/search", headers=who("bo1"), params={"q": "rb"}).json()["sections"]["regular_bookings"] == []
    assert [b["booking_id"] for b in client.get(f"{OPS}/search", headers=who("bo1"),
                                                params={"q": "rb1"}).json()["sections"]["regular_bookings"]] == ["rb1"]
