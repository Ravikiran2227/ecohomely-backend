"""Handover v1.32 10P item 3, department 14 (NEW / RECONSTRUCTED, CR-T82..T84): the unified support conversations
inbox (job links, claim, head assignment), chat oversight only inside an open support case (time-limited, reasoned,
logged, per person and job; the Functions check through the service realm), and chat reports (block / no action; the
blocker never lifts). Entra-shaped staff tokens, SQLite. Synthetic data only."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.jobs.models import Job
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from app.support.models import SupportTicket, TicketMessage
from tests.conftest import bearer
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who
from tests.production_auth import TENANT
from tests.test_t_mkt_agencies import _setup_extra_staff

OPS = f"{API}/operations"
ON = {"communication_hub_enabled": True, "internal_service_auth_provider": "dev"}
SERVICE = bearer("dev-service:ecohomely-functions")
EXTRA = {"co1": ["co"], "co2": ["co"], "dh14": ["dh"]}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _ticket(s: object, tid: str, job_id: str | None, category: str = "partner_conduct",
            status: str = "open") -> None:
    s.add(SupportTicket(id=tid, owner_type="customer", owner_id="cust-1001", job_id=job_id, category=category,
                        subject=f"About {tid}", description="The partner was rude in chat.", status=status,
                        created_by="cust-1001", first_response_due_at=NOW + timedelta(hours=2),
                        resolution_due_at=NOW + timedelta(hours=48), created_at=NOW, updated_at=NOW))


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    _setup_extra_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        for name, roles in EXTRA.items():
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name, active=True))
            s.flush()
            for role in roles:
                s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
        s.add(StaffDepartmentAssignment(id="d-dh14", staff_id="stf-dh14", department="D14", is_head=True,
                                        granted_by="test"))
        job = s.scalars(select(Job.id).order_by(Job.id)).first()
        _ticket(s, "tk-report", job)
        _ticket(s, "tk-booking", job, category="booking")
        _ticket(s, "tk-nojob", None, category="safety")
        _ticket(s, "tk-closed", job, status="closed")
        s.flush()
        s.add(TicketMessage(ticket_id="tk-report", author_type="customer", author_id="cust-1001", body="Rude words.",
                            created_at=NOW))
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _job(db: Database) -> str:
    with db.session_factory() as s:
        return s.get(SupportTicket, "tk-report").job_id


def test_the_inbox_lists_support_conversations_with_their_job(client: TestClient, db: Database) -> None:
    for name in ("co1", "dh14", "sa1", "au1"):
        assert client.get(f"{OPS}/conversations", headers=who(name)).status_code == 200, name
    for name in ("cs1", "io1", "sm1", "mk1"):
        assert client.get(f"{OPS}/conversations", headers=who(name)).status_code == 403, name
    items = {i["ticket_id"]: i for i in client.get(f"{OPS}/conversations", headers=who("co1")).json()["items"]}
    assert set(items) == {"tk-report", "tk-booking", "tk-nojob"}  # active = open + pending
    report = items["tk-report"]
    assert report["job"]["id"] == _job(db) and report["job"]["chat_blocked"] is False and report["report"] is True
    assert report["message_count"] == 1 and report["last_author_type"] == "customer"
    assert items["tk-nojob"]["job"] is None and items["tk-booking"]["report"] is False
    detail = client.get(f"{OPS}/conversations/tk-report", headers=who("co1")).json()
    assert [m["body"] for m in detail["messages"]] == ["Rude words."] and detail["oversight"] == []


def test_claim_and_head_assignment(client: TestClient) -> None:
    claimed = client.post(f"{OPS}/conversations/tk-booking/claim", headers=who("co1"))
    assert claimed.status_code == 200 and claimed.json()["assignee_id"] == "stf-co1"
    assert client.post(f"{OPS}/conversations/tk-booking/claim", headers=who("co1")).status_code == 200  # idempotent
    taken = client.post(f"{OPS}/conversations/tk-booking/claim", headers=who("co2"))
    assert taken.status_code == 409 and reason(taken) == "already_claimed"
    assert client.post(f"{OPS}/conversations/tk-booking/claim", headers=who("cs1")).status_code == 403
    mine = client.get(f"{OPS}/conversations", headers=who("co1"), params={"assigned": "mine"}).json()["items"]
    assert [i["ticket_id"] for i in mine] == ["tk-booking"]
    body = {"assignee_id": "stf-cs1", "reason_code": "workload"}
    assert client.post(f"{OPS}/conversations/tk-booking/assign", headers=who("co1"), json=body).status_code == 403
    moved = client.post(f"{OPS}/conversations/tk-booking/assign", headers=who("dh14"), json=body)
    assert moved.status_code == 200 and moved.json()["assignee_id"] == "stf-cs1"
    bad = client.post(f"{OPS}/conversations/tk-booking/assign", headers=who("dh14"),
                      json={"assignee_id": "stf-io1", "reason_code": "workload"})
    assert bad.status_code == 422 and reason(bad) == "assignee_not_eligible"
    assert reason(client.post(f"{OPS}/conversations/tk-closed/claim", headers=who("co1"))) == "ticket_closed"


def test_chat_oversight_only_inside_an_open_case_and_time_limited(client: TestClient, db: Database,
                                                                  clock: Clock) -> None:
    job = _job(db)
    status = f"{API}/internal/chat/status"
    assert client.get(status, params={"job_id": job, "staff_id": "stf-co1"}).status_code == 401  # service only
    assert client.get(status, headers=SERVICE, params={"job_id": job, "staff_id": "stf-co1"}).json()["oversight"] \
        is None
    url = f"{OPS}/conversations/tk-report/chat-oversight"
    assert client.post(url, headers=who("cs1"), json={"reason_code": "abuse_report"}).status_code == 403
    assert reason(client.post(f"{OPS}/conversations/tk-nojob/chat-oversight", headers=who("co1"),
                              json={"reason_code": "x"})) == "job_link_required"
    assert reason(client.post(f"{OPS}/conversations/tk-closed/chat-oversight", headers=who("co1"),
                              json={"reason_code": "x"})) == "ticket_closed"
    assert client.post(url, headers=who("co1"), json={}).status_code == 422  # a reason is required
    assert client.post(url, headers=who("co1"), json={"reason_code": "x", "minutes": 121}).status_code == 422
    granted = client.post(url, headers=who("co1"), json={"reason_code": "abuse_report", "minutes": 30})
    assert granted.status_code == 201, granted.text
    grant = granted.json()
    assert grant["active"] and grant["job_id"] == job
    assert reason(client.post(url, headers=who("co1"), json={"reason_code": "again"})) == "grant_active"
    seen = client.get(status, headers=SERVICE, params={"job_id": job, "staff_id": "stf-co1"}).json()
    assert seen["oversight"]["grant_id"] == grant["id"] and seen["blocked"] is False
    assert client.get(status, headers=SERVICE, params={"job_id": job, "staff_id": "stf-co2"}).json()["oversight"] \
        is None  # per person
    with db.session_factory() as s:
        kinds = [e.kind for e in s.scalars(select(StaffAuditEvent).where(StaffAuditEvent.subject == grant["id"]))]
    assert kinds == ["d14.chat_oversight_granted", "d14.chat_oversight_used"]
    clock.now = NOW + timedelta(minutes=31)
    assert client.get(status, headers=SERVICE, params={"job_id": job, "staff_id": "stf-co1"}).json()["oversight"] \
        is None  # expired
    assert client.get(f"{OPS}/chat-oversight", headers=who("au1"), params={"active": True}).json()["items"] == []
    second = client.post(url, headers=who("co1"), json={"reason_code": "follow_up"}).json()
    assert second["expires_at"] > grant["expires_at"]
    assert client.post(f"{OPS}/chat-oversight/{second['id']}/end", headers=who("co2")).status_code == 403
    assert client.post(f"{OPS}/chat-oversight/{second['id']}/end", headers=who("dh14")).status_code == 200
    with db.session_factory() as s, s.begin():
        s.get(SupportTicket, "tk-report").status = "closed"
    third = client.post(url, headers=who("co1"), json={"reason_code": "x"})
    assert reason(third) == "ticket_closed"


def test_reports_block_the_chat_and_another_head_lifts(client: TestClient, db: Database) -> None:
    job = _job(db)
    queue = client.get(f"{OPS}/departments/D14/queue", headers=who("co1"), params={"kind": "chat_report"}).json()
    assert [i["ref"] for i in queue["items"]] == ["tk-report"]
    assert reason(client.post(f"{OPS}/conversations/tk-booking/moderation", headers=who("co1"),
                              json={"decision": "block", "reason_code": "abuse"})) == "not_a_report"
    blocked = client.post(f"{OPS}/conversations/tk-report/moderation", headers=who("co1"),
                          json={"decision": "block", "reason_code": "abuse"})
    assert blocked.status_code == 201, blocked.text
    decision = blocked.json()
    assert reason(client.post(f"{OPS}/conversations/tk-report/moderation", headers=who("dh14"),
                              json={"decision": "no_action", "reason_code": "x"})) == "already_decided"
    assert client.get(f"{API}/internal/chat/status", headers=SERVICE, params={"job_id": job}).json()["blocked"]
    assert client.get(f"{OPS}/departments/D14/queue", headers=who("co1"),
                      params={"kind": "chat_report"}).json()["items"] == []
    lift = f"{OPS}/chat-moderation/{decision['id']}/lift"
    assert client.post(lift, headers=who("co2"), json={"reason_code": "resolved"}).status_code == 403  # head only
    lifted = client.post(lift, headers=who("dh14"), json={"reason_code": "resolved"})
    assert lifted.status_code == 200 and lifted.json()["lifted_by"] == "stf-dh14"
    assert not client.get(f"{API}/internal/chat/status", headers=SERVICE, params={"job_id": job}).json()["blocked"]
    assert reason(client.post(lift, headers=who("dh14"), json={"reason_code": "again"})) == "state_changed"


def test_the_head_who_blocked_never_lifts(client: TestClient) -> None:
    decision = client.post(f"{OPS}/conversations/tk-report/moderation", headers=who("dh14"),
                           json={"decision": "block", "reason_code": "abuse"}).json()
    refused = client.post(f"{OPS}/chat-moderation/{decision['id']}/lift", headers=who("dh14"),
                          json={"reason_code": "resolved"})
    assert refused.status_code == 409 and reason(refused) == "separation_of_duties"


def test_the_routes_are_absent_without_the_switch(db: Database, tmp_path: Path, clock: Clock) -> None:
    off = next(gates_app(db, tmp_path / "kyc2", now=clock, internal_service_auth_provider="dev"))
    assert off.get(f"{OPS}/conversations", headers=who("co1")).status_code == 404
    assert off.get(f"{API}/internal/chat/status", headers=SERVICE, params={"job_id": "j"}).status_code == 404
