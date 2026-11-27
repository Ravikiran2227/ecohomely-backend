"""C1 section 3 T item 1 (handover 10O): department workspaces - the 12 departments, team queues with claim
(compare-and-set, 409 when taken), release, reassign by the head with a reason, the two-person rule, team roster with
presence and open counts, handoffs between departments, department settings read. SQLite route tests with Entra-shaped
staff tokens, plus real parallel claims on the disposable PostgreSQL. Synthetic data only; no network."""

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.db.models  # noqa: F401
from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.jobs.models import Job
from app.service_area.status_models import ServiceAreaStatusChange
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from app.stafftools.models import StaffPresence
from app.support.models import SupportTicket
from app.workspace.catalog import Item
from app.workspace.models import DepartmentHandoff, WorkItemAssignment
from tests.disposable_db import disposable_postgres_url
from tests.gates_support import API, NOW, SERVABLE, gates_app, reason, seed_staff, who
from tests.production_auth import TENANT

OPS = f"{API}/operations"
CLAIM = f"{OPS}/work-items/stuck_job/job-1001"


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        for name, role, head in (("dh4b", "dh", "D4"), ("dh9", "dh", "D9"), ("sa1", "sa", None), ("cs2", "cs", None),
                                 ("io2", "io", None)):
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name, active=True))
            s.flush()
            s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if head:
                s.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=head,
                                                is_head=True, granted_by="test"))
        s.get(StaffMember, "stf-io2").active = False
        job = s.get(Job, "job-1001")
        job.status, job.assigned_worker_id, job.updated_at = "ready_for_dispatch", None, NOW - timedelta(minutes=12)
        s.add(SupportTicket(id="tk-1", owner_type="customer", owner_id="c-1", category="booking",
                            subject="Late partner", description="synthetic", status="open", created_by="c-1",
                            first_response_due_at=NOW + timedelta(hours=1), resolution_due_at=NOW + timedelta(days=2),
                            created_at=NOW - timedelta(minutes=30), updated_at=NOW - timedelta(minutes=30)))
        s.add(ServiceAreaStatusChange(pincode=SERVABLE, product="instant", kind="status_change", state="pending",
                                      from_status="pilot", to_status="live", reason="wave 1 ready",
                                      proposed_by="stf-dh4", proposed_at=NOW - timedelta(hours=1)))
        s.add(StaffPresence(staff_id="stf-io1", resource="job:job-1001", display_name="io1", since=NOW, seen_at=NOW))
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=lambda: NOW)


