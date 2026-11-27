"""Phase 2.8D: the scope-change MVP on a PRODUCTION-configured app (Firebase
workers, Entra staff; fakes, no network) — SQLite and the disposable
PostgreSQL.

The request window (ARRIVED … CHECKLIST_COMPLETED), ownership, validation,
idempotency, the ONE Operations decision (a rejection needs a reason),
concurrent decisions, role separation, worker visibility, the append-only
audit history, and that the job is never changed (no price, schedule,
assignment, status, dispatch or job event)."""

import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.core.clock import get_now
from app.core.errors import ApiError
from app.db.session import Database
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.scope_changes import service
from app.scope_changes.models import ScopeChange, ScopeChangeActorType, ScopeChangeEvent, ScopeChangeStatus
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
WINDOW = ("arrived", "scope_confirmed", "in_progress", "checklist_completed")
OUTSIDE = ("assigned", "accepted", "en_route", "evidence_submitted", "customer_confirmation", "quality_review",
           "completed", "re_clean_required")


def _request(**overrides: Any) -> dict[str, Any]:
    return {"change_type": "additional_service", "priority": "medium", "title": "Balcony cleaning",
            "description": "The customer asked for the balcony too.", "requested_scope": "Clean the balcony (2 m2).",
            **overrides}


def _key(n: int | str) -> dict[str, str]:
    return {"Idempotency-Key": f"scope-key-{n:0>4}"}


@pytest.fixture
def api(database: Database) -> Iterator[TestClient]:
    seed_staff(database)
    with database.session_factory() as session, session.begin():
        for worker_id, uid in ((WORKER_ID, "uid-a"), (OTHER_WORKER_ID, "uid-b")):
            session.execute(update(Worker).where(Worker.id == worker_id)
                            .values(auth_provider="firebase", auth_subject=uid))
    add_job(database, "job-a")  # in_progress, worker A
    add_job(database, "job-b", worker_id=OTHER_WORKER_ID)
    app = create_production_app(
        database,
        worker_identity_provider=FakeWorkerIdentityProvider({"tok-worker-a": worker_identity("uid-a"),
                                                             "tok-worker-b": worker_identity("uid-b")}))
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _create(api: TestClient, n: int = 1, headers: dict[str, str] = A, job: str = "job-a", **overrides: Any) -> Any:
    return api.post(f"{API}/worker/jobs/{job}/scope-changes", headers={**headers, **_key(n)},
                    json=_request(**overrides))


def _job(db: Database, job_id: str) -> tuple[Any, ...]:
    """Everything a scope change must never touch."""
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        events = len(session.scalars(select(JobEvent.id).where(JobEvent.job_id == job_id)).all())
        offers = len(session.scalars(select(JobOffer.id).where(JobOffer.job_id == job_id)).all())
        return (job.status, job.assigned_worker_id, job.scheduled_at, job.estimated_duration_minutes, job.priority,
                job.package_id, job.package_version, job.quantity, job.territory_id, job.updated_at, events, offers)


def _count(db: Database, model: Any) -> int:
    with db.session_factory() as session:
        return len(session.scalars(select(model)).all())


def _set_status(db: Database, job_id: str, status: str) -> None:
    with db.session_factory() as session, session.begin():
        session.execute(update(Job).where(Job.id == job_id).values(status=status))


# --- Worker: requesting ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("status", WINDOW)
def test_the_assigned_worker_requests_on_site_and_the_job_is_untouched(api: TestClient, database: Database,
                                                                      status: str) -> None:
    _set_status(database, "job-a", status)
    before = _job(database, "job-a")
    response = _create(api, requested_quantity=2)
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["status"], body["job_id"], body["decided_at"], body["decision_reason"]) == (
        "pending", "job-a", None, None)
    assert body["original_scope"] == "Deep Home Cleaning"  # the job's booked package label
    assert body["requested_quantity"] == 2
    assert [h["event_type"] for h in body["history"]] == ["requested"]
    assert _job(database, "job-a") == before


