"""Console list (B_console_coverage mock rows): the E-57 stuck board with the contract roles and CR-B5 review
moderation (E-90c). SQLite; Entra-shaped staff tokens; synthetic data only; no network."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.jobs.models import Job
from app.ratings.models import JobRating
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from tests.production_auth import TENANT

ON = {"instant_operations_alerts_enabled": True, "instant_alert_acks_enabled": True}
BOARD = f"{API}/operations/stuck-board"


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        for name, role, head in (("dh10", "dh", "D10"), ("sa1", "sa", None)):
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name, active=True))
            s.flush()
            s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if head:
                s.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=head,
                                                is_head=True, granted_by="test"))
        job = s.get(Job, "job-1001")
        job.status, job.updated_at = "requested", NOW - timedelta(hours=1)
        s.add_all([JobRating(id="rt-1", job_id="job-1002", party="customer", rater_id="c-1", ratee_id="w-1001",
                             stars=1, tags=[], comment="bad", created_at=NOW - timedelta(hours=2)),
                   JobRating(id="rt-2", job_id="job-1003", party="customer", rater_id="c-2", ratee_id="w-1001",
                             stars=5, tags=[], comment=None, created_at=NOW - timedelta(hours=1))])
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=lambda: NOW, **ON)


def test_the_stuck_board_roles_and_acknowledgement(client: TestClient, db: Database) -> None:
    for name in ("io1", "oc1", "dh4", "sa1", "au1"):
        assert client.get(BOARD, headers=who(name)).status_code == 200, name
    for name in ("cs1", "dh7", "pm1"):
        assert client.get(BOARD, headers=who(name)).status_code == 403, name
    items = client.get(BOARD, headers=who("oc1")).json()["items"]
    [item] = [i for i in items if i["job_id"] == "job-1001"]
    assert item["kind"] == "requested_awaiting_validation" and item["acknowledged"] is False
    url = f"{BOARD}/acknowledgements"
    assert client.post(url, headers=who("au1"), json={"key": item["key"]}).status_code == 403
    first = client.post(url, headers=who("oc1"), json={"key": item["key"], "note": "calling the customer"})
    assert first.status_code == 201, first.text
    assert first.json()["acknowledged"] is True
    again = client.post(url, headers=who("dh4"), json={"key": item["key"]})
    assert again.status_code == 200 and again.json()["acknowledgement"]["by"] == "stf-oc1"
    assert reason(client.post(url, headers=who("io1"), json={"key": "nope"})) == "alert_not_active"
    with db.session_factory() as s:
        assert s.scalars(select(StaffAuditEvent.kind).where(StaffAuditEvent.kind == "alert.acknowledged")).all() == [
            "alert.acknowledged"]


def test_the_stuck_board_is_absent_while_off(db: Database, tmp_path: Path) -> None:
    for off in gates_app(db, tmp_path / "kyc"):
        assert reason(off.get(BOARD, headers=who("io1"))) == "alerts_off"


def test_review_moderation(client: TestClient, db: Database) -> None:
    listed = client.get(f"{API}/operations/reviews", headers=who("qr1"), params={"max_stars": 2})
    assert listed.status_code == 200, listed.text
    assert [(i["rating_id"], i["moderation_state"]) for i in listed.json()["items"]] == [("rt-1", "visible")]
    for name in ("cs1", "dh10", "au1"):
        assert client.get(f"{API}/operations/reviews", headers=who(name)).status_code == 200, name
    assert client.get(f"{API}/operations/reviews", headers=who("dh4")).status_code == 403
    hide = f"{API}/operations/reviews/rt-1/hide"
    assert client.post(hide, headers=who("cs1"), json={"reason_code": "abusive"}).status_code == 403
    assert reason(client.post(hide, headers=who("qr1"), json={"reason_code": "other"})) == "note_required"
    assert reason(client.post(f"{API}/operations/reviews/rt-x/hide", headers=who("qr1"),
                              json={"reason_code": "abusive"})) == "review_unknown"
    done = client.post(hide, headers=who("qr1"), json={"reason_code": "abusive"})
    assert done.status_code == 200 and (done.json()["moderation_state"], done.json()["changed"]) == ("hidden", True)
    assert client.post(hide, headers=who("dh10"), json={"reason_code": "abusive"}).json()["changed"] is False
    ratings = client.get(f"{API}/operations/jobs/job-1002/ratings", headers=who("qr1")).json()
    assert ratings["ratings"][0]["moderation_state"] == "hidden"
    hidden = client.get(f"{API}/operations/reviews", headers=who("qr1"), params={"state": "hidden"}).json()
    assert [i["rating_id"] for i in hidden["items"]] == ["rt-1"]
    back = client.post(f"{API}/operations/reviews/rt-1/restore", headers=who("dh10"),
                       json={"reason_code": "appeal_ok", "note": "checked"})
    assert back.json()["moderation_state"] == "visible"
    with db.session_factory() as s:
        kinds = s.scalars(select(StaffAuditEvent.kind).where(StaffAuditEvent.kind.like("review.%"))).all()
    assert sorted(kinds) == ["review.hidden", "review.restored"]


def test_the_partner_average_skips_hidden_reviews(client: TestClient, db: Database) -> None:
    from app.ratings import service

    with db.session_factory() as s:
        assert service.partner_aggregate(s, "w-1001").average == 3.0
    client.post(f"{API}/operations/reviews/rt-1/hide", headers=who("qr1"), json={"reason_code": "abusive"})
    with db.session_factory() as s:
        agg = service.partner_aggregate(s, "w-1001")
    assert (agg.count, agg.average) == (1, 5.0)
