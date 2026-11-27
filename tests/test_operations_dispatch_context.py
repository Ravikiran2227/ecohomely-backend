"""Module 48: Operations dispatch decision context —
GET /dev/operations/jobs/{id}/dispatch-context.

Operations-only and strictly read-only: the existing job guard and the
existing candidate evaluation / ranking (the same results as the dispatch
preview), with no reconcile, no lazy expiry, no lock, no event, no offer."""

from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch import service as dispatch_service
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.schedule.models import WorkerScheduleEntry
from app.schedule.service import SCHEDULE_TIMEZONE
from app.territories.models import ServiceTerritory, WorkerServiceTerritory
from app.workers.models import Worker
from tests.conftest import EMPLOYEE, VENDOR, bearer, schedule_every_day

OPS = bearer("dev-operations:ops-1")
JOB = "job-1005"  # seeded: Cleaning, READY_FOR_DISPATCH, unassigned, no offer
CONTEXT = f"/api/v1/dev/operations/jobs/{JOB}/dispatch-context"
PREVIEW = f"/api/v1/dev/dispatch/jobs/{JOB}/preview"
OFFER = f"/api/v1/dev/dispatch/jobs/{JOB}/offer"
NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _clock(api: TestClient, seeded_database: Database) -> None:
    _at(api, NOW)
    schedule_every_day(seeded_database, "w-1001", "w-2002")


def _at(api: TestClient, when: datetime) -> None:
    api.app.dependency_overrides[get_now] = lambda: when  # type: ignore[attr-defined]


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)
            session.flush()


def _cleaner(db: Database, worker_id: str, *, workforce: str = "employee", active: bool = True,
             max_capacity: int = 3, scheduled: bool = True) -> None:
    """An active Cleaning skill, an approved qualification, available,
    capacity `max_capacity` and (by default) scheduled every day."""
    _write(db, Worker(id=worker_id, workforce_type=workforce, name=worker_id, phone=f"p-{worker_id}",
                      service_category="Cleaning", active=active))
    _write(db, WorkerAvailability(worker_id=worker_id, status="available"),
           WorkerCapacity(worker_id=worker_id, max_capacity=max_capacity),
           WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning", level="basic",
                       status="active"),
           WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning", status="approved",
                               approved_at=NOW))
    if scheduled:
        schedule_every_day(db, worker_id)


def _context(api: TestClient, path: str = CONTEXT) -> dict[str, Any]:
    response = api.get(path, headers=OPS)
    assert response.status_code == 200, response.text
    return response.json()


def _candidates(api: TestClient, path: str = CONTEXT) -> dict[str, dict[str, Any]]:
    candidates = _context(api, path)["candidates"]
    assert candidates is not None
    return {c["worker_id"]: c for c in candidates}


def _reasons(api: TestClient, worker_id: str, path: str = CONTEXT) -> list[str]:
    return _candidates(api, path)[worker_id]["exclusion_reasons"]


def _count(db: Database, model: Any, *where: Any) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