@pytest.mark.parametrize("status", OUTSIDE)
def test_requests_outside_the_on_site_window_are_refused_and_write_nothing(api: TestClient, database: Database,
                                                                           status: str) -> None:
    _set_status(database, "job-a", status)
    response = _create(api)
    assert response.status_code == 409
    details = response.json()["error"]["details"]
    assert details["reason"] == "job_not_accepting_scope_changes" and details["job_status"] == status
    assert _count(database, ScopeChange) == 0 and _count(database, ScopeChangeEvent) == 0


def test_a_worker_cannot_request_on_another_workers_or_an_unknown_job(api: TestClient, database: Database) -> None:
    assert _create(api, job="job-b").status_code == 403
    assert _create(api, 2, job="job-nope").status_code == 404
    assert _count(database, ScopeChange) == 0


@pytest.mark.parametrize(("overrides", "headers"), [
    ({"change_type": "discount"}, None),
    ({"priority": "urgent"}, None),
    ({"title": "  "}, None),
    ({"title": "x" * 121}, None),
    ({"description": ""}, None),
    ({"requested_scope": "x" * 2001}, None),
    ({"requested_quantity": 0}, None),
    ({"requested_quantity": -1}, None),
    ({"requested_quantity": "2"}, None),
    ({"requested_quantity": 10_001}, None),
    ({"price": 500}, None),             # no financial field exists
    ({"status": "approved"}, None),     # a worker can't decide
    ({"job_id": "job-b"}, None),        # the job comes from the path only
    ({}, {}),                           # no Idempotency-Key
    ({}, {"Idempotency-Key": "bad key!"}),
])
def test_malformed_requests_are_refused_and_write_nothing(api: TestClient, database: Database,
                                                        overrides: dict[str, Any], headers: Any) -> None:
    response = api.post(f"{API}/worker/jobs/job-a/scope-changes",
                        headers={**A, **(_key(1) if headers is None else headers)}, json=_request(**overrides))
    assert response.status_code == 422
    assert _count(database, ScopeChange) == 0


def test_a_retried_request_is_recorded_once(api: TestClient, database: Database) -> None:
    first, again = _create(api), _create(api)
    assert (first.status_code, again.status_code) == (201, 200) and again.json()["id"] == first.json()["id"]
    assert _count(database, ScopeChange) == 1 and _count(database, ScopeChangeEvent) == 1
    assert _create(api, title="Something else").status_code == 409
    _set_status(database, "job-a", "evidence_submitted")
    assert _create(api).status_code == 200  # a replay still answers after the window closed
    assert _create(api, headers=B, job="job-b").status_code == 201  # keys are per worker


# --- Worker: reading -------------------------------------------------------------------------------------------

def test_workers_read_only_their_own_requests(api: TestClient) -> None:
    mine = _create(api).json()["id"]
    theirs = _create(api, 2, headers=B, job="job-b").json()["id"]
    assert [i["id"] for i in api.get(f"{API}/worker/scope-changes", headers=A).json()["items"]] == [mine]
    assert [i["id"] for i in api.get(f"{API}/worker/jobs/job-a/scope-changes", headers=A).json()["items"]] == [mine]
    assert api.get(f"{API}/worker/jobs/job-b/scope-changes", headers=A).status_code == 403
    assert api.get(f"{API}/worker/scope-changes/{theirs}", headers=A).status_code == 404


def test_the_worker_sees_the_decision_and_its_reason_but_no_staff_identity(api: TestClient) -> None:
    change = _create(api).json()["id"]
    assert api.post(f"{API}/operations/scope-changes/{change}/decision", headers=ops(),
                    json={"decision": "rejected", "reason": "Not part of this booking; book it separately."}
                    ).status_code == 200
    seen = api.get(f"{API}/worker/scope-changes/{change}", headers=A)
    body = seen.json()
    assert (body["status"], body["decision_reason"]) == ("rejected", "Not part of this booking; book it separately.")
    assert [(h["event_type"], h["to_status"]) for h in body["history"]] == [("requested", None),
                                                                            ("decided", "rejected")]
    assert OPS_ID not in seen.text and "actor_id" not in seen.text


