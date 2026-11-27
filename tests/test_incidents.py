"""Phase 2.8C: the incident management MVP on a PRODUCTION-configured app
(Firebase workers, Entra staff; fakes, no network) — SQLite and the
disposable PostgreSQL.

Ownership, validation, idempotency, the Operations queue and approved
transition, role separation, worker/Operations visibility, the approved
Operations contact (or its explicit absence), the append-only audit history,
and that the job is never touched."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.core.clock import get_now
from app.db.session import Database
from app.incidents import service
from app.incidents.models import Incident, IncidentActorType, IncidentEvent, IncidentNote, IncidentStatus
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.workers.models import Worker
from tests.conftest import bearer
from tests.production_auth import (
    BOTH_OID, INACTIVE_OID, OPS_ID, FakeWorkerIdentityProvider, create_production_app, entra_token, ops, quality,
    seed_staff, worker_identity,
)
from tests.test_evidence_lifecycle import OTHER_WORKER_ID, WORKER_ID, add_job, database  # noqa: F401 - fixture

API = "/api/v1"
A, B = bearer("tok-worker-a"), bearer("tok-worker-b")
CUSTOMER = bearer("tok-customer")
NOW = datetime(2030, 1, 3, 5, 0, tzinfo=UTC)
PHONE = "+91 80 4000 0000"  # a test value, not a real contact


def _report(**overrides: Any) -> dict[str, Any]:
    return {"job_id": "job-a", "incident_type": "safety_hazard", "severity": "low", "title": "Wet floor",
            "description": "The bathroom floor is flooded near the socket.", **overrides}


def _key(n: int | str) -> dict[str, str]:
    return {"Idempotency-Key": f"incident-key-{n:0>4}"}


@pytest.fixture
def make_api(database: Database) -> Iterator[Callable[..., TestClient]]:
    seed_staff(database)
    with database.session_factory() as session, session.begin():
        for worker_id, uid in ((WORKER_ID, "uid-a"), (OTHER_WORKER_ID, "uid-b")):
            session.execute(update(Worker).where(Worker.id == worker_id)
                            .values(auth_provider="firebase", auth_subject=uid))
    add_job(database, "job-a")
    add_job(database, "job-b", worker_id=OTHER_WORKER_ID)
    clients: list[TestClient] = []

    def make(**settings: Any) -> TestClient:
        app = create_production_app(
            database, settings=settings,
            worker_identity_provider=FakeWorkerIdentityProvider({"tok-worker-a": worker_identity("uid-a"),
                                                                 "tok-worker-b": worker_identity("uid-b")}))
        app.dependency_overrides[get_now] = lambda: NOW
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def api(make_api: Callable[..., TestClient]) -> TestClient:
    return make_api(incident_operations_contact_phone=PHONE)


def _job_state(db: Database, job_id: str) -> tuple[Any, ...]:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        events = session.scalars(select(JobEvent.id).where(JobEvent.job_id == job_id)).all()
        return job.status, job.assigned_worker_id, job.updated_at, len(events)


def _count(db: Database, model: Any) -> int:
    with db.session_factory() as session:
        return len(session.scalars(select(model)).all())


def _create(api: TestClient, n: int = 1, headers: dict[str, str] = A, **overrides: Any) -> Any:
    return api.post(f"{API}/worker/incidents", headers={**headers, **_key(n)}, json=_report(**overrides))


# --- Worker: reporting ------------------------------------------------------------------------------------------

def test_the_assigned_worker_reports_on_their_job_and_the_job_is_untouched(api: TestClient,
                                                                         database: Database) -> None:
    before = _job_state(database, "job-a")
    response = _create(api)
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["status"], body["job_id"], body["severity"], body["acknowledged_at"]) == (
        "reported", "job-a", "low", None)
    assert body["urgent_contact"] is None  # low severity: no urgent contact
    assert [h["event_type"] for h in body["history"]] == ["reported"]
    assert body["notes"] == []
    assert _job_state(database, "job-a") == before  # no status, assignment, timestamp or job event change


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_urgent_reports_return_the_approved_operations_contact(api: TestClient, severity: str) -> None:
    body = _create(api, severity=severity).json()
    assert body["urgent_contact"] == {"available": True, "phone": PHONE}
    assert api.get(f"{API}/worker/incident-contact", headers=A).json() == {"available": True, "phone": PHONE}


def test_without_a_configured_contact_the_api_says_unavailable_and_never_invents_one(
        make_api: Callable[..., TestClient]) -> None:
    api = make_api()
    body = _create(api, severity="critical").json()
    assert body["urgent_contact"] == {"available": False, "phone": None}
    assert api.get(f"{API}/worker/incident-contact", headers=A).json() == {"available": False, "phone": None}


def test_a_worker_cannot_report_on_another_workers_or_an_unknown_job(api: TestClient, database: Database) -> None:
    assert _create(api, job_id="job-b").status_code == 403
    assert _create(api, 2, job_id="job-nope").status_code == 404
    assert _count(database, Incident) == 0 and _count(database, IncidentEvent) == 0


@pytest.mark.parametrize(("overrides", "headers"), [
    ({"incident_type": "fire"}, None),
    ({"severity": "urgent"}, None),
    ({"title": "   "}, None),
    ({"title": "x" * 121}, None),
    ({"description": ""}, None),
    ({"description": "x" * 2001}, None),
    ({"status": "acknowledged"}, None),  # a worker can't choose the status
    ({"worker_id": OTHER_WORKER_ID}, None),  # ...or whose report it is
    ({}, {}),  # no Idempotency-Key
    ({}, {"Idempotency-Key": "short"}),
])
def test_malformed_reports_are_refused_and_write_nothing(api: TestClient, database: Database,
                                                       overrides: dict[str, Any], headers: Any) -> None:
    response = api.post(f"{API}/worker/incidents", headers={**A, **(_key(1) if headers is None else headers)},
                        json=_report(**overrides))
    assert response.status_code == 422
    assert _count(database, Incident) == 0


def test_a_retried_report_is_recorded_once(api: TestClient, database: Database) -> None:
    first = _create(api)
    again = _create(api)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["id"] == first.json()["id"]
    assert _count(database, Incident) == 1 and _count(database, IncidentEvent) == 1
    reused = _create(api, title="Something else")
    assert reused.status_code == 409 and reused.json()["error"]["details"] == {"idempotency_key": "incident-key-0001"}
    # The key is per worker: worker B's own report under the same key is separate.
    assert _create(api, headers=B, job_id="job-b").status_code == 201


# --- Worker: reading and notes ----------------------------------------------------------------------------------

def test_workers_read_only_their_own_incidents(api: TestClient) -> None:
    mine = _create(api).json()["id"]
    theirs = _create(api, 2, headers=B, job_id="job-b").json()["id"]
    listed = api.get(f"{API}/worker/incidents", headers=A).json()
    assert [i["id"] for i in listed["items"]] == [mine] and listed["total"] == 1
    assert api.get(f"{API}/worker/incidents/{theirs}", headers=A).status_code == 404  # not disclosed
    assert api.post(f"{API}/worker/incidents/{theirs}/notes", headers={**A, **_key(9)},
                    json={"body": "x"}).status_code == 404


def test_workers_never_see_operations_notes_staff_identities_or_reasons(api: TestClient) -> None:
    incident = _create(api, severity="high").json()["id"]
    assert api.post(f"{API}/worker/incidents/{incident}/notes", headers={**A, **_key(2)},
                    json={"body": "The customer moved the cable."}).status_code == 201
    assert api.post(f"{API}/operations/incidents/{incident}/notes", headers={**ops(), **_key(3)},
                    json={"body": "INTERNAL: check this worker's training record."}).status_code == 201
    assert api.post(f"{API}/operations/incidents/{incident}/status", headers=ops(),
                    json={"to_status": "acknowledged", "reason": "INTERNAL-REASON"}).status_code == 200
    seen = api.get(f"{API}/worker/incidents/{incident}", headers=A)
    body = seen.json()
    assert [n["body"] for n in body["notes"]] == ["The customer moved the cable."]
    assert [(h["event_type"], h["to_status"]) for h in body["history"]] == [
        ("reported", None), ("status_changed", "acknowledged")]
    assert body["status"] == "acknowledged" and body["acknowledged_at"] is not None
    for secret in ("INTERNAL", OPS_ID, "actor_id", "author_id"):
        assert secret not in seen.text


def test_a_retried_note_is_recorded_once(api: TestClient, database: Database) -> None:
    incident = _create(api).json()["id"]
    path = f"{API}/worker/incidents/{incident}/notes"
    first = api.post(path, headers={**A, **_key(2)}, json={"body": "More detail."})
    again = api.post(path, headers={**A, **_key(2)}, json={"body": "More detail."})
    assert (first.status_code, again.status_code) == (201, 200) and first.json()["id"] == again.json()["id"]
    assert api.post(path, headers={**A, **_key(2)}, json={"body": "Different."}).status_code == 409
    assert api.post(path, headers={**A, **_key(3)}, json={"body": "  "}).status_code == 422
    assert _count(database, IncidentNote) == 1


def test_notes_written_at_the_same_instant_keep_the_order_they_were_written_in(api: TestClient) -> None:
    """Phase 2.9A (Phase 2.8E R8): the clock is fixed, so every note shares
    one `created_at`. They come back in writing order — not in the order of
    their random ids — for Operations (all notes) and the worker (theirs)."""
    incident = _create(api).json()["id"]
    written = []
    for n in range(10, 18):
        by_worker = n % 2 == 1
        body = f"{'Worker' if by_worker else 'Operations'} note {n}"
        response = api.post(f"{API}/{'worker' if by_worker else 'operations'}/incidents/{incident}/notes",
                            headers={**(A if by_worker else ops()), **_key(n)}, json={"body": body})
        assert response.status_code == 201, response.text
        written.append(body)
    operations_view = api.get(f"{API}/operations/incidents/{incident}", headers=ops()).json()["notes"]
    assert [note["body"] for note in operations_view] == written
    worker_view = api.get(f"{API}/worker/incidents/{incident}", headers=A).json()["notes"]
    assert [note["body"] for note in worker_view] == [body for body in written if body.startswith("Worker")]


# --- Operations -------------------------------------------------------------------------------------------------

def test_operations_see_the_queue_and_the_full_audited_record(api: TestClient) -> None:
    low = _create(api).json()["id"]
    critical = _create(api, 2, headers=B, job_id="job-b", severity="critical").json()["id"]
    queue = api.get(f"{API}/operations/incidents", headers=ops()).json()
    assert {i["id"] for i in queue["items"]} == {low, critical} and queue["total"] == 2  # same time: id tiebreak
    only = api.get(f"{API}/operations/incidents?severity=critical", headers=ops()).json()
    assert [i["id"] for i in only["items"]] == [critical] and only["items"][0]["worker_id"] == OTHER_WORKER_ID
    assert api.get(f"{API}/operations/incidents?status=resolved", headers=ops()).status_code == 422  # not a status

    detail = api.get(f"{API}/operations/incidents/{low}", headers=ops()).json()
    assert (detail["job_status"], detail["allowed_transitions"]) == ("in_progress", ["acknowledged"])
    assert detail["history"][0]["actor_type"] == "worker" and detail["history"][0]["actor_id"] == WORKER_ID


def test_operations_acknowledge_once_and_every_other_move_is_refused(api: TestClient, database: Database) -> None:
    incident = _create(api).json()["id"]
    path = f"{API}/operations/incidents/{incident}/status"
    before = _job_state(database, "job-a")
    done = api.post(path, headers=ops(), json={"to_status": "acknowledged", "reason": "Called the worker."})
    assert done.status_code == 200
    record = done.json()
    assert (record["status"], record["allowed_transitions"]) == ("acknowledged", [])
    change = record["history"][-1]
    assert (change["from_status"], change["to_status"], change["actor_id"], change["details"]) == (
        "reported", "acknowledged", OPS_ID, {"reason": "Called the worker."})
    for target in ("acknowledged", "reported"):
        refused = api.post(path, headers=ops(), json={"to_status": target})
        assert refused.status_code == 409 and refused.json()["error"]["details"]["reason"] == "invalid_transition"
    for unknown in ("resolved", "closed", "cancelled", "under_review"):  # not decided (I-5): not accepted at all
        assert api.post(path, headers=ops(), json={"to_status": unknown}).status_code == 422
    assert _job_state(database, "job-a") == before


def test_a_status_change_that_loses_a_race_writes_nothing(api: TestClient, database: Database) -> None:
    incident_id = _create(api).json()["id"]
    with database.session_factory() as stale_session:
        stale = stale_session.get(Incident, incident_id)
        assert stale is not None and stale.status == "reported"
        assert api.post(f"{API}/operations/incidents/{incident_id}/status", headers=ops(),
                        json={"to_status": "acknowledged"}).status_code == 200  # another operator won
        events_before = _count(database, IncidentEvent)
        with pytest.raises(service.ApiError) as lost:
            service.change_status(stale_session, stale, IncidentStatus.ACKNOWLEDGED,
                                  service.Actor(IncidentActorType.OPERATIONS, "stf-late"), NOW, None)
        stale_session.rollback()
    assert lost.value.details == {"reason": "stale_status"}
    assert _count(database, IncidentEvent) == events_before


def test_only_operations_reach_the_queue(api: TestClient) -> None:
    incident = _create(api).json()["id"]
    both, inactive = bearer(entra_token(BOTH_OID)), bearer(entra_token(INACTIVE_OID))
    for method, path, body in (("GET", "/operations/incidents", None),
                               ("GET", f"/operations/incidents/{incident}", None),
                               ("POST", f"/operations/incidents/{incident}/notes", {"body": "x"}),
                               ("POST", f"/operations/incidents/{incident}/status", {"to_status": "acknowledged"})):
        def call(headers: dict[str, str]) -> int:
            return api.request(method, f"{API}{path}", headers={**headers, **_key(7)}, json=body).status_code
        assert call(quality()) == 403      # a Quality Reviewer is not Operations
        assert call(inactive) == 403       # inactive staff
        for nobody in (A, CUSTOMER, {}):   # workers and customers are not staff
            assert call(nobody) == 401
    assert api.get(f"{API}/operations/incidents", headers=both).status_code == 200  # holds the grant
    # Staff are not workers: the worker routes refuse staff tokens.
    assert api.get(f"{API}/worker/incidents", headers=ops()).status_code == 401
    assert _create(api, 3, headers=CUSTOMER).status_code == 401


def test_the_audit_history_is_append_only_and_complete(api: TestClient, database: Database) -> None:
    incident = _create(api).json()["id"]
    api.post(f"{API}/worker/incidents/{incident}/notes", headers={**A, **_key(2)}, json={"body": "Note 1"})
    api.post(f"{API}/operations/incidents/{incident}/notes", headers={**ops(), **_key(3)}, json={"body": "Ops 1"})
    api.post(f"{API}/operations/incidents/{incident}/status", headers=ops(), json={"to_status": "acknowledged"})
    with database.session_factory() as session:
        history = session.execute(select(IncidentEvent.event_type, IncidentEvent.actor_type, IncidentEvent.actor_id)
                                  .where(IncidentEvent.incident_id == incident).order_by(IncidentEvent.id)).all()
    assert [tuple(h) for h in history] == [("reported", "worker", WORKER_ID), ("note_added", "worker", WORKER_ID),
                                           ("note_added", "operations", OPS_ID),
                                           ("status_changed", "operations", OPS_ID)]
    for method in ("PUT", "PATCH", "DELETE"):  # no route edits or deletes anything
        for path in (f"/worker/incidents/{incident}", f"/operations/incidents/{incident}",
                     f"/operations/incidents/{incident}/notes"):
            assert api.request(method, f"{API}{path}", headers=ops()).status_code in (404, 405)


def test_incident_rows_hold_no_customer_or_location_data() -> None:
    columns = {c.name for c in Incident.__table__.columns}
    assert not columns & {"customer_name", "customer_id", "address", "area", "phone", "latitude", "longitude"}