def _queue(client: TestClient, name: str, dept: str, **params: Any) -> dict[str, Any]:
    response = client.get(f"{OPS}/departments/{dept}/queue", headers=who(name), params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _audit(db: Database, prefix: str) -> list[str]:
    with db.session_factory() as s:
        return sorted(s.scalars(select(StaffAuditEvent.kind).where(StaffAuditEvent.kind.like(f"{prefix}%"))).all())


def test_the_twelve_departments_with_header_data(client: TestClient) -> None:
    body = client.get(f"{OPS}/departments", headers=who("cs1")).json()
    rows = {d["code"]: d for d in body["departments"]}
    assert list(rows) == [f"D{n}" for n in range(1, 15)]  # handover v1.32 10P: D13, D14
    assert (rows["D5"]["status"], rows["D6"]["status"], rows["D8"]["status"]) == ("shell", "shell", "growing")
    assert rows["D9"]["viewable"] is True and rows["D9"]["open_items"] == 1
    assert rows["D4"]["viewable"] is False and "open_items" not in rows["D4"]  # no counts outside your department
    assert [h["staff_id"] for h in rows["D4"]["heads"]] == ["stf-dh4", "stf-dh4b"]
    assert rows["D4"]["online"] == 1  # io1 has a fresh heartbeat
    au = {d["code"]: d for d in client.get(f"{OPS}/departments", headers=who("au1")).json()["departments"]}
    assert all(d["viewable"] for d in au.values())
    assert au["D4"]["sla_health"] == "breach"  # job-1001 waits 12 min (target 10)
    oc = {d["code"]: d["viewable"] for d in client.get(f"{OPS}/departments", headers=who("oc1")).json()["departments"]}
    assert oc["D4"] is True and oc["D9"] is False


def test_queue_scope_and_filters(client: TestClient) -> None:
    q = _queue(client, "io1", "D4")
    refs = {(i["kind"], i["ref"]) for i in q["items"]}
    assert ("stuck_job", "job-1001") in refs and any(k == "pincode_approval" for k, _ in refs)
    stuck = next(i for i in q["items"] if i["ref"] == "job-1001")
    assert (stuck["sla_state"], stuck["assignee_id"], stuck["can_claim"]) == ("breached", None, True)
    assert reason(client.get(f"{OPS}/departments/D4/queue", headers=who("cs1"))) == "department_scope"
    assert client.get(f"{OPS}/departments/D15/queue", headers=who("sa1")).status_code == 422
    assert reason(client.get(f"{OPS}/departments/D4/queue", headers=who("io1"), params={"kind": "ticket"})) == "kind_invalid"
    assert _queue(client, "sa1", "D5")["items"] == []  # shell: queues exist, no materials work
    assert _queue(client, "oc1", "D4")["counts"]["all"] == q["counts"]["all"]


def test_claim_is_compare_and_set_and_audited(client: TestClient, db: Database) -> None:
    first = client.post(f"{CLAIM}/claim", headers=who("io1"))
    assert first.status_code == 200, first.text
    assert (first.json()["assignee_id"], first.json()["changed"], first.json()["version"]) == ("stf-io1", True, 1)
    taken = client.post(f"{CLAIM}/claim", headers=who("oc1"))
    assert taken.status_code == 409 and reason(taken) == "already_claimed"
    assert taken.json()["error"]["details"]["assignee_id"] == "stf-io1"
    assert client.post(f"{CLAIM}/claim", headers=who("io1")).json()["changed"] is False
    for name in ("cs1", "au1", "dh7"):
        assert client.post(f"{CLAIM}/claim", headers=who(name)).status_code == 403, name
    assert reason(client.post(f"{OPS}/work-items/stuck_job/job-x/claim", headers=who("io1"))) == "item_not_open"
    assert reason(client.post(f"{OPS}/work-items/nope/x/claim", headers=who("io1"))) == "kind_unknown"
    mine = _queue(client, "io1", "D4", filter="mine")
    assert [i["ref"] for i in mine["items"]] == ["job-1001"] and mine["counts"]["mine"] == 1
    assert "job-1001" not in [i["ref"] for i in _queue(client, "oc1", "D4", filter="unassigned")["items"]]
    assert _audit(db, "work_item.") == ["work_item.claimed"]


def test_release_by_the_holder_only(client: TestClient, db: Database) -> None:
    client.post(f"{CLAIM}/claim", headers=who("io1"))
    assert reason(client.post(f"{CLAIM}/release", headers=who("oc1"))) == "not_assignee"
    released = client.post(f"{CLAIM}/release", headers=who("io1"))
    assert released.status_code == 200 and released.json()["assignee_id"] is None
    again = client.post(f"{CLAIM}/claim", headers=who("oc1"))
    assert again.json()["assignee_id"] == "stf-oc1" and again.json()["version"] == 3
    assert _audit(db, "work_item.") == ["work_item.claimed", "work_item.claimed", "work_item.released"]


def test_reassign_by_the_head_with_a_reason(client: TestClient, db: Database) -> None:
    client.post(f"{CLAIM}/claim", headers=who("io1"))
    url = f"{CLAIM}/reassign"
    body = {"assignee_id": "stf-oc1", "reason_code": "workload"}
    assert reason(client.post(url, headers=who("io1"), json=body)) == "department_scope"
    assert reason(client.post(url, headers=who("dh7"), json=body)) == "department_scope"
    assert reason(client.post(url, headers=who("dh4"), json={**body, "assignee_id": "stf-cs1"})) == "assignee_not_eligible"
    assert reason(client.post(url, headers=who("dh4"), json={**body, "assignee_id": "stf-io2"})) == "staff_inactive"
    assert reason(client.post(url, headers=who("dh4"), json={**body, "assignee_id": "stf-x"})) == "staff_unknown"
    assert client.post(url, headers=who("dh4"), json={**body, "reason_code": "other"}).status_code == 422
    assert reason(client.post(url, headers=who("dh4"), json={**body, "note": "call 98000 00001 1"})) == "contact_in_text"
    stale = client.post(url, headers=who("dh4"), json={**body, "expected_assignee_id": "stf-oc1"})
    assert stale.status_code == 409 and reason(stale) == "assignment_changed"
    done = client.post(url, headers=who("dh4"), json={**body, "expected_assignee_id": "stf-io1"})
    assert done.status_code == 200 and done.json()["assignee_id"] == "stf-oc1"
    unassigned = client.post(url, headers=who("sa1"), json={"assignee_id": None, "reason_code": "shift_end"})
    assert unassigned.json()["assignee_id"] is None
    with db.session_factory() as s:
        events = s.scalars(select(StaffAuditEvent).where(StaffAuditEvent.kind == "work_item.reassigned")
                           .order_by(StaffAuditEvent.id)).all()
    assert [(e.before, e.reason_code) for e in events] == [({"assignee_id": "stf-io1"}, "workload"),
                                                          ({"assignee_id": "stf-oc1"}, "shift_end")]


def test_a_ticket_claim_writes_the_ticket_assignee(client: TestClient, db: Database) -> None:
    url = f"{OPS}/work-items/ticket/tk-1"
    assert client.post(f"{url}/claim", headers=who("cs1")).status_code == 200
    assert reason(client.post(f"{url}/claim", headers=who("cs2"))) == "already_claimed"
    with db.session_factory() as s:
        assert s.get(SupportTicket, "tk-1").assignee_id == "stf-cs1"
        assert s.scalars(select(WorkItemAssignment)).all() == []  # one source of truth: the ticket row
    moved = client.post(f"{url}/reassign", headers=who("dh9"), json={"assignee_id": "stf-cs2", "reason_code": "skill"})
    assert moved.status_code == 200 and moved.json()["assignee_name"] == "cs2"
    assert reason(client.post(f"{url}/reassign", headers=who("dh4"),
                              json={"assignee_id": "stf-cs1", "reason_code": "skill"})) == "department_scope"


def test_claiming_never_bypasses_the_two_person_rule(client: TestClient) -> None:
    q = _queue(client, "dh4", "D4", kind="pincode_approval")
    [item] = q["items"]
    assert (item["two_person"], item["proposed_by_me"], item["can_claim"]) == (True, True, False)
    url = f"{OPS}/work-items/pincode_approval/{item['ref']}"
    assert reason(client.post(f"{url}/claim", headers=who("dh4"))) == "two_person_rule"
    assert reason(client.post(f"{url}/claim", headers=who("io1"))) == "department_scope"  # IO does not approve
    assert reason(client.post(f"{url}/reassign", headers=who("dh4b"),
                              json={"assignee_id": "stf-dh4", "reason_code": "workload"})) == "two_person_rule"
    assert client.post(f"{url}/claim", headers=who("dh4b")).json()["assignee_id"] == "stf-dh4b"


def test_team_roster_presence_and_open_counts(client: TestClient) -> None:
    client.post(f"{CLAIM}/claim", headers=who("io1"))
    team = client.get(f"{OPS}/departments/D4/team", headers=who("dh4")).json()
    rows = {m["staff_id"]: m for m in team["members"]}
    assert {"stf-io1", "stf-dh4", "stf-dh4b"} <= set(rows) and "stf-cs1" not in rows and "stf-oc1" not in rows
    assert "stf-io2" not in rows  # inactive
    assert (rows["stf-dh4"]["is_head"], rows["stf-dh4"]["roles"]) == (True, ["dh"])
    assert (rows["stf-io1"]["roles"], rows["stf-io1"]["online"], rows["stf-io1"]["open_items"]) == (["io"], True, 1)
    assert team["members"][0]["is_head"] is True and team["unassigned"] == team["open_items"] - 1
    assert reason(client.get(f"{OPS}/departments/D4/team", headers=who("cs1"))) == "department_scope"
    shell = client.get(f"{OPS}/departments/D6/team", headers=who("sa1")).json()
    assert (shell["status"], shell["members"]) == ("shell", [])


def test_department_settings_read(client: TestClient) -> None:
    d9 = client.get(f"{OPS}/departments/D9/settings", headers=who("cs1")).json()
    assert d9["sla"]["ticket_first_response_business_hours"] == 2 and d9["editable"] is False
    d4 = client.get(f"{OPS}/departments/D4/settings", headers=who("io1")).json()
    kinds = {k["kind"]: k for k in d4["queue_kinds"]}
    assert kinds["pincode_approval"]["two_person"] is True and d4["sla"]["assignment_target_minutes"] == 10
    assert reason(client.get(f"{OPS}/departments/D7/settings", headers=who("io1"))) == "department_scope"


def test_handoffs_between_departments(client: TestClient, db: Database) -> None:
    body = {"from_department": "D9", "to_department": "D4", "item_type": "job", "item_ref": "job-1001",
            "note": "Customer reports the partner is late"}
    sent = client.post(f"{OPS}/handoffs", headers=who("cs1"), json=body)
    assert sent.status_code == 201, sent.text
    h = sent.json()
    assert (h["state"], h["flow"], h["created_by_name"]) == ("sent", "D9 -> D4", "cs1")
    assert reason(client.post(f"{OPS}/handoffs", headers=who("cs2"), json=body)) == "handoff_open"
    assert reason(client.post(f"{OPS}/handoffs", headers=who("cs1"),
                              json={**body, "item_ref": "job-1002", "note": "mail a@b.in"})) == "contact_in_text"
    assert reason(client.post(f"{OPS}/handoffs", headers=who("io1"), json=body)) == "department_scope"
    assert reason(client.post(f"{OPS}/handoffs", headers=who("cs1"), json={**body, "to_department": "D9"})) == "same_department"
    assert reason(client.post(f"{OPS}/handoffs", headers=who("cs1"),
                              json={**body, "item_type": "wallet"})) == "item_type_invalid"
    inbox = client.get(f"{OPS}/departments/D4/handoffs", headers=who("io1")).json()
    assert [i["id"] for i in inbox["items"]] == [h["id"]] and inbox["counts"]["sent"] == 1
    out = client.get(f"{OPS}/departments/D9/handoffs", headers=who("cs2"), params={"direction": "out"}).json()
    assert out["total"] == 1
    hid = h["id"]
    assert reason(client.post(f"{OPS}/handoffs/{hid}/accept", headers=who("cs2"))) == "department_scope"
    assert reason(client.post(f"{OPS}/handoffs/{hid}/done", headers=who("io1"), json={})) == "handoff_state"
    accepted = client.post(f"{OPS}/handoffs/{hid}/accept", headers=who("io1"))
    assert accepted.json()["state"] == "accepted" and accepted.json()["accepted_by_name"] == "io1"
    assert reason(client.post(f"{OPS}/handoffs/{hid}/accept", headers=who("oc1"))) == "department_scope"
    assert reason(client.post(f"{OPS}/handoffs/{hid}/done", headers=who("fo1"), json={})) == "not_handler"
    closed = client.post(f"{OPS}/handoffs/{hid}/done", headers=who("dh4b"), json={"note": "Partner called"})
    assert closed.status_code == 200 and closed.json()["state"] == "done"  # the head may close it
    assert client.get(f"{OPS}/departments/D4/handoffs", headers=who("io1"), params={"state": "done"}).json()["total"] == 1
    assert reason(client.post(f"{OPS}/handoffs/ho-999/accept", headers=who("io1"))) == "handoff_unknown"
    assert _audit(db, "handoff.") == ["handoff.accepted", "handoff.done", "handoff.sent"]


def test_a_handoff_is_returned_with_a_reason_and_shells_receive_through_sa(client: TestClient) -> None:
    sent = client.post(f"{OPS}/handoffs", headers=who("io1"),
                       json={"from_department": "D4", "to_department": "D7", "note": "Refund question"}).json()
    url = f"{OPS}/handoffs/{sent['id']}/return"
    assert client.post(url, headers=who("fo1"), json={"reason_code": "other"}).status_code == 422
    back = client.post(url, headers=who("fo1"), json={"reason_code": "wrong_department", "note": "Goes to support"})
    assert back.json()["state"] == "returned" and back.json()["return_reason_code"] == "wrong_department"
    assert reason(client.post(url, headers=who("fa1"), json={"reason_code": "dup"})) == "handoff_state"
    shell = client.post(f"{OPS}/handoffs", headers=who("io1"),
                        json={"from_department": "D4", "to_department": "D8", "note": "Promo idea"}).json()
    assert reason(client.post(f"{OPS}/handoffs/{shell['id']}/accept", headers=who("dh4"))) == "department_scope"
    assert client.post(f"{OPS}/handoffs/{shell['id']}/accept", headers=who("sa1")).json()["state"] == "accepted"
    own = client.post(f"{OPS}/handoffs", headers=who("sa1"),
                      json={"from_department": "D12", "to_department": "D5", "note": "Shell check"}).json()
    assert reason(client.post(f"{OPS}/handoffs/{own['id']}/accept", headers=who("sa1"))) == "own_handoff"
    assert reason(client.post(f"{OPS}/handoffs", headers=who("au1"),
                              json={"from_department": "D12", "to_department": "D5", "note": "x"})) == "department_scope"


# --- PostgreSQL: real parallel claims ---------------------------------------------------------------------------------

PG_URL = disposable_postgres_url()


@pytest.fixture
def pg() -> Any:
    if not PG_URL:
        pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
    database = Database(PG_URL)
    WorkItemAssignment.__table__.drop(database.engine, checkfirst=True)
    WorkItemAssignment.__table__.create(database.engine)
    yield database
    WorkItemAssignment.__table__.drop(database.engine, checkfirst=True)
    database.dispose()


def _race(database: Database, item: Item) -> list[bool]:
    from app.workspace.router import _cas

    barrier = threading.Barrier(2)

    def one(who_: str) -> bool:
        barrier.wait()
        with database.session_factory() as session, session.begin():
            return _cas(session, item, expect=None, to=who_, actor=who_, now=NOW)

    with ThreadPoolExecutor(2) as pool:
        return [f.result() for f in [pool.submit(one, "stf-a"), pool.submit(one, "stf-b")]]


@pytest.mark.parametrize("existing_row", [False, True])
def test_parallel_claims_on_postgresql_have_one_winner(pg: Database, existing_row: bool) -> None:
    for n in range(6):
        item = Item("stuck_job", f"job-race-{existing_row}-{n}", "D4", "t", NOW, None)
        if existing_row:  # released earlier: the claim is the UPDATE ... WHERE assignee_id IS NULL path
            with pg.session_factory() as s, s.begin():
                s.add(WorkItemAssignment(item_kind=item.kind, item_ref=item.ref, department="D4", assignee_id=None,
                                         version=2, updated_by="x", updated_at=NOW))
        results = _race(pg, item)
        assert sorted(results) == [False, True], results
        with pg.session_factory() as s:
            row = s.scalars(select(WorkItemAssignment).where(WorkItemAssignment.item_ref == item.ref)).one()
        assert row.assignee_id == ("stf-a" if results[0] else "stf-b")


def test_handoff_rows_need_two_departments(db: Database) -> None:
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError), db.session_factory() as s, s.begin():
        s.add(DepartmentHandoff(from_department="D4", to_department="D4", note="x", state="sent", created_by="a",
                                created_at=NOW, updated_at=NOW))
