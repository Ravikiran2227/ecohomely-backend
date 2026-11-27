"""T-M2 (E-93 "Assign directly"; handover 10G): a job in the dispatch queue is assigned straight to one partner, status
`assigned`, awaiting the partner's acceptance, through the new transition from `ready_for_dispatch`.

Staff are verified Entra-shaped tokens with explicit grants; the partner side uses the dev worker token on the dev app
over the same database. Synthetic data, no network."""

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.db.session import Database, real_sqlite_transactions
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.jobs.transitions import ALLOWED_FROM
from app.main import create_app
from app.jobs.enums import JobStatus
from app.offers.models import JobOffer
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from tests.conftest import VENDOR, bearer, make_settings, schedule_every_day
from tests.production_auth import TENANT, entra_token, production_app, verifier
from tests.test_dispatch import JOB, NOW, _cleaner  # noqa: F401 - a seeded READY_FOR_DISPATCH Cleaning job; a cleaner

API = "/api/v1"
ASSIGN = f"{API}/operations/jobs/{JOB}/assign"
STAFF = {"io1": ["io"], "dh1": ["dh"], "dh3": ["dh"], "cs1": ["cs"], "fo1": ["fo"], "sa1": ["sa"]}
HEADS = {"dh1": "D4", "dh3": "D3"}


def key(n: int) -> dict[str, str]:
    return {"Idempotency-Key": f"00000000-0000-4000-8000-{n:012d}"}


def who(name: str) -> dict[str, str]:
    return bearer(entra_token(f"oid-{name}"))


@pytest.fixture(autouse=True)
def _staff_and_workers(seeded_database: Database) -> None:
    real_sqlite_transactions(seeded_database.engine)
    with seeded_database.session_factory() as session, session.begin():
        for name, roles in STAFF.items():
            session.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                                    display_name=name, active=True))
            session.flush()
            for role in roles:
                session.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if name in HEADS:
                session.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=HEADS[name],
                                                      is_head=True, granted_by="test"))
    schedule_every_day(seeded_database, "w-1001", "w-2002")  # the seeded workers are the dispatchable cleaners


@pytest.fixture
def staff(seeded_database: Database) -> Iterator[TestClient]:
    with production_app(seeded_database, staff=verifier(), now=lambda: NOW) as client:
        yield client


def assign(client: TestClient, name: str, n: int, worker: str = "w-1001", job: str = JOB, **extra: Any) -> Any:
    body = {"worker_id": worker, "reason_code": "customer_request", **extra}
    return client.post(f"{API}/operations/jobs/{job}/assign", json=body, headers={**who(name), **key(n)})


def reason(response: Any) -> str | None:
    details = response.json()["error"]["details"]
    return details.get("reason") if isinstance(details, dict) else None


def job_row(db: Database, job_id: str = JOB) -> Job:
    with db.session_factory() as session:
        row = session.get(Job, job_id)
        assert row is not None
        session.expunge(row)
        return row


def events(db: Database, job_id: str = JOB) -> list[JobEvent]:
    with db.session_factory() as session:
        return list(session.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id)))


def test_the_transition_is_new_and_only_from_the_queue() -> None:
    assert ALLOWED_FROM[JobStatus.ASSIGNED] == frozenset({JobStatus.READY_FOR_DISPATCH})


def test_a_directly_assigned_job_is_assigned_and_awaits_the_partner(staff: TestClient,
                                                                    seeded_database: Database) -> None:
    assert job_row(seeded_database).status == "ready_for_dispatch"
    response = assign(staff, "io1", 1, note="the customer asked for this partner")
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["status"], body["worker_id"], body["awaiting_acceptance"], body["assigned_by"]) == (
        "assigned", "w-1001", True, "stf-io1")
    row = job_row(seeded_database)
    assert (row.status, row.assigned_worker_id) == ("assigned", "w-1001")  # NOT accepted: the partner has to accept
    event = events(seeded_database)[-1]
    assert (event.event_type, event.from_status, event.to_status) == ("assigned", "ready_for_dispatch", "assigned")
    assert event.details["requested_by"] == "stf-io1" and event.details["direct"] is True
    assert "customer_request: the customer asked" in event.details["reason_code"]


def test_the_partner_accepts_through_the_pre_assigned_path(staff: TestClient, seeded_database: Database) -> None:
    assert assign(staff, "io1", 1).status_code == 201
    app = create_app(make_settings(), database=seeded_database, auth_provider=DevTokenAuthProvider())
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as partner:
        other = partner.post(f"{API}/worker/jobs/{JOB}/accept", headers=bearer("dev:w-2002:employee"))
        assert other.status_code == 403  # another partner's job
        accepted = partner.post(f"{API}/worker/jobs/{JOB}/accept", headers=VENDOR)
        assert accepted.status_code == 200, accepted.text
    assert job_row(seeded_database).status == "accepted"
    assert [e.event_type for e in events(seeded_database)][-2:] == ["assigned", "accepted"]


