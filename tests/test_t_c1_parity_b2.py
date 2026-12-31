"""C1 section 3 T item 3, parity batch B2 (OLD_ADMIN_PARITY PM-03 staff admin, PM-26 exports per ADM-EXP-001).
SQLite; Entra-shaped staff tokens; synthetic data (test-range numbers); no network."""

import csv
import io
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.audit.models import StaffAuditEvent
from app.customers.models import Customer
from app.db.session import Database
from app.staff.directory import EmailInUse
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from app.workspace import admin_b2
from app.workspace.parity_models import ExportRequest
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who
from tests.production_auth import TENANT

OPS = f"{API}/operations"
ADMIN = f"{OPS}/staff-admin"


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        for name, role, head in (("sa1", "sa", None), ("sa2", "sa", None), ("cm1", "cm", None), ("dh1", "dh", "D1")):
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name, active=True))
            s.flush()
            s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if head:
                s.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=head,
                                                is_head=True, granted_by="test"))
        s.get(Customer, "cust-1001").phone_e164 = "+919800000101"
        s.add(Customer(id="cust-0000", name="=HYPERLINK(1) Evil", active=True))
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=lambda: NOW)


def _propose(client: TestClient, by: str, staff_id: str, **body: object) -> dict:
    r = client.post(f"{ADMIN}/members/{staff_id}/proposals", headers=who(by), json={"reason_code": "role_change", **body})
    return r.json() if r.status_code == 201 else {"reason": reason(r), "status": r.status_code}


def _decide(client: TestClient, by: str, item: str, decision: str = "approve") -> object:
    return client.post(f"{ADMIN}/proposals/{item}/decision", headers=who(by),
                       json={"decision": decision, "reason_code": "checked"})


def test_staff_list_detail_and_scope(client: TestClient) -> None:
    assert reason(client.get(f"{ADMIN}/members", headers=who("cs1"))) == "department_scope"
    vo = client.get(f"{ADMIN}/members", headers=who("au1"), params={"role": "vo"}).json()
    assert {m["staff_id"] for m in vo["items"]} == {"stf-vo1", "stf-vo2", "stf-vt"}
    heads = client.get(f"{ADMIN}/members", headers=who("sa1"), params={"department": "D1"}).json()
    assert [m["staff_id"] for m in heads["items"]] == ["stf-dh1"]
    detail = client.get(f"{ADMIN}/members/stf-vt", headers=who("au1")).json()
    assert detail["roles"] == ["tr", "vo"] and detail["realm"] == "entra" and detail["pending_proposal"] is None
    assert detail["managed_elsewhere"]["mfa_reset"] == "firebase_staff_realm"
    assert reason(client.get(f"{ADMIN}/members/stf-nope", headers=who("sa1"))) == "staff_unknown"


def test_disable_is_one_person_and_enable_is_two_person(client: TestClient, db: Database) -> None:
    assert reason(client.post(f"{ADMIN}/members/stf-cs1/disable", headers=who("au1"),
                              json={"reason_code": "left"})) == "department_scope"
    assert reason(client.post(f"{ADMIN}/members/stf-sa1/disable", headers=who("sa1"),
                              json={"reason_code": "left"})) == "separation_of_duties"
    assert client.post(f"{ADMIN}/members/stf-cs1/disable", headers=who("sa1"),
                       json={"reason_code": "left"}).json()["active"] is False
    assert client.get(f"{OPS}/notifications", headers=who("cs1")).status_code == 403  # an inactive account is refused
    assert reason(client.post(f"{ADMIN}/members/stf-cs1/disable", headers=who("sa1"),
                              json={"reason_code": "left"})) == "already_inactive"
    assert _propose(client, "sa1", "stf-cs1", action="grant_role", role="qr")["reason"] == "staff_inactive"
    item = _propose(client, "sa1", "stf-cs1", action="enable")["id"]
    assert _propose(client, "sa2", "stf-cs1", action="enable")["reason"] == "proposal_pending"
    assert reason(_decide(client, "sa1", item)) == "two_person_rule"
    queue = client.get(f"{OPS}/departments/D12/queue", headers=who("sa2"), params={"kind": "staff_access_approval"})
    assert [(i["ref"], i["can_claim"]) for i in queue.json()["items"]] == [(item, True)]
    assert _decide(client, "sa2", item).json()["state"] == "approved"
    assert client.get(f"{OPS}/notifications", headers=who("cs1")).status_code == 200
    with db.session_factory() as s:
        kinds = sorted(s.scalars(select(StaffAuditEvent.kind).where(StaffAuditEvent.subject == "staff:stf-cs1")))
    assert kinds == ["staff.disabled", "staff_access.approved", "staff_access.proposed"]