def _snapshot(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        return (
            sorted((j.id, j.status, j.assigned_worker_id, str(j.updated_at)) for j in session.scalars(select(Job))),
            sorted((o.id, o.status, str(o.response_at), str(o.updated_at)) for o in session.scalars(select(JobOffer))),
            session.scalar(select(func.count()).select_from(JobEvent)),
            sorted((a.worker_id, a.status) for a in session.scalars(select(WorkerAvailability))),
            sorted((c.worker_id, c.max_capacity) for c in session.scalars(select(WorkerCapacity))),
            sorted((s.id, s.active) for s in session.scalars(select(WorkerScheduleEntry))),
        )


def _record(db: Database) -> tuple[list[str], Any]:
    statements: list[str] = []

    def capture(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(db.engine, "before_cursor_execute", capture)
    return statements, lambda: event.remove(db.engine, "before_cursor_execute", capture)


# --- Authorization -----------------------------------------------------------------------------


@pytest.mark.parametrize("headers, status", [
    (VENDOR, 403),                                  # a worker
    (EMPLOYEE, 403),
    (bearer("dev-customer:job-1005"), 403),         # the job's customer
    (bearer("dev-quality:qa-1"), 403),
    ({}, 401),
    (bearer("not-a-token"), 401),
    (bearer("dev-operations:"), 401),
])
def test_only_operations_may_read_the_context(api: TestClient, headers: dict[str, str], status: int) -> None:
    response = api.get(CONTEXT, headers=headers)
    assert response.status_code == status
    assert response.json()["error"]["code"] == ("forbidden" if status == 403 else "unauthorized")
    assert "candidates" not in response.text


def test_operations_is_allowed(api: TestClient) -> None:
    assert api.get(CONTEXT, headers=OPS).status_code == 200


def test_unknown_job_is_404(api: TestClient) -> None:
    response = api.get("/api/v1/dev/operations/jobs/job-nope/dispatch-context", headers=OPS)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_only_get_is_routed(api: TestClient) -> None:
    for method in ("post", "put", "patch", "delete"):
        assert getattr(api, method)(CONTEXT, headers=OPS).status_code == 405


# --- Job decision ------------------------------------------------------------------------------


def test_dispatchable_job(api: TestClient) -> None:
    body = _context(api)
    assert body["job_id"] == JOB
    assert (body["job_status"], body["assigned_worker_id"]) == ("ready_for_dispatch", None)
    assert (body["dispatchable"], body["reason"]) == (True, None)
    assert body["pending_offers"] == [] and body["reconciliation_pending"] is False
    assert (body["service_category"], body["territory_id"], body["workforce_type"]) == ("Cleaning", None, None)
    assert body["estimated_duration_minutes"] == 120
    assert body["scheduled_at"].endswith("+00:00") and body["evaluated_at"].endswith("+00:00")
    assert [c["worker_id"] for c in body["candidates"]] == ["w-1001", "w-2002"]


def test_known_job_that_is_not_dispatchable(api: TestClient) -> None:
    body = _context(api, "/api/v1/dev/operations/jobs/job-1001/dispatch-context")  # offered + assigned
    assert (body["job_status"], body["assigned_worker_id"]) == ("offered", "w-1001")
    assert body["dispatchable"] is False
    assert body["reason"] == "This job is not available for dispatch."  # the existing dispatch 409 message
    assert body["candidates"] is None  # like the preview: no candidate evaluation for this job
    assert [(o["id"], o["worker_id"], o["status"], o["due"]) for o in body["pending_offers"]] == [
        ("offer-1001", "w-1001", "pending", False)]
    assert body["reconciliation_pending"] is False


@pytest.mark.parametrize("job_id, status", [("job-1002", "assigned"), ("job-1004", "assigned")])
def test_assigned_jobs_are_not_dispatchable(api: TestClient, job_id: str, status: str) -> None:
    body = _context(api, f"/api/v1/dev/operations/jobs/{job_id}/dispatch-context")
    assert (body["job_status"], body["dispatchable"], body["candidates"]) == (status, False, None)


def test_the_decision_agrees_with_the_dispatch_write_path(api: TestClient, seeded_database: Database) -> None:
    """Same guard: a dispatchable context means the preview succeeds; a
    non-dispatchable one means the preview's 409."""
    for job_id in ("job-1001", "job-1002", "job-1003", "job-1004", "job-1005"):
        dispatchable = _context(api, f"/api/v1/dev/operations/jobs/{job_id}/dispatch-context")["dispatchable"]
        preview = api.post(f"/api/v1/dev/dispatch/jobs/{job_id}/preview", headers=OPS)
        assert preview.status_code == (200 if dispatchable else 409), job_id


def test_job_with_a_live_dispatched_offer_is_not_dispatchable(api: TestClient) -> None:
    offered = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30})
    assert offered.status_code == 200, offered.text
    body = _context(api)
    assert (body["job_status"], body["assigned_worker_id"], body["dispatchable"]) == ("offered", None, False)
    assert [o["worker_id"] for o in body["pending_offers"]] == ["w-1001"]
    assert body["candidates"] is None


# --- Candidates: the preview's evaluation and ranking, unchanged --------------------------------


def _strip(candidate: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in candidate.items() if k not in ("scheduled_at_start", "schedule_covers_window")}


def test_candidates_match_the_existing_preview_exactly(api: TestClient, seeded_database: Database) -> None:
    _cleaner(seeded_database, "w-3003")
    _cleaner(seeded_database, "w-4004", active=False)
    _cleaner(seeded_database, "w-5005", max_capacity=1)
    _write(seeded_database, WorkerAvailability(worker_id="w-5005", status="on_break"))
    context = _context(api)["candidates"]
    preview = api.post(PREVIEW, headers=OPS).json()["candidates"]
    assert [_strip(c) for c in context] == preview