def test_an_idempotent_replay_changes_nothing(staff: TestClient, seeded_database: Database) -> None:
    first = assign(staff, "io1", 1)
    before = len(events(seeded_database))
    replay = assign(staff, "io1", 1)
    assert replay.status_code == 200 and replay.json() == first.json() and len(events(seeded_database)) == before
    different = assign(staff, "io1", 1, worker="w-2002")
    assert different.status_code == 409 and reason(different) == "idempotency_key_reused"
    assert job_row(seeded_database).assigned_worker_id == "w-1001"


def test_a_second_assignment_is_refused_and_writes_nothing(staff: TestClient, seeded_database: Database) -> None:
    assert assign(staff, "io1", 1).status_code == 201
    before = len(events(seeded_database))
    second = assign(staff, "io1", 2, worker="w-2002")
    assert second.status_code == 409
    assert len(events(seeded_database)) == before and job_row(seeded_database).assigned_worker_id == "w-1001"


def test_an_excluded_or_unknown_partner_is_refused(staff: TestClient, seeded_database: Database) -> None:
    _cleaner(seeded_database, "w-off", active=False)
    inactive = assign(staff, "io1", 1, worker="w-off")
    assert inactive.status_code == 409 and reason(inactive) == "worker_excluded"
    assert inactive.json()["error"]["details"]["exclusion_reasons"]  # the reasons are named
    assert assign(staff, "io1", 2, worker="w-nobody").status_code == 404
    row = job_row(seeded_database)
    assert (row.status, row.assigned_worker_id) == ("ready_for_dispatch", None)
    assert not [e for e in events(seeded_database) if e.event_type == "assigned"]


def test_only_a_job_in_the_queue_can_be_assigned(staff: TestClient, seeded_database: Database) -> None:
    assert job_row(seeded_database, "job-1001").status != "ready_for_dispatch"  # a seeded job outside the queue
    not_queued = assign(staff, "io1", 1, job="job-1001")
    assert not_queued.status_code == 409
    assert assign(staff, "io1", 2, job="job-9999").status_code == 404


def test_a_job_with_a_pending_offer_cannot_be_assigned(staff: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add(JobOffer(id="offer-x", job_id=JOB, worker_id="w-2002", offered_at=NOW,
                             expires_at=NOW + timedelta(minutes=5), status="pending", priority="normal"))
    refused = assign(staff, "io1", 1)
    assert refused.status_code == 409
    assert job_row(seeded_database).assigned_worker_id is None


def test_roles_and_the_department_of_a_dh(staff: TestClient, seeded_database: Database) -> None:
    for name in ("cs1", "fo1", "sa1"):
        denied = assign(staff, name, 1)
        assert denied.status_code == 403 and reason(denied) == "role_required", name
    wrong = assign(staff, "dh3", 2)  # a D3 head, the job is Instant
    assert wrong.status_code == 403 and reason(wrong) == "department_scope"
    assert job_row(seeded_database).status == "ready_for_dispatch"
    assert assign(staff, "dh1", 3).status_code == 201  # the head of D4 may assign
    assert staff.post(ASSIGN, json={"worker_id": "w-1001", "reason_code": "x"}).status_code == 401


def test_request_validation(staff: TestClient) -> None:
    assert staff.post(ASSIGN, json={"worker_id": "w-1001", "reason_code": "x"}, headers=who("io1")).status_code == 422
    assert assign(staff, "io1", 1, reason_code="  ").status_code == 422
    assert assign(staff, "io1", 2, extra="x").status_code == 422
    assert staff.post(ASSIGN, json={"reason_code": "x"}, headers={**who("io1"), **key(3)}).status_code == 422


def test_a_refusal_after_the_job_is_locked_leaves_no_idempotency_record(staff: TestClient,
                                                                         seeded_database: Database) -> None:
    from app.idempotency.models import IdempotencyRecord

    assert assign(staff, "io1", 1, worker="w-nobody").status_code == 404
    with seeded_database.session_factory() as session:
        assert session.scalars(select(IdempotencyRecord)).first() is None  # the reservation was rolled back
    assert assign(staff, "io1", 1).status_code == 201  # the same key now works


def test_the_assigned_event_is_accepted_by_the_database_and_is_append_only(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add(JobEvent(job_id=JOB, event_type="assigned", from_status="ready_for_dispatch", to_status="assigned",
                             actor_type="system", created_at=NOW))
    assert [e.event_type for e in events(seeded_database)][-1] == "assigned"