# --- Operations ------------------------------------------------------------------------------------------------

def test_operations_queue_and_detail(api: TestClient) -> None:
    first = _create(api).json()["id"]
    second = _create(api, 2, headers=B, job="job-b").json()["id"]
    queue = api.get(f"{API}/operations/scope-changes?status=pending", headers=ops()).json()
    assert {i["id"] for i in queue["items"]} == {first, second} and queue["total"] == 2
    assert api.get(f"{API}/operations/scope-changes?job_id=job-b", headers=ops()).json()["items"][0]["worker_id"] \
        == OTHER_WORKER_ID
    assert api.get(f"{API}/operations/scope-changes?status=draft", headers=ops()).status_code == 422
    detail = api.get(f"{API}/operations/scope-changes/{first}", headers=ops()).json()
    assert (detail["job_status"], detail["allowed_decisions"]) == ("in_progress", ["approved", "rejected"])
    assert detail["history"][0]["actor_id"] == WORKER_ID


@pytest.mark.parametrize(("decision", "reason"), [("approved", None), ("approved", "Fine."),
                                                  ("rejected", "Book separately.")])
def test_one_decision_is_final_and_never_changes_the_job(api: TestClient, database: Database, decision: str,
                                                       reason: str | None) -> None:
    change = _create(api).json()["id"]
    before = _job(database, "job-a")
    path = f"{API}/operations/scope-changes/{change}/decision"
    body = {"decision": decision, **({"reason": reason} if reason else {})}
    done = api.post(path, headers=ops(), json=body)
    assert done.status_code == 200, done.text
    record = done.json()
    assert (record["status"], record["decision_reason"], record["allowed_decisions"]) == (decision, reason, [])
    assert record["history"][-1]["actor_id"] == OPS_ID
    for again in ({"decision": "approved"}, {"decision": "rejected", "reason": "x"}):
        refused = api.post(path, headers=ops(), json=again)
        assert refused.status_code == 409 and refused.json()["error"]["details"]["reason"] == "already_decided"
    assert _job(database, "job-a") == before  # no price, schedule, assignment, status, dispatch or job event
    with database.session_factory() as session:
        assert len(session.scalars(select(ScopeChangeEvent).where(ScopeChangeEvent.event_type == "decided")).all()) == 1


def test_a_rejection_needs_a_reason_and_invalid_decisions_are_refused(api: TestClient, database: Database) -> None:
    change = _create(api).json()["id"]
    path = f"{API}/operations/scope-changes/{change}/decision"
    for body in ({"decision": "rejected"}, {"decision": "rejected", "reason": "   "}, {"decision": "pending"},
                 {"decision": "cancelled"}, {"decision": "approved", "price": 100}):
        assert api.post(path, headers=ops(), json=body).status_code == 422, body
    with database.session_factory() as session:
        assert session.get(ScopeChange, change).status == "pending"  # type: ignore[union-attr]
    assert _count(database, ScopeChangeEvent) == 1


def test_a_decision_that_loses_a_race_writes_nothing(api: TestClient, database: Database) -> None:
    change_id = _create(api).json()["id"]
    with database.session_factory() as stale_session:
        stale = stale_session.get(ScopeChange, change_id)
        assert stale is not None and stale.status == "pending"
        assert api.post(f"{API}/operations/scope-changes/{change_id}/decision", headers=ops(),
                        json={"decision": "approved"}).status_code == 200  # another operator won
        with pytest.raises(ApiError) as lost:
            service.decide(stale_session, stale, ScopeChangeStatus.REJECTED, "late",
                           service.Actor(ScopeChangeActorType.OPERATIONS, "stf-late"), NOW)
        stale_session.rollback()
    assert lost.value.details == {"reason": "already_decided"}
    with database.session_factory() as session:
        assert session.get(ScopeChange, change_id).status == "approved"  # type: ignore[union-attr]
    assert _count(database, ScopeChangeEvent) == 2  # requested + one decision