def test_ranking_order_is_preserved(api: TestClient, seeded_database: Database) -> None:
    """active -> eligible -> available -> capacity -> lower workload -> worker_id."""
    _cleaner(seeded_database, "w-0009")                     # eligible, available, workload 0
    _cleaner(seeded_database, "w-0008")                     # same keys: worker_id breaks the tie
    _cleaner(seeded_database, "w-0007", active=False)       # inactive: last
    _cleaner(seeded_database, "w-0006")
    _write(seeded_database, WorkerAvailability(worker_id="w-0006", status="unavailable"))
    _cleaner(seeded_database, "w-0005", max_capacity=1)     # at capacity: one live pending offer
    _write(seeded_database, JobOffer(id="offer-ctx-5", job_id="job-1004", worker_id="w-0005", offered_at=NOW,
                                     expires_at=NOW + timedelta(hours=1), status="pending", priority="low"))
    candidates = _context(api)["candidates"]
    order = [c["worker_id"] for c in candidates]
    # w-1001 has workload 2 (job-1001 + job-1003), so it ranks after the idle eligible workers.
    assert order == ["w-0008", "w-0009", "w-1001", "w-0005", "w-0006", "w-2002", "w-0007"]
    assert [c["rank"] for c in candidates] == list(range(1, 8))
    assert candidates[0]["exclusion_reasons"] == []
    by_id = {c["worker_id"]: c for c in candidates}
    assert by_id["w-0005"]["exclusion_reasons"] == ["at_capacity"]
    assert (by_id["w-0005"]["current_workload"], by_id["w-0005"]["max_capacity"]) == (1, 1)
    assert by_id["w-0006"]["exclusion_reasons"] == ["unavailable"]
    assert by_id["w-2002"]["exclusion_reasons"] == ["not_eligible"]
    assert by_id["w-0007"]["exclusion_reasons"] == ["worker_inactive"]


def test_candidate_fields_carry_each_concept_separately(api: TestClient) -> None:
    vendor = _candidates(api)["w-1001"]
    assert vendor == {
        "rank": 1, "worker_id": "w-1001", "workforce_type": "vendor_worker", "worker_active": True,
        "eligibility_status": "eligible", "eligibility_reason": vendor["eligibility_reason"],
        "training_status": "approved", "availability_status": "available", "is_available": True,
        "max_capacity": 3, "current_workload": 2, "has_capacity": True, "territory_covered": None,
        "scheduled_at_start": True, "schedule_covers_window": True, "exclusion_reasons": [],
    }


# --- Exclusion reasons (existing values, existing semantics) ----------------------------------------


@pytest.mark.parametrize("status", ["unavailable", "on_break"])
def test_unavailable(api: TestClient, seeded_database: Database, status: str) -> None:
    _write(seeded_database, WorkerAvailability(worker_id="w-1001", status=status))
    assert _reasons(api, "w-1001") == ["unavailable"]


