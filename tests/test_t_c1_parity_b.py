"""C1 section 3 T item 3, parity batch B (OLD_ADMIN_PARITY PM-01, PM-14, PM-20, PM-25): the derived notification
bell with read marks, partner re-review cases, two-person minimum app versions and announcements, and the public app
reads. SQLite; Entra-shaped staff tokens; synthetic data; no network."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who
from tests.production_auth import TENANT

OPS = f"{API}/operations"


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        for name, role, head in (("sa1", "sa", None), ("sa2", "sa", None), ("pa1", "pa", None), ("dh9", "dh", "D9")):
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name, active=True))
            s.flush()
            s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if head:
                s.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=head,
                                                is_head=True, granted_by="test"))
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=lambda: NOW)


def _ids(client: TestClient, name: str, **params: object) -> set[str]:
    body = client.get(f"{OPS}/notifications", headers=who(name), params=params or None).json()
    return {n["id"] for n in body["items"]}


def test_re_review_two_person_and_queue(client: TestClient, db: Database) -> None:
    url = f"{OPS}/partners/w-1001/re-reviews"
    assert reason(client.post(url, headers=who("cs1"), json={"trigger": "profile_edit"})) == "department_scope"
    assert reason(client.post(url, headers=who("pm1"), json={"trigger": "profile_edit",
                                                             "note": "call 9800000101"})) == "contact_in_text"
    assert reason(client.post(f"{OPS}/partners/nope/re-reviews", headers=who("pm1"),
                              json={"trigger": "profile_edit"})) == "partner_not_found"
    case = client.post(url, headers=who("pm1"), json={"trigger": "profile_edit", "note": "bank changed"})
    assert case.status_code == 201, case.text
    rr = case.json()
    assert rr["id"] == "rr-1" and rr["due_at"] == (NOW + timedelta(hours=48)).isoformat() and rr["sla_state"] == "ok"
    assert reason(client.post(url, headers=who("vo1"), json={"trigger": "profile_edit"})) == "re_review_open"
    queue = client.get(f"{OPS}/departments/D11/queue", headers=who("vo1"), params={"kind": "re_review"}).json()
    assert [(i["ref"], i["two_person"], i["can_claim"]) for i in queue["items"]] == [("rr-1", True, True)]
    assert "approval:re_review:rr-1" in _ids(client, "vo1") and "approval:re_review:rr-1" not in _ids(client, "pm1")
    decide = f"{OPS}/re-reviews/rr-1/decide"
    assert reason(client.post(decide, headers=who("pm1"), json={"decision": "approve"})) == "department_scope"
    assert client.post(decide, headers=who("vo1"), json={"decision": "reject"}).status_code == 422  # needs a reason
    assert client.post(decide, headers=who("vo1"), json={"decision": "approve"}).json()["state"] == "approved"
    assert reason(client.post(decide, headers=who("dh11"), json={"decision": "approve"})) == "already_decided"
    assert client.get(f"{OPS}/re-reviews", headers=who("au1")).json()["total"] == 0
    assert client.get(f"{OPS}/re-reviews", headers=who("au1"), params={"state": "approved"}).json()["total"] == 1
    # The opener never decides (VO opens, the other VO decides).
    own = client.post(url, headers=who("vo1"), json={"trigger": "skills_edit"}).json()["id"]
    assert reason(client.post(f"{OPS}/re-reviews/{own}/decide", headers=who("vo1"),
                              json={"decision": "approve"})) == "two_person_rule"
    assert reason(client.post(f"{OPS}/work-items/re_review/{own}/claim", headers=who("vo1"))) == "two_person_rule"
    assert client.post(f"{OPS}/re-reviews/{own}/decide", headers=who("vo2"),
                       json={"decision": "reject", "reason_code": "documents_mismatch"}).json()["state"] == "rejected"
    with db.session_factory() as s:
        kinds = sorted(s.scalars(select(StaffAuditEvent.kind).where(StaffAuditEvent.kind.like("partner.re_review%"))))
    assert kinds == ["partner.re_review_approved", "partner.re_review_opened", "partner.re_review_opened",
                     "partner.re_review_rejected"]


def test_app_versions_two_person_and_public_read(client: TestClient) -> None:
    public = f"{API}/app-config/versions/customer"
    assert client.get(public).json() == {"app": "customer", "platforms": {"android": None, "ios": None}}
    body = {"app": "customer", "platform": "android", "min_version": "1.4.0", "latest_version": "1.5", "reason_code":
            "security_fix"}
    assert reason(client.post(f"{OPS}/app-versions", headers=who("sa1"), json=body)) == "department_scope"
    assert client.post(f"{OPS}/app-versions", headers=who("pa1"),
                       json={**body, "latest_version": "1.3.9"}).status_code == 422
    assert client.post(f"{OPS}/app-versions", headers=who("pa1"), json={**body, "min_version": "v1"}).status_code == 422
    made = client.post(f"{OPS}/app-versions", headers=who("pa1"), json=body)
    assert made.status_code == 201 and made.json()["id"] == "av-1"
    assert reason(client.post(f"{OPS}/app-versions", headers=who("pa1"), json=body)) == "proposal_pending"
    queue = client.get(f"{OPS}/departments/D12/queue", headers=who("sa1"),
                       params={"kind": "app_version_approval"}).json()["items"]
    assert [i["ref"] for i in queue] == ["av-1"]
    decide = f"{OPS}/app-versions/av-1/decide"
    assert reason(client.post(decide, headers=who("pa1"), json={"decision": "approve"})) == "department_scope"
    assert client.get(public).json()["platforms"]["android"] is None  # pending is not policy
    approved = client.post(decide, headers=who("sa1"), json={"decision": "approve"})
    assert approved.status_code == 200 and approved.json()["state"] == "approved"
    assert reason(client.post(decide, headers=who("sa2"), json={"decision": "approve"})) == "already_decided"
    assert client.get(public).json()["platforms"]["android"] == {"min_version": "1.4.0", "latest_version": "1.5",
                                                                 "since": NOW.isoformat()}
    listed = client.get(f"{OPS}/app-versions", headers=who("au1")).json()
    assert listed["pending"] == [] and listed["policy"]["customer"]["android"]["min_version"] == "1.4.0"
    assert reason(client.get(f"{OPS}/app-versions", headers=who("cs1"))) == "department_scope"
    assert client.get(f"{API}/app-config/versions/admin").status_code == 422


def test_a_rejected_version_frees_the_slot_and_is_never_policy(client: TestClient) -> None:
    # PA and SA are never one person (P4 11A), so the proposer can never approve; the database check backs it up.
    body = {"app": "partner", "platform": "ios", "min_version": "2.0", "reason_code": "api_change"}
    assert client.post(f"{OPS}/app-versions", headers=who("pa1"), json=body).status_code == 201
    assert client.post(f"{OPS}/work-items/app_version_approval/av-1/claim", headers=who("sa1")).status_code == 200
    assert client.post(f"{OPS}/app-versions/av-1/decide", headers=who("sa2"),
                       json={"decision": "reject"}).status_code == 422  # a rejection needs a reason
    assert client.post(f"{OPS}/app-versions/av-1/decide", headers=who("sa2"),
                       json={"decision": "reject", "note": "wait for the store review"}).json()["state"] == "rejected"
    assert client.get(f"{API}/app-config/versions/partner").json()["platforms"]["ios"] is None
    assert client.post(f"{OPS}/app-versions", headers=who("pa1"), json=body).json()["id"] == "av-2"


def test_announcements_two_person_window_and_public_read(client: TestClient) -> None:
    body = {"audience": "partners", "title": "New feature", "body": "Weekly payouts now show each job.",
            "starts_at": (NOW - timedelta(hours=1)).isoformat(), "ends_at": (NOW + timedelta(days=7)).isoformat()}
    assert reason(client.post(f"{OPS}/announcements", headers=who("pm1"), json=body)) == "department_scope"
    assert reason(client.post(f"{OPS}/announcements", headers=who("cs1"),
                              json={**body, "body": "Mail us at help@example.com"})) == "contact_in_text"
    assert reason(client.post(f"{OPS}/announcements", headers=who("cs1"),
                              json={**body, "body": "See https://example.com"})) == "link_in_text"
    assert client.post(f"{OPS}/announcements", headers=who("cs1"),
                       json={**body, "starts_at": "2026-11-19T10:00:00"}).status_code == 422  # no time zone
    assert client.post(f"{OPS}/announcements", headers=who("cs1"), json={**body, "ends_at": body["starts_at"]}
                       ).status_code == 422
    made = client.post(f"{OPS}/announcements", headers=who("cs1"), json=body).json()
    assert made["id"] == "an-1" and made["state"] == "pending" and made["live"] is False
    public = f"{API}/app-config/announcements"
    assert client.get(public, params={"audience": "partners"}).json()["items"] == []
    assert "approval:announcement_approval:an-1" in _ids(client, "dh9")
    decide = f"{OPS}/announcements/an-1/decide"
    assert reason(client.post(decide, headers=who("cs1"), json={"decision": "approve"})) == "department_scope"
    assert client.post(decide, headers=who("dh9"), json={"decision": "approve"}).json()["live"] is True
    assert [a["id"] for a in client.get(public, params={"audience": "partners"}).json()["items"]] == ["an-1"]
    assert client.get(public, params={"audience": "customers"}).json()["items"] == []
    assert client.get(public, params={"audience": "partners", "language": "te"}).json()["items"] == []
    # The head who proposes waits for another head or SA.
    own = client.post(f"{OPS}/announcements", headers=who("dh9"), json={**body, "audience": "both"}).json()["id"]
    assert reason(client.post(f"{OPS}/announcements/{own}/decide", headers=who("dh9"),
                              json={"decision": "approve"})) == "two_person_rule"
    assert client.post(f"{OPS}/announcements/{own}/decide", headers=who("sa1"),
                       json={"decision": "approve"}).status_code == 200
    assert len(client.get(public, params={"audience": "customers"}).json()["items"]) == 1
    # Unpublish is one person (safety) and needs a reason.
    unpub = f"{OPS}/announcements/an-1/unpublish"
    assert reason(client.post(unpub, headers=who("cs1"), json={"reason_code": "wrong_text"})) == "department_scope"
    assert client.post(unpub, headers=who("dh9"), json={"reason_code": "wrong_text"}).json()["state"] == "unpublished"
    assert reason(client.post(unpub, headers=who("dh9"), json={"reason_code": "wrong_text"})) == "not_published"
    assert [a["id"] for a in client.get(public, params={"audience": "partners"}).json()["items"]] == [own]
    future = client.post(f"{OPS}/announcements", headers=who("cs1"),
                         json={**body, "starts_at": (NOW + timedelta(days=1)).isoformat()}).json()["id"]
    client.post(f"{OPS}/announcements/{future}/decide", headers=who("dh9"), json={"decision": "approve"})
    assert [a["id"] for a in client.get(public, params={"audience": "partners"}).json()["items"]] == [own]
    listed = client.get(f"{OPS}/announcements", headers=who("au1"), params={"state": "published"}).json()
    assert {a["id"]: a["live"] for a in listed["items"]} == {own: True, future: False}


def test_notification_bell_read_marks_and_scope(client: TestClient, db: Database) -> None:
    client.post(f"{OPS}/partners/w-1001/re-reviews", headers=who("pm1"), json={"trigger": "profile_edit"})
    client.post(f"{OPS}/handoffs", headers=who("io1"),
                json={"from_department": "D4", "to_department": "D9", "note": "customer asked for a call back"})
    cs = client.get(f"{OPS}/notifications", headers=who("cs1")).json()
    assert "handoff:ho-1" in {n["id"] for n in cs["items"]} and cs["unread_count"] == cs["total"]
    assert all(set(n) >= {"id", "severity", "title", "case_id", "created_at", "read"} for n in cs["items"])
    assert "approval:re_review:rr-1" not in {n["id"] for n in cs["items"]}  # not CS's department
    assert _ids(client, "au1") == set()  # AU never acts
    vo = client.get(f"{OPS}/notifications/count", headers=who("vo1")).json()
    assert vo["unread_count"] >= 1
    marked = client.post(f"{OPS}/notifications/read", headers=who("vo1"),
                         json={"ids": ["approval:re_review:rr-1", "made-up"]}).json()
    assert marked["marked"] == 1 and marked["ignored"] == 1 and marked["unread_count"] == vo["unread_count"] - 1
    assert "approval:re_review:rr-1" not in _ids(client, "vo1", unread=True)
    assert "approval:re_review:rr-1" in _ids(client, "vo2", unread=True)  # read marks are per person
    assert client.post(f"{OPS}/notifications/read", headers=who("vo1"), json={"all": True}).json()["unread_count"] == 0
    assert client.post(f"{OPS}/notifications/read", headers=who("vo1"), json={}).status_code == 422
    # Claimed work moves from "approval" (anyone eligible) to "assigned" (the holder).
    assert client.post(f"{OPS}/work-items/re_review/rr-1/claim", headers=who("vo2")).status_code == 200
    assert "assigned:re_review:rr-1" in _ids(client, "vo2", category="assigned")
    assert "approval:re_review:rr-1" not in _ids(client, "vo1")
    assert "9800000" not in str(client.get(f"{OPS}/notifications", headers=who("vo2")).json())
