"""Module 44: explicit operations dispatch. The existing
`POST /dev/dispatch/jobs/{id}/offer` (Module 25; Modules 29/30/36/37) IS the
controlled READY_FOR_DISPATCH -> OFFERED action — no second endpoint or
engine. These tests pin its preconditions, its reuse of the dispatch
evaluator, one offer + one `offered` event, candidate exhaustion, the
write-time guard (Module 44: a pending offer appearing concurrently is a
409, not a failed insert), and that nothing dispatches on its own —
including after a Module 43 release.

Workers w-a, w-b, w-c: Cleaning, eligible, available, capacity 3, Monday
09:00-17:00 IST. Jobs: Cleaning, Monday 2030-01-07 10:00-12:00 IST.
Seeded workers are unscheduled, so dispatch already excludes them
(`scheduled_off`)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch.service import DispatchService
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.enums import JobStatus
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.schedule.models import WorkerScheduleEntry, WorkerScheduleException
from app.schedule.service import SCHEDULE_TIMEZONE
from app.workers.models import Worker
from tests.conftest import bearer

OPS = bearer("dev-operations:ops-1")
OPS_ROOT = "/api/v1/dev/operations"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
MON = datetime(2030, 1, 7, tzinfo=SCHEDULE_TIMEZONE)
WA, WB, WC = "w-a", "w-b", "w-c"
JOB = "job-x"
DISPATCH = f"/api/v1/dev/dispatch/jobs/{JOB}/offer"
BODY = {"valid_for_minutes": 30}


def _block(start: str, end: str) -> dict[str, Any]:
    return {"day_of_week": 0, "start_time": start, "end_time": end}


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    for worker_id in (WA, WB, WC):
        _cleaner(api, seeded_database, worker_id)
    _job(seeded_database)


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


def _weekly(api: TestClient, worker_id: str, start: str = "09:00", end: str = "17:00") -> None:
    response = api.put(f"{OPS_ROOT}/workers/{worker_id}/schedule", headers=OPS,
                       json={"entries": [_block(start, end)]})
    assert response.status_code == 200, response.text


def _cleaner(api: TestClient, db: Database, worker_id: str, workforce: str = "employee") -> None:
    _write(db, Worker(id=worker_id, workforce_type=workforce, name=worker_id, phone=f"p-{worker_id}",
                      service_category="Cleaning", active=True))
    _write(db, WorkerAvailability(worker_id=worker_id, status="available"),
           WorkerCapacity(worker_id=worker_id, max_capacity=3),
           WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning", level="basic",
                       status="active"),
           WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning", status="approved",
                               approved_at=NOW))
    _weekly(api, worker_id)


def _job_row(job_id: str = JOB, status: str = "ready_for_dispatch", assigned: str | None = None,
             hour: int = 10) -> Job:
    return Job(id=job_id, assigned_worker_id=assigned, customer_name="C", service_category="Cleaning",
               package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
               scheduled_at=MON.replace(hour=hour).astimezone(UTC), estimated_duration_minutes=120,
               priority="normal", status=status,
               # Instant Cycle 2: the terminal statuses carry their recorded facts (DB checks).
               **({"cancelled_at": NOW, "cancellation_reason": "other", "cancelled_by_type": "operations"}
                  if status == "cancelled" else {}),
               **({"no_show_at": NOW} if status == "no_show" else {}))


def _job(db: Database, job_id: str = JOB, status: str = "ready_for_dispatch", assigned: str | None = None,
         hour: int = 10) -> None:
    _write(db, _job_row(job_id, status, assigned, hour))


def _offer_row(offer_id: str, worker_id: str, status: str = "pending", job_id: str = JOB) -> JobOffer:
    return JobOffer(id=offer_id, job_id=job_id, worker_id=worker_id, offered_at=NOW - timedelta(minutes=5),
                    expires_at=NOW + timedelta(days=1), status=status, priority="normal",
                    response_at=None if status in ("pending", "cancelled") else NOW - timedelta(minutes=1),
                    rejection_reason="busy" if status == "rejected" else None)


def _dispatch(api: TestClient, body: dict[str, Any] = BODY, headers: dict[str, str] = OPS,
              job_id: str = JOB) -> Any:
    return api.post(f"/api/v1/dev/dispatch/jobs/{job_id}/offer", headers=headers, json=body)


def _refused(response: Any, status: int = 409) -> dict[str, Any]:
    assert response.status_code == status, response.text
    return response.json()["error"]  # type: ignore[no-any-return]


def _snapshot(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        def rows(model: Any, *cols: str) -> list[tuple[Any, ...]]:
            return sorted(tuple(getattr(r, c) for c in cols) for r in session.scalars(select(model)))

        return (rows(Job, "id", "status", "assigned_worker_id", "updated_at"),
                rows(JobOffer, "id", "worker_id", "status", "updated_at"),
                rows(JobEvent, "id"),
                rows(WorkerAvailability, "worker_id", "status"), rows(WorkerCapacity, "worker_id", "max_capacity"),
                rows(WorkerSkill, "id", "status"), rows(WorkerQualification, "id", "status"),
                rows(WorkerScheduleEntry, "id", "active", "updated_at"),
                rows(WorkerScheduleException, "id", "active"))


def _offers(db: Database, job_id: str = JOB) -> list[tuple[str, str]]:
    with db.session_factory() as session:
        offers = session.scalars(select(JobOffer).where(JobOffer.job_id == job_id))
        return sorted((o.worker_id, o.status) for o in offers)


def _events(db: Database, job_id: str = JOB) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        return [(e.event_type, e.from_status, e.to_status, e.actor_type, e.actor_id, e.details)
                for e in session.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]


def _state(db: Database, job_id: str = JOB) -> tuple[str, str | None]:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        return job.status, job.assigned_worker_id


def _busy(db: Database, worker_id: str, n: int = 1) -> None:
    """`n` accepted jobs assigned to the worker (workload)."""
    for i in range(n):
        _job(db, f"busy-{worker_id}-{i}", status="accepted", assigned=worker_id, hour=9)


# --- The explicit dispatch ---------------------------------------------------------------------


def test_operations_dispatch_offers_the_top_ranked_candidate(api: TestClient, seeded_database: Database) -> None:
    _busy(seeded_database, WA)                 # w-a has workload 1; w-b, w-c 0 -> w-b (id tie-break)
    response = _dispatch(api)
    assert response.status_code == 200, response.text
    body = response.json()
    offer = body["offer"]
    assert (body["job"]["id"], body["job"]["status"], body["candidate"]["worker_id"]) == (JOB, "offered", WB)
    assert (offer["job_id"], offer["status"]) == (JOB, "pending")
    assert offer["expires_at"] == (NOW + timedelta(minutes=30)).isoformat()
    assert _state(seeded_database) == ("offered", None)        # not assigned until accepted
    assert _offers(seeded_database) == [(WB, "pending")]       # exactly one offer
    assert _events(seeded_database) == [                       # exactly one existing event
        ("offered", "ready_for_dispatch", "offered", "system", None,
         {"offer_id": offer["id"], "worker_id": WB, "requested_by": "ops-1"})]


def test_dispatch_uses_the_existing_evaluator_and_ranking(api: TestClient, seeded_database: Database,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    find, rank = DispatchService.find_candidates, DispatchService.rank_candidates

    def spy_find(self: DispatchService, *args: Any, **kwargs: Any) -> Any:
        calls.append("find_candidates")
        return find(self, *args, **kwargs)

    def spy_rank(self: DispatchService, *args: Any, **kwargs: Any) -> Any:
        calls.append("rank_candidates")
        return rank(self, *args, **kwargs)

    monkeypatch.setattr(DispatchService, "find_candidates", spy_find)
    monkeypatch.setattr(DispatchService, "rank_candidates", spy_rank)
    preview = api.post(f"/api/v1/dev/dispatch/jobs/{JOB}/preview", headers=OPS).json()["candidates"]
    top = next(c["worker_id"] for c in preview if not c["exclusion_reasons"])
    calls.clear()
    assert _dispatch(api).json()["candidate"]["worker_id"] == top   # the same ranking result
    assert calls == ["find_candidates", "rank_candidates"]


def test_a_selected_worker_is_offered_only_if_dispatchable(api: TestClient, seeded_database: Database) -> None:
    response = _dispatch(api, body={**BODY, "worker_id": WC})
    assert response.status_code == 200, response.text
    assert _offers(seeded_database) == [(WC, "pending")]


@pytest.mark.parametrize("workforce, expected", [("vendor_worker", WC), ("employee", WA)])
def test_workforce_type_is_only_the_operators_filter(api: TestClient, seeded_database: Database, workforce: str,
                                                     expected: str) -> None:
    _cleaner(api, seeded_database, WC, workforce="vendor_worker")
    response = _dispatch(api, body={**BODY, "workforce_type": workforce})
    assert response.status_code == 200, response.text
    assert response.json()["candidate"]["worker_id"] == expected


def test_no_workforce_preference_without_a_filter(api: TestClient, seeded_database: Database) -> None:
    """Ranking ignores workforce type: with equal data the id tie-break wins."""
    _cleaner(api, seeded_database, WA, workforce="vendor_worker")
    assert _dispatch(api).json()["candidate"]["worker_id"] == WA


# --- Exclusions: each existing reason keeps a worker out ---------------------------------------


def _territory(api: TestClient, seeded_database: Database, worker_id: str) -> None:
    """The job gets a territory; every worker but `worker_id` covers it."""
    assert api.put(f"{OPS_ROOT}/territories/t-1", headers=OPS,
                   json={"name": "T1", "code": "T1"}).status_code == 200
    for other in (WA, WB, WC):
        if other != worker_id:
            assert api.put(f"{OPS_ROOT}/workers/{other}/territories/t-1", headers=OPS,
                           json={"active": True}).status_code == 200
    assert api.put(f"{OPS_ROOT}/jobs/{JOB}/territory", headers=OPS,
                   json={"territory_id": "t-1"}).status_code == 200


DEFECTS: dict[str, Any] = {
    "scheduled_off": lambda api, db, w: _weekly(api, w, "13:00", "17:00"),
    "schedule_insufficient": lambda api, db, w: _weekly(api, w, "09:00", "11:00"),
    "territory_not_covered": _territory,
    "training_required": lambda api, db, w: _write(db, WorkerQualification(
        id=f"q-{w}", worker_id=w, service_id="cleaning", status="in_progress", approved_at=None)),
    "unavailable": lambda api, db, w: _write(db, WorkerAvailability(worker_id=w, status="unavailable")),
    "at_capacity": lambda api, db, w: (_write(db, WorkerCapacity(worker_id=w, max_capacity=1)), _busy(db, w)),
    "previously_offered": lambda api, db, w: _write(db, _offer_row(f"old-{w}", w, status="rejected")),
}


@pytest.mark.parametrize("reason", sorted(DEFECTS))
def test_an_excluded_worker_is_never_offered(api: TestClient, seeded_database: Database, reason: str) -> None:
    """w-a would rank first; the defect excludes it with the existing
    reason, and dispatch offers the next dispatchable candidate."""
    DEFECTS[reason](api, seeded_database, WA)
    before = _snapshot(seeded_database)
    error = _refused(_dispatch(api, body={**BODY, "worker_id": WA}))
    assert reason in error["details"]["exclusion_reasons"]
    assert _snapshot(seeded_database) == before
    response = _dispatch(api)
    assert response.status_code == 200, response.text
    assert response.json()["candidate"]["worker_id"] == WB
    assert _offers(seeded_database) == sorted([(WB, "pending")] + (
        [(WA, "rejected")] if reason == "previously_offered" else []))


# --- Candidate exhaustion ------------------------------------------------------------------------


def test_no_candidate_leaves_the_job_ready_for_dispatch(api: TestClient, seeded_database: Database) -> None:
    for worker_id in (WA, WB, WC):
        _weekly(api, worker_id, "13:00", "17:00")
    before = _snapshot(seeded_database)
    error = _refused(_dispatch(api))
    assert error["details"]["reason"] == "no_candidate_available"
    assert _snapshot(seeded_database) == before            # no status change, offer, event or retry
    assert _state(seeded_database) == ("ready_for_dispatch", None)


def test_exhaustion_after_every_worker_declined(api: TestClient, seeded_database: Database) -> None:
    """Module 29: each rejection reopens the job; once everyone has
    declined, dispatch reports them and writes nothing."""
    for expected in (WA, WB, WC):
        offer = _dispatch(api).json()["offer"]
        assert offer["worker_id"] == expected
        reject = api.post(f"/api/v1/worker/offers/{offer['id']}/reject",
                          headers=bearer(f"dev:{expected}:employee"), json={"reason": "busy"})
        assert reject.status_code == 200, reject.text
    before = _snapshot(seeded_database)
    error = _refused(_dispatch(api))
    assert error["details"] == {"reason": "no_candidate_available", "previously_offered": [WA, WB, WC]}
    assert _snapshot(seeded_database) == before


# --- Preconditions ---------------------------------------------------------------------------------


@pytest.mark.parametrize("status", sorted(s.value for s in JobStatus if s != JobStatus.READY_FOR_DISPATCH))
def test_only_ready_for_dispatch_jobs_are_dispatched(api: TestClient, seeded_database: Database,
                                                     status: str) -> None:
    _job(seeded_database, status=status)
    before = _snapshot(seeded_database)
    assert _refused(_dispatch(api))["details"] == {"current_status": status}
    assert _snapshot(seeded_database) == before


def test_an_assigned_job_is_not_dispatched(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, assigned=WA)                     # inconsistent, but never overwritten
    before = _snapshot(seeded_database)
    assert _refused(_dispatch(api))["details"] == {"current_status": "ready_for_dispatch"}
    assert _snapshot(seeded_database) == before


def test_an_existing_pending_offer_blocks_dispatch(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, _offer_row("stray", WC))
    before = _snapshot(seeded_database)
    assert _refused(_dispatch(api))["details"] == {"current_status": "ready_for_dispatch"}
    assert _snapshot(seeded_database) == before
    assert _offers(seeded_database) == [(WC, "pending")]   # preserved, nothing added


def test_unknown_job(api: TestClient) -> None:
    assert _refused(_dispatch(api, job_id="job-nope"), 404)["code"] == "not_found"


@pytest.mark.parametrize("headers, status", [
    (bearer(f"dev:{WA}:employee"), 403), (bearer(f"dev-customer:{JOB}"), 403), (bearer("dev-quality:qr-1"), 403),
    ({}, 401), (bearer("not-a-token"), 401),
])
def test_only_operations_can_dispatch(api: TestClient, seeded_database: Database, headers: dict[str, str],
                                      status: int) -> None:
    before = _snapshot(seeded_database)
    _refused(_dispatch(api, headers=headers), status)
    assert _snapshot(seeded_database) == before


@pytest.mark.parametrize("body", [{}, {"valid_for_minutes": 0}, {**BODY, "status": "offered"},
                                  {**BODY, "candidates": [WA]}])
def test_client_state_is_never_accepted(api: TestClient, seeded_database: Database, body: dict[str, Any]) -> None:
    before = _snapshot(seeded_database)
    assert _refused(_dispatch(api, body=body), 422)["code"] == "validation"
    assert _snapshot(seeded_database) == before


# --- Concurrency -------------------------------------------------------------------------------------


def test_a_second_dispatch_is_refused(api: TestClient, seeded_database: Database) -> None:
    assert _dispatch(api).status_code == 200
    before = _snapshot(seeded_database)
    assert _refused(_dispatch(api))["details"] == {"current_status": "offered"}
    assert _snapshot(seeded_database) == before
    assert len(_offers(seeded_database)) == 1 and len(_events(seeded_database)) == 1


def _race(monkeypatch: pytest.MonkeyPatch, seeded_database: Database, *rows: Any) -> None:
    """Commits `rows` from another session after candidates were evaluated
    and ranked, before dispatch writes."""
    rank = DispatchService.rank_candidates

    def concurrent(self: DispatchService, candidates: Any) -> Any:
        ranked = rank(self, candidates)
        _write(seeded_database, *rows)
        return ranked

    monkeypatch.setattr(DispatchService, "rank_candidates", concurrent)


@pytest.mark.parametrize("label, rows", [
    ("another dispatch won", (_job_row(status="offered"), _offer_row("winner", WC))),
    ("a pending offer appeared (Module 44 guard)", (_offer_row("stray", WC),)),
    ("job moved away", (_job_row(status="validated"),)),
    ("job assigned", (_job_row(assigned=WC),)),
])
def test_a_concurrent_change_loses_cleanly(api: TestClient, seeded_database: Database,
                                           monkeypatch: pytest.MonkeyPatch, label: str, rows: tuple[Any, ...]) -> None:
    _race(monkeypatch, seeded_database, *rows)
    error = _refused(_dispatch(api))                       # a 409, never a failed insert
    assert error["message"] == "This job is not available for dispatch."
    assert _events(seeded_database) == []                  # no event from the loser
    assert _offers(seeded_database) == sorted((r.worker_id, r.status) for r in rows if isinstance(r, JobOffer))
    job = next((r for r in rows if isinstance(r, Job)), _job_row())
    assert _state(seeded_database) == (job.status, job.assigned_worker_id)


# --- Nothing is automatic; Module 43 integration -------------------------------------------------------


def test_ready_for_dispatch_is_not_an_instruction(api: TestClient, seeded_database: Database) -> None:
    """Reads, schedule changes and other workers' activity never dispatch."""
    api.get(f"{OPS_ROOT}/workers/{WA}/schedule-impact", headers=OPS)
    api.post(f"/api/v1/dev/dispatch/jobs/{JOB}/preview", headers=OPS)
    _weekly(api, WA, "08:00", "18:00")
    api.get("/api/v1/worker/offers", headers=bearer(f"dev:{WA}:employee"))
    assert _offers(seeded_database) == [] and _events(seeded_database) == []
    assert _state(seeded_database) == ("ready_for_dispatch", None)