def test_role_and_department_changes(client: TestClient, db: Database) -> None:
    assert _propose(client, "sa1", "stf-sa1", action="grant_role", role="qr") == {"reason": "separation_of_duties",
                                                                                 "status": 409}
    assert _propose(client, "sa1", "stf-fo1", action="grant_role", role="fa")["reason"] == "role_combination"
    assert _propose(client, "sa1", "stf-au1", action="grant_role", role="cs")["reason"] == "role_combination"
    assert _propose(client, "sa1", "stf-cs1", action="grant_role", role="operations")["reason"] == "role_not_grantable"
    assert _propose(client, "sa1", "stf-cs1", action="revoke_role", role="qr")["reason"] == "no_change"
    assert _propose(client, "sa1", "stf-dh2", action="leave_department", department="D2")["reason"] == "head_assignment"
    assert client.post(f"{ADMIN}/members/stf-cs1/proposals", headers=who("sa1"),
                       json={"action": "grant_role", "reason_code": "x"}).status_code == 422  # role missing
    grant = _propose(client, "sa1", "stf-cs1", action="grant_role", role="qr")["id"]
    assert _decide(client, "sa2", grant).status_code == 200
    join = _propose(client, "sa2", "stf-cs1", action="join_department", department="D3")["id"]
    assert _decide(client, "sa1", join, "reject").json()["state"] == "rejected"
    detail = client.get(f"{ADMIN}/members/stf-cs1", headers=who("sa1")).json()
    assert detail["roles"] == ["cs", "qr"] and detail["departments"] == []
    # Re-checked at approval: the change no longer applies -> 409 state_changed, nothing written.
    revoke = _propose(client, "sa1", "stf-cs1", action="revoke_role", role="qr")["id"]
    with db.session_factory() as s, s.begin():
        s.execute(delete(StaffRoleGrant).where(StaffRoleGrant.staff_id == "stf-cs1", StaffRoleGrant.role == "qr"))
    assert reason(_decide(client, "sa2", revoke)) == "state_changed"
    assert client.get(f"{ADMIN}/proposals", headers=who("au1"), params={"state": "pending"}).json()["total"] == 1
    assert reason(client.get(f"{ADMIN}/proposals", headers=who("cs1"))) == "department_scope"