def test_availability_not_set(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.execute(delete(WorkerAvailability).where(WorkerAvailability.worker_id == "w-1001"))
    assert _reasons(api, "w-1001") == ["availability_not_set"]


def test_at_capacity(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerCapacity(worker_id="w-1001", max_capacity=2))
    vendor = _candidates(api)["w-1001"]
    assert (vendor["current_workload"], vendor["has_capacity"], vendor["exclusion_reasons"]) == (
        2, False, ["at_capacity"])


def test_training_required(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerQualification(id="qual-w-1001-cleaning", worker_id="w-1001",
                                                service_id="cleaning", status="in_progress", approved_at=None))
    vendor = _candidates(api)["w-1001"]
    assert (vendor["eligibility_status"], vendor["training_status"]) == ("training_required", "in_progress")
    assert vendor["exclusion_reasons"] == ["training_required"]


def test_skill_inactive(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerSkill(id="skill-w-1001-cleaning", worker_id="w-1001", service_id="cleaning",
                                        level="intermediate", status="inactive"))
    assert _reasons(api, "w-1001") == ["skill_inactive"]


def test_territory_not_covered(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, ServiceTerritory(id="t-north", name="North", code="N", active=True))
    _cleaner(seeded_database, "w-3003")
    _write(seeded_database, WorkerServiceTerritory(id="wst-3003", worker_id="w-3003", territory_id="t-north",
                                                   active=True))
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.territory_id = "t-north"
    body = _context(api)
    assert body["territory_id"] == "t-north"
    by_id = {c["worker_id"]: c for c in body["candidates"]}
    assert (by_id["w-3003"]["territory_covered"], by_id["w-3003"]["exclusion_reasons"]) == (True, [])
    assert (by_id["w-1001"]["territory_covered"], by_id["w-1001"]["exclusion_reasons"]) == (
        False, ["territory_not_covered"])


# Schedule: a job at 14:00-16:00 IST on a known date.
SCHEDULE_JOB = "job-ctx-schedule"
SCHEDULE_CONTEXT = f"/api/v1/dev/operations/jobs/{SCHEDULE_JOB}/dispatch-context"
JOB_START = datetime(2035, 1, 2, 14, 0, tzinfo=SCHEDULE_TIMEZONE)


def _schedule_job(db: Database) -> None:
    _write(db, Job(id=SCHEDULE_JOB, assigned_worker_id=None, customer_name="C", service_category="Cleaning",
                   package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
                   scheduled_at=JOB_START.astimezone(UTC), estimated_duration_minutes=120, priority="normal",
                   status="ready_for_dispatch"))


def _only_block(db: Database, worker_id: str, start: time, end: time) -> None:
    with db.session_factory() as session, session.begin():
        session.execute(delete(WorkerScheduleEntry).where(WorkerScheduleEntry.worker_id == worker_id))
        session.add(WorkerScheduleEntry(id=f"sched-{worker_id}-only", worker_id=worker_id,
                                        day_of_week=JOB_START.weekday(), start_time=start, end_time=end, active=True))


def test_scheduled_off(api: TestClient, seeded_database: Database) -> None:
    _schedule_job(seeded_database)
    _only_block(seeded_database, "w-1001", time(9, 0), time(12, 0))
    vendor = _candidates(api, SCHEDULE_CONTEXT)["w-1001"]
    assert (vendor["scheduled_at_start"], vendor["schedule_covers_window"]) == (False, False)
    assert vendor["exclusion_reasons"] == ["scheduled_off"]


def test_schedule_insufficient(api: TestClient, seeded_database: Database) -> None:
    _schedule_job(seeded_database)
    _only_block(seeded_database, "w-1001", time(13, 0), time(15, 0))  # covers the start, not the 2h window
    vendor = _candidates(api, SCHEDULE_CONTEXT)["w-1001"]
    assert (vendor["scheduled_at_start"], vendor["schedule_covers_window"]) == (True, False)
    assert vendor["exclusion_reasons"] == ["schedule_insufficient"]


def test_schedule_covering_the_window(api: TestClient, seeded_database: Database) -> None:
    _schedule_job(seeded_database)
    _only_block(seeded_database, "w-1001", time(13, 0), time(16, 0))
    vendor = _candidates(api, SCHEDULE_CONTEXT)["w-1001"]
    assert (vendor["scheduled_at_start"], vendor["schedule_covers_window"], vendor["exclusion_reasons"]) == (
        True, True, [])


def test_previously_offered_after_a_real_rejection(api: TestClient, seeded_database: Database) -> None:
    """Module 29 through the real flows: dispatch to w-1001, w-1001 rejects,
    the job reopens; the context then excludes w-1001 as previously offered."""
    offered = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30, "worker_id": "w-1001"})
    assert offered.status_code == 200, offered.text
    offer_id = offered.json()["offer"]["id"]
    rejected = api.post(f"/api/v1/worker/offers/{offer_id}/reject", headers=VENDOR, json={"reason": "Too far"})
    assert rejected.status_code == 200, rejected.text

    before = _snapshot(seeded_database)
    body = _context(api)
    assert (body["job_status"], body["dispatchable"], body["pending_offers"]) == ("ready_for_dispatch", True, [])
    vendor = {c["worker_id"]: c for c in body["candidates"]}["w-1001"]
    assert vendor["exclusion_reasons"] == ["previously_offered"]
    assert _snapshot(seeded_database) == before  # the rejected offer is untouched
    with seeded_database.session_factory() as session:
        offer = session.get(JobOffer, offer_id)
        assert offer is not None and offer.status == "rejected"


def test_workforce_type_filter(api: TestClient, seeded_database: Database) -> None:
    _cleaner(seeded_database, "w-3003", workforce="employee")
    body = _context(api, f"{CONTEXT}?workforce_type=employee")
    assert body["workforce_type"] == "employee"
    by_id = {c["worker_id"]: c for c in body["candidates"]}
    assert by_id["w-1001"]["exclusion_reasons"] == ["workforce_type_not_requested"]
    assert by_id["w-3003"]["exclusion_reasons"] == []
    preview = api.post(PREVIEW, headers=OPS, json={"workforce_type": "employee"}).json()["candidates"]
    assert [_strip(c) for c in body["candidates"]] == preview


@pytest.mark.parametrize("value", ["EMPLOYEE", "contractor", ""])
def test_invalid_workforce_type_is_422(api: TestClient, value: str) -> None:
    assert api.get(f"{CONTEXT}?workforce_type={value}", headers=OPS).status_code == 422


def test_no_receivable_candidate_is_reported_not_fabricated(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerAvailability(worker_id="w-1001", status="unavailable"))
    body = _context(api)
    assert body["dispatchable"] is True
    assert all(c["exclusion_reasons"] for c in body["candidates"])
    # The write path agrees: nothing to offer.
    response = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30})
    assert response.status_code == 409
    assert response.json()["error"]["details"]["reason"] == "no_candidate_available"