def test_release_then_explicit_dispatch(api: TestClient, seeded_database: Database) -> None:
    """Module 43 release -> READY_FOR_DISPATCH with no offer -> nothing
    happens -> explicit Module 44 dispatch -> OFFERED + one pending offer."""
    _job(seeded_database, status="assigned", assigned=WA)
    _weekly(api, WA, "13:00", "17:00")                     # WA can no longer do it
    released = api.post(f"{OPS_ROOT}/workers/{WA}/schedule-impact/actions", headers=OPS,
                        json={"job_id": JOB, "action": "unassign_worker"})
    assert released.status_code == 200, released.text
    assert _state(seeded_database) == ("ready_for_dispatch", None)
    assert _offers(seeded_database) == []                  # no automatic dispatch
    assert [e[0] for e in _events(seeded_database)] == ["dispatch_reopened"]

    response = _dispatch(api)
    assert response.status_code == 200, response.text
    assert response.json()["candidate"]["worker_id"] == WB   # WA excluded: scheduled_off
    assert _state(seeded_database) == ("offered", None)
    assert _offers(seeded_database) == [(WB, "pending")]
    assert [e[:3] for e in _events(seeded_database)] == [
        ("dispatch_reopened", "assigned", "ready_for_dispatch"), ("offered", "ready_for_dispatch", "offered")]


def test_module_41_rejection_then_explicit_redispatch(api: TestClient, seeded_database: Database) -> None:
    offer = _dispatch(api).json()["offer"]
    assert offer["worker_id"] == WA
    _weekly(api, WA, "13:00", "17:00")
    rejected = api.post(f"{OPS_ROOT}/workers/{WA}/schedule-impact/actions", headers=OPS,
                        json={"job_id": JOB, "action": "reject_offer"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["result"] == "offer_rejected"
    assert _offers(seeded_database) == [(WA, "rejected")]  # nothing re-offered automatically
    again = _dispatch(api)
    assert again.json()["candidate"]["worker_id"] == WB
    assert _refused(_dispatch(api, body={**BODY, "worker_id": WA}))  # job is offered now


def test_schedule_impact_report_stays_read_only(api: TestClient, seeded_database: Database) -> None:
    assert _dispatch(api).status_code == 200
    _weekly(api, WA, "13:00", "17:00")
    before = _snapshot(seeded_database)
    [item] = api.get(f"{OPS_ROOT}/workers/{WA}/schedule-impact", headers=OPS).json()["items"]
    assert (item["work_type"], item["schedule_coverage"]) == ("dispatched", "scheduled_off")
    assert _snapshot(seeded_database) == before