def test_simultaneous_conflicting_decisions_record_exactly_one(api: TestClient, database: Database) -> None:
    change_id = _create(api).json()["id"]
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def decide(decision: ScopeChangeStatus, reason: str | None) -> None:
        with database.session_factory() as session:
            change = session.get(ScopeChange, change_id)
            assert change is not None
            barrier.wait()
            try:
                service.decide(session, change, decision, reason,
                               service.Actor(ScopeChangeActorType.OPERATIONS, f"stf-{decision.value}"), NOW)
                session.commit()
                outcomes.append(decision.value)
            except ApiError as error:
                session.rollback()
                outcomes.append(str(error.details["reason"]) if error.details else "error")
            except Exception:  # noqa: BLE001 - SQLite may refuse a concurrent writer outright
                session.rollback()
                outcomes.append("refused")

    threads = [threading.Thread(target=decide, args=(ScopeChangeStatus.APPROVED, None)),
               threading.Thread(target=decide, args=(ScopeChangeStatus.REJECTED, "No."))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [o for o in outcomes if o in ("approved", "rejected")]
    assert len(winners) == 1 and len(outcomes) == 2
    with database.session_factory() as session:
        final = session.get(ScopeChange, change_id)
        decided = session.scalars(select(ScopeChangeEvent).where(ScopeChangeEvent.event_type == "decided")).all()
    assert final is not None and final.status == winners[0]
    assert [e.to_status for e in decided] == winners


def test_only_operations_decide(api: TestClient, database: Database) -> None:
    change = _create(api).json()["id"]
    both, inactive = bearer(entra_token(BOTH_OID)), bearer(entra_token(INACTIVE_OID))
    for method, path, body in (("GET", "/operations/scope-changes", None),
                               ("GET", f"/operations/scope-changes/{change}", None),
                               ("POST", f"/operations/scope-changes/{change}/decision", {"decision": "approved"})):
        def call(headers: dict[str, str]) -> int:
            return api.request(method, f"{API}{path}", headers=headers, json=body).status_code
        assert call(quality()) == 403   # a Quality Reviewer is not Operations
        assert call(inactive) == 403    # inactive staff
        for nobody in (A, B, CUSTOMER, {}):
            assert call(nobody) == 401  # workers (even the requester) and customers are not staff
    with database.session_factory() as session:
        assert session.get(ScopeChange, change).status == "pending"  # type: ignore[union-attr]
    assert api.get(f"{API}/operations/scope-changes", headers=both).status_code == 200  # holds the grant
    assert api.get(f"{API}/worker/scope-changes", headers=ops()).status_code == 401  # staff are not workers


def test_the_audit_history_is_append_only(api: TestClient, database: Database) -> None:
    change = _create(api).json()["id"]
    api.post(f"{API}/operations/scope-changes/{change}/decision", headers=ops(),
             json={"decision": "rejected", "reason": "Book separately."})
    with database.session_factory() as session:
        history = session.execute(select(ScopeChangeEvent.event_type, ScopeChangeEvent.actor_type,
                                         ScopeChangeEvent.actor_id, ScopeChangeEvent.to_status, ScopeChangeEvent.details)
                                  .where(ScopeChangeEvent.scope_change_id == change)
                                  .order_by(ScopeChangeEvent.id)).all()
    assert [tuple(h) for h in history] == [
        ("requested", "worker", WORKER_ID, None, {"job_status": "in_progress"}),
        ("decided", "operations", OPS_ID, "rejected", {"reason": "Book separately."})]
    for method in ("PUT", "PATCH", "DELETE"):
        for path in (f"/worker/scope-changes/{change}", f"/operations/scope-changes/{change}",
                     f"/operations/scope-changes/{change}/decision"):
            assert api.request(method, f"{API}{path}", headers=ops()).status_code in (404, 405)


def test_scope_change_rows_hold_no_financial_customer_or_location_data() -> None:
    columns = {c.name for c in ScopeChange.__table__.columns}
    assert not columns & {"price", "amount", "charge", "discount", "payout", "customer_id", "customer_name",
                          "address", "latitude", "longitude", "scheduled_at"}