# --- Read-only guarantee ----------------------------------------------------------------------------


def _assert_select_only(api: TestClient, db: Database, path: str, times: int = 1) -> None:
    before = _snapshot(db)
    statements, stop = _record(db)
    try:
        for _ in range(times):
            assert api.get(path, headers=OPS).status_code == 200
    finally:
        stop()
    assert statements, "the request ran no SQL at all"
    assert [s for s in statements if not s.upper().startswith("SELECT")] == []
    assert _snapshot(db) == before


@pytest.mark.parametrize("path", [CONTEXT, f"{CONTEXT}?workforce_type=employee",
                                  "/api/v1/dev/operations/jobs/job-1001/dispatch-context",
                                  "/api/v1/dev/operations/jobs/job-1003/dispatch-context"])
def test_get_executes_only_selects(api: TestClient, seeded_database: Database, path: str) -> None:
    _at(api, NOW + timedelta(days=30))  # every seeded PENDING offer is now due
    _assert_select_only(api, seeded_database, path)


def test_repeated_gets_produce_no_writes(api: TestClient, seeded_database: Database) -> None:
    _cleaner(seeded_database, "w-3003")
    _assert_select_only(api, seeded_database, CONTEXT, times=5)


def test_due_offers_are_reported_never_expired(api: TestClient, seeded_database: Database) -> None:
    """The dispatched offer is past its expiry: the context reports it (and
    that the dispatch write would reconcile first) but expires nothing,
    reopens nothing and records nothing. The existing preview then does."""
    offered = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 1, "worker_id": "w-1001"})
    assert offered.status_code == 200, offered.text
    offer_id = offered.json()["offer"]["id"]
    _at(api, NOW + timedelta(minutes=5))
    events_before = _count(seeded_database, JobEvent)

    for _ in range(3):
        body = _context(api)
        assert (body["job_status"], body["dispatchable"], body["candidates"]) == ("offered", False, None)
        assert [(o["id"], o["status"], o["due"]) for o in body["pending_offers"]] == [(offer_id, "pending", True)]
        assert body["reconciliation_pending"] is True
    with seeded_database.session_factory() as session:
        offer = session.get(JobOffer, offer_id)
        job = session.get(Job, JOB)
        assert offer is not None and job is not None
        assert (offer.status, offer.response_at, job.status) == ("pending", None, "offered")
    assert _count(seeded_database, JobEvent) == events_before

    # Control: the existing (write) preview reconciles — expiry, reopening, an event.
    assert api.post(PREVIEW, headers=OPS).status_code == 200
    assert _count(seeded_database, JobOffer, JobOffer.id == offer_id, JobOffer.status == "expired") == 1
    assert _count(seeded_database, JobEvent) > events_before
    body = _context(api)
    assert (body["dispatchable"], body["reconciliation_pending"]) == (True, False)
    assert {c["worker_id"]: c for c in body["candidates"]}["w-1001"]["exclusion_reasons"] == ["previously_offered"]


def test_stale_offered_job_is_reported_not_reopened(api: TestClient, seeded_database: Database) -> None:
    """Legacy data `reconcile` repairs (an unassigned OFFERED job whose only
    offer was rejected before Module 29). Constructed directly: no current
    flow produces it."""
    _write(seeded_database, JobOffer(id="offer-legacy", job_id=JOB, worker_id="w-1001", offered_at=NOW,
                                     expires_at=NOW + timedelta(hours=1), status="rejected", priority="normal",
                                     response_at=NOW, rejection_reason="legacy"))
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.status = "offered"
    body = _context(api)
    assert (body["job_status"], body["dispatchable"], body["reconciliation_pending"]) == ("offered", False, True)
    _assert_select_only(api, seeded_database, CONTEXT)


def test_no_worker_lock_is_taken(api: TestClient, seeded_database: Database,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_: Any) -> None:
        raise AssertionError("the read path must not lock workers")

    monkeypatch.setattr(dispatch_service, "lock_worker", forbidden)
    assert _context(api)["candidates"]


def test_preview_and_offer_are_unchanged(api: TestClient) -> None:
    """The write path still works exactly as before: preview 200, offer to
    the top candidate, then the job is no longer dispatchable."""
    assert api.post(PREVIEW, headers=OPS).json()["candidates"][0]["worker_id"] == "w-1001"
    offered = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30})
    assert offered.status_code == 200 and offered.json()["offer"]["worker_id"] == "w-1001"
    assert api.post(PREVIEW, headers=OPS).status_code == 409