def _csv(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def test_small_export_is_ready_masked_and_formula_safe(client: TestClient, db: Database) -> None:
    assert client.get(f"{OPS}/exports/datasets", headers=who("cs1")).json()["items"] == []
    assert [d["dataset"] for d in client.get(f"{OPS}/exports/datasets", headers=who("pm1")).json()["items"]] == \
        ["partners"]
    body = {"dataset": "customers", "purpose_code": "monthly_review"}
    assert reason(client.post(f"{OPS}/exports", headers=who("pm1"), json=body)) == "department_scope"
    assert client.post(f"{OPS}/exports", headers=who("cm1"), json={**body, "masked": False}).status_code == 422
    assert reason(client.post(f"{OPS}/exports", headers=who("cm1"), json={**body, "filter": "x"})) == "filter_invalid"
    made = client.post(f"{OPS}/exports", headers=who("cm1"), json=body).json()
    assert made["state"] == "ready" and made["masked"] is True and made["needs_second_approver"] is False
    assert made["expires_at"] == (NOW + timedelta(hours=2)).isoformat()
    url = f"{OPS}/exports/{made['id']}/download"
    assert reason(client.get(url, headers=who("sa1"))) == "not_requester"
    got = client.get(url, headers=who("cm1"))
    assert got.status_code == 200 and got.headers["content-type"].startswith("text/csv")
    assert got.headers["cache-control"] == "no-store"
    rows = _csv(got.text)
    assert rows[0] == ["customer_id", "name_masked", "phone_masked", "state"] and len(rows) == made["row_count"] + 1
    evil = next(r for r in rows if r[0] == "cust-0000")
    assert evil[1].startswith("'=")  # neutralised formula
    assert "9800000101" not in got.text and "Test Customer" not in got.text
    with db.session_factory() as s, s.begin():
        assert s.get(ExportRequest, 1).downloads == 1
        s.get(ExportRequest, 1).expires_at = NOW - timedelta(seconds=1)
    assert reason(client.get(url, headers=who("cm1"))) == "export_expired"
    listed = client.get(f"{OPS}/exports", headers=who("cm1")).json()["items"]
    assert [e["state"] for e in listed] == ["expired"]


def test_large_export_needs_a_second_approver(client: TestClient, db: Database,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    with db.session_factory() as s, s.begin():
        s.add_all([Customer(id=f"cust-x{i:03d}", name=f"Bulk {i}", active=True) for i in range(101)])
    made = client.post(f"{OPS}/exports", headers=who("cm1"),
                       json={"dataset": "customers", "purpose_code": "migration_check"}).json()
    assert made["state"] == "pending" and made["row_count"] > 100 and made["expires_at"] is None
    url = f"{OPS}/exports/{made['id']}"
    assert reason(client.get(f"{url}/download", headers=who("cm1"))) == "export_not_ready"
    assert reason(client.post(f"{url}/decision", headers=who("cm1"), json={"decision": "approve"})) == \
        "department_scope"
    queue = client.get(f"{OPS}/departments/D1/queue", headers=who("dh1"), params={"kind": "export_approval"}).json()
    assert [i["ref"] for i in queue["items"]] == [made["id"]]
    assert "approval:export_approval:" + made["id"] in {
        n["id"] for n in client.get(f"{OPS}/notifications", headers=who("dh1")).json()["items"]}
    assert client.post(f"{url}/decision", headers=who("dh1"), json={"decision": "approve"}).json()["state"] == "ready"
    assert reason(client.post(f"{url}/decision", headers=who("sa1"), json={"decision": "approve"})) == \
        "already_decided"
    rows = _csv(client.get(f"{url}/download", headers=who("cm1")).text)
    assert len(rows) == made["row_count"] + 1
    # The requester never approves (SA requests, another SA approves).
    own = client.post(f"{OPS}/exports", headers=who("sa1"),
                      json={"dataset": "customers", "purpose_code": "audit"}).json()["id"]
    assert reason(client.post(f"{OPS}/exports/{own}/decision", headers=who("sa1"),
                              json={"decision": "approve"})) == "two_person_rule"
    assert reason(client.post(f"{OPS}/work-items/export_approval/{own}/claim", headers=who("sa1"))) == \
        "two_person_rule"
    monkeypatch.setattr(admin_b2, "EXPORT_MAX_ROWS", 50)
    assert reason(client.post(f"{OPS}/exports", headers=who("cm1"),
                              json={"dataset": "customers", "purpose_code": "x"})) == "too_many_rows"
    with db.session_factory() as s:
        kinds = sorted(set(s.scalars(select(StaffAuditEvent.kind).where(StaffAuditEvent.kind.like("export.%")))))
    assert kinds == ["export.approved", "export.downloaded", "export.requested"]


def test_jobs_and_partners_exports(client: TestClient) -> None:
    jobs = client.post(f"{OPS}/exports", headers=who("io1"),
                       json={"dataset": "jobs", "filter": "open", "purpose_code": "ops_review"}).json()
    rows = _csv(client.get(f"{OPS}/exports/{jobs['id']}/download", headers=who("io1")).text)
    assert rows[0][0] == "job_id" and "address" not in rows[0] and len(rows) == jobs["row_count"] + 1
    partners = client.post(f"{OPS}/exports", headers=who("pm1"),
                           json={"dataset": "partners", "purpose_code": "ops_review"}).json()
    text = client.get(f"{OPS}/exports/{partners['id']}/download", headers=who("pm1")).text
    assert "Ravi K." in text and "9123456780" not in text
    assert reason(client.post(f"{OPS}/exports", headers=who("pm1"),
                              json={"dataset": "regular_bookings", "purpose_code": "x"})) == "department_scope"


class _Directory:
    def __init__(self, fail: type[Exception] | None = None) -> None:
        self.fail = fail

    def ensure_staff_account(self, email: str, display_name: str) -> tuple[str, str]:
        if self.fail is not None:
            raise self.fail
        return "uid-" + email.split("@")[0], "sent"

    def emails(self, uids: list[str]) -> dict[str, str]:
        return {u: u.removeprefix("uid-") + "@example.test" for u in uids if u.startswith("uid-")}


def test_add_staff_member_gives_no_access_until_a_second_sa_approves(client: TestClient, db: Database) -> None:
    body = {"email": "new.trainer@example.test", "display_name": "New Trainer", "role": "tr", "reason_code": "joined"}
    post = lambda by, **more: client.post(f"{ADMIN}/members", headers=who(by), json={**body, **more})  # noqa: E731
    assert reason(post("au1")) == "department_scope"
    assert reason(post("sa1")) == "staff_invite_unavailable"  # no key configured
    client.app.state.settings.staff_firebase_project_id = "demo-ecohomely"
    client.app.state.staff_directory = _Directory(EmailInUse)
    assert reason(post("sa1")) == "email_in_use"
    client.app.state.staff_directory = _Directory()
    added = post("sa1")
    assert added.status_code == 201, added.text
    staff_id, item = added.json()["staff_id"], added.json()["proposal"]["id"]
    assert client.get(f"{ADMIN}/members/{staff_id}", headers=who("sa1")).json()["roles"] == []
    assert reason(post("sa1")) == "proposal_pending"
    assert reason(_decide(client, "sa1", item)) == "two_person_rule"
    assert _decide(client, "sa2", item).status_code == 200
    assert client.get(f"{ADMIN}/members/{staff_id}", headers=who("sa1")).json()["roles"] == ["tr"]
    assert reason(post("sa1")) == "already_staff"
    listed = client.get(f"{ADMIN}/members", headers=who("sa1")).json()["items"]
    assert [m["email"] for m in listed if m["staff_id"] == staff_id] == ["new.trainer@example.test"]
    with db.session_factory() as s:
        events = s.scalars(select(StaffAuditEvent).where(StaffAuditEvent.subject == f"staff:{staff_id}")).all()
    assert "example.test" not in str([(e.after, e.before) for e in events])


def test_single_admin_mode_applies_a_change_at_once(client: TestClient, db: Database) -> None:
    client.app.state.settings.staff_firebase_project_id = "demo-ecohomely"
    client.app.state.staff_directory = _Directory()
    waiting = _propose(client, "sa1", "stf-cs1", action="grant_role", role="qr")
    assert waiting["state"] == "pending"
    client.app.state.settings.staff_single_admin_enabled = True
    # the request left waiting is closed and the new change applies without a second person
    done = _propose(client, "sa1", "stf-cs1", action="grant_role", role="qr")
    assert done["state"] == "approved" and done["decided_by"] == "single-admin-mode"
    added = client.post(f"{ADMIN}/members", headers=who("sa1"), json={
        "email": "new.trainer@example.test", "display_name": "New Trainer", "role": "tr", "reason_code": "joined"})
    assert added.status_code == 201, added.text
    assert client.get(f"{ADMIN}/members/{added.json()['staff_id']}", headers=who("sa1")).json()["roles"] == ["tr"]
    # the second SA can be removed, the last one never, and nobody changes their own access
    assert _propose(client, "sa1", "stf-sa2", action="revoke_role", role="sa")["state"] == "approved"
    assert _propose(client, "sa1", "stf-sa1", action="revoke_role", role="sa")["reason"] == "separation_of_duties"
    assert client.get(f"{ADMIN}/members/stf-sa1", headers=who("sa1")).json()["roles"] == ["sa"]
