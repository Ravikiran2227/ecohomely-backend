"""Module 36: schedule-aware dispatch eligibility. A worker not scheduled to
work at the job's `scheduled_at` (Module 34/35 `is_scheduled_for`) is
excluded as `scheduled_off`. A filter only: availability, capacity,
eligibility, territory, ranking, the offer lifecycle and the event audit
are unchanged.

Weekly schedule used here (w-3003, w-4004): Monday 09:00-18:00 IST.
2030-01-07 is a Monday, 2030-01-08 a Tuesday."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch.service import DispatchService, ExclusionReason
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.schedule.service import SCHEDULE_TIMEZONE
from app.territories.coverage import TerritoryCoverageService
from app.territories.intelligence import CoverageIntelligenceService
from app.workers.models import Worker
from tests.conftest import bearer

OPS = bearer("dev-operations:ops-1")
JOB = "job-1005"  # seeded: Cleaning, READY_FOR_DISPATCH, unassigned
PREVIEW = f"/api/v1/dev/dispatch/jobs/{JOB}/preview"
OFFER = f"/api/v1/dev/dispatch/jobs/{JOB}/offer"
OPS_ROOT = "/api/v1/dev/operations"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
IST = SCHEDULE_TIMEZONE
MON, TUE = datetime(2030, 1, 7, tzinfo=IST), datetime(2030, 1, 8, tzinfo=IST)
W3, W4, W5 = "w-3003", "w-4004", "w-5005"
MONDAY_9_TO_6 = [{"day_of_week": 0, "start_time": "09:00", "end_time": "18:00"}]


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    for worker_id in (W3, W4, W5):
        _cleaner(seeded_database, worker_id)
    for worker_id in (W3, W4):
        _weekly(api, worker_id, MONDAY_9_TO_6)
    _service_time(seeded_database, MON.replace(hour=10))


def _cleaner(db: Database, worker_id: str) -> None:
    with db.session_factory() as session, session.begin():
        session.merge(Worker(id=worker_id, workforce_type="employee", name=worker_id, phone=f"p-{worker_id}",
                             service_category="Cleaning", active=True))
    with db.session_factory() as session, session.begin():
        session.merge(WorkerAvailability(worker_id=worker_id, status="available"))
        session.merge(WorkerCapacity(worker_id=worker_id, max_capacity=3))
        session.merge(WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning", level="basic",
                                  status="active"))
        session.merge(WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning",
                                          status="approved", approved_at=NOW))


def _weekly(api: TestClient, worker_id: str, entries: list[dict[str, Any]]) -> None:
    response = api.put(f"{OPS_ROOT}/workers/{worker_id}/schedule", headers=OPS, json={"entries": entries})
    assert response.status_code == 200, response.text


def _exception(api: TestClient, worker_id: str, on: datetime, body: dict[str, Any]) -> Any:
    return api.put(f"{OPS_ROOT}/workers/{worker_id}/schedule/exceptions/{on.date()}", headers=OPS, json=body)


def _override(*blocks: tuple[str, str]) -> dict[str, Any]:
    return {"exception_type": "working_override", "reason": None,
            "blocks": [{"start_time": s, "end_time": e} for s, e in blocks]}


def _service_time(db: Database, at: datetime) -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.scheduled_at = at.astimezone(UTC)


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


def _candidates(api: TestClient) -> dict[str, dict[str, Any]]:
    response = api.post(PREVIEW, headers=OPS)
    assert response.status_code == 200, response.text
    return {c["worker_id"]: c for c in response.json()["candidates"]}


def _reasons(api: TestClient, worker_id: str) -> list[str]:
    return _candidates(api)[worker_id]["exclusion_reasons"]  # type: ignore[no-any-return]


def _dispatch(api: TestClient, **extra: Any) -> Any:
    return api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30, **extra})


def _count(db: Database, model: Any, *where: Any) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


def _job(db: Database) -> Job:
    with db.session_factory() as session:
        job = session.get(Job, JOB)
        assert job is not None
        return job


# --- The schedule filter ---------------------------------------------------------------


def test_scheduled_worker_remains_dispatchable(api: TestClient) -> None:
    candidate = _candidates(api)[W3]
    assert candidate["exclusion_reasons"] == []
    assert (candidate["is_available"], candidate["has_capacity"], candidate["eligibility_status"]) == (
        True, True, "eligible")


@pytest.mark.parametrize("hour, minute", [(8, 59), (18, 0), (20, 0)])
def test_worker_outside_scheduled_hours_is_scheduled_off(api: TestClient, seeded_database: Database,
                                                         hour: int, minute: int) -> None:
    _service_time(seeded_database, MON.replace(hour=hour, minute=minute))
    assert _reasons(api, W3) == ["scheduled_off"]


def test_window_includes_its_start(api: TestClient, seeded_database: Database) -> None:
    _service_time(seeded_database, MON.replace(hour=9))
    assert _reasons(api, W3) == []


def test_day_off_exception_is_scheduled_off(api: TestClient) -> None:
    assert _exception(api, W3, MON, {"exception_type": "day_off", "reason": "leave"}).status_code == 200
    candidates = _candidates(api)
    assert candidates[W3]["exclusion_reasons"] == ["scheduled_off"]
    assert candidates[W4]["exclusion_reasons"] == []  # per worker


def test_working_override_allows_dispatch_inside_its_blocks(api: TestClient, seeded_database: Database) -> None:
    _service_time(seeded_database, TUE.replace(hour=15))  # no weekly block on Tuesday
    assert _reasons(api, W3) == ["scheduled_off"]
    # job-1005 lasts 120 minutes: 15:00-17:00 (Module 37 checks the whole window).
    assert _exception(api, W3, TUE, _override(("14:00", "17:00"))).status_code == 200
    assert _reasons(api, W3) == []


def test_working_override_does_not_allow_dispatch_outside_its_blocks(api: TestClient) -> None:
    # 10:00 Monday is inside the weekly block, but the override replaces it.
    assert _exception(api, W3, MON, _override(("14:00", "16:00"))).status_code == 200
    assert _reasons(api, W3) == ["scheduled_off"]


def test_missing_or_inactive_schedule_follows_schedule_semantics(api: TestClient) -> None:
    assert _reasons(api, W5) == ["scheduled_off"]  # never scheduled
    _weekly(api, W3, [{**MONDAY_9_TO_6[0], "active": False}])
    assert _reasons(api, W3) == ["scheduled_off"]  # only an inactive block
    _weekly(api, W3, [])
    assert _reasons(api, W3) == ["scheduled_off"]  # schedule cleared


def test_removing_an_exception_restores_the_weekly_schedule(api: TestClient) -> None:
    assert _exception(api, W3, MON, {"exception_type": "day_off", "reason": None}).status_code == 200
    assert api.delete(f"{OPS_ROOT}/workers/{W3}/schedule/exceptions/{MON.date()}", headers=OPS).status_code == 200
    assert _reasons(api, W3) == []


# --- Independent of every other layer ---------------------------------------------------


@pytest.mark.parametrize("status", ["unavailable", "on_break"])
def test_schedule_does_not_override_availability(api: TestClient, seeded_database: Database, status: str) -> None:
    _write(seeded_database, WorkerAvailability(worker_id=W3, status=status),
           WorkerAvailability(worker_id=W5, status=status))
    candidates = _candidates(api)
    assert candidates[W3]["exclusion_reasons"] == ["unavailable"]  # scheduled, still unavailable
    assert candidates[W5]["exclusion_reasons"] == ["unavailable", "scheduled_off"]  # each reported


def test_schedule_does_not_override_capacity(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerCapacity(worker_id=W3, max_capacity=1),
           Job(id="job-busy", assigned_worker_id=W3, customer_name="C", service_category="Cleaning",
               package_name="P", address="A", area="B", latitude=0.0, longitude=0.0, scheduled_at=NOW,
               estimated_duration_minutes=60, priority="normal", status="in_progress"))
    candidate = _candidates(api)[W3]
    assert (candidate["has_capacity"], candidate["exclusion_reasons"]) == (False, ["at_capacity"])


def test_schedule_does_not_override_eligibility(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerQualification(id=f"q-{W3}", worker_id=W3, service_id="cleaning",
                                                status="in_progress", approved_at=None))
    assert _reasons(api, W3) == ["training_required"]


def test_schedule_does_not_override_territory(api: TestClient) -> None:
    for territory_id, code in (("t-north", "N"), ("t-south", "S")):
        assert api.put(f"{OPS_ROOT}/territories/{territory_id}", headers=OPS,
                       json={"name": territory_id, "code": code}).status_code == 200
    assert api.put(f"{OPS_ROOT}/workers/{W3}/territories/t-north", headers=OPS, json={"active": True}).status_code == 200
    assert api.put(f"{OPS_ROOT}/workers/{W4}/territories/t-south", headers=OPS, json={"active": True}).status_code == 200
    assert api.put(f"{OPS_ROOT}/jobs/{JOB}/territory", headers=OPS, json={"territory_id": "t-north"}).status_code == 200
    candidates = _candidates(api)
    assert candidates[W3]["exclusion_reasons"] == []
    assert candidates[W4]["exclusion_reasons"] == ["territory_not_covered"]  # scheduled, not covering
    assert candidates[W5]["exclusion_reasons"] == ["territory_not_covered", "scheduled_off"]


# --- Ranking ---------------------------------------------------------------------------


def test_ranking_is_unchanged_among_dispatchable_workers(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, Job(id="job-busy", assigned_worker_id=W3, customer_name="C", service_category="Cleaning",
                                package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
                                scheduled_at=NOW, estimated_duration_minutes=60, priority="normal",
                                status="in_progress"))
    with seeded_database.session_factory() as session:
        service = DispatchService(session, NOW)
        job = session.get(Job, JOB)
        assert job is not None
        # The same evaluation with no service time: no schedule filter.
        unfiltered = service.rank_candidates(service.evaluate_candidates(job.service_category, None))
    ranked = sorted(_candidates(api).values(), key=lambda c: c["rank"])
    # Every position is the same with or without the schedule filter: like
    # territory, `scheduled_off` excludes without moving anyone.
    assert [c["worker_id"] for c in ranked] == [c.worker_id for c in unfiltered]
    assert {c["worker_id"]: c["exclusion_reasons"] for c in ranked}[W5] == ["scheduled_off"]
    dispatchable = [c["worker_id"] for c in ranked if not c["exclusion_reasons"]]
    assert dispatchable == [W4, W3]  # lower workload first, as before
    assert _dispatch(api).json()["offer"]["worker_id"] == W4


# --- Preview and offer ------------------------------------------------------------------


def test_preview_and_offer_share_the_evaluation(api: TestClient, seeded_database: Database) -> None:
    assert _reasons(api, W5) == ["scheduled_off"]
    refused = _dispatch(api, worker_id=W5)
    assert refused.status_code == 409
    assert refused.json()["error"]["details"] == {"exclusion_reasons": ["scheduled_off"]}
    assert (_job(seeded_database).status, _count(seeded_database, JobOffer, JobOffer.job_id == JOB)) == (
        "ready_for_dispatch", 0)
    # The automatic choice is preview's first dispatchable candidate.
    first = next(c["worker_id"] for c in sorted(_candidates(api).values(), key=lambda c: c["rank"])
                 if not c["exclusion_reasons"])
    assert _dispatch(api).json()["offer"]["worker_id"] == first


def test_nobody_scheduled_is_no_candidate_and_writes_nothing(api: TestClient, seeded_database: Database) -> None:
    _service_time(seeded_database, TUE.replace(hour=10))
    events = _count(seeded_database, JobEvent)
    response = _dispatch(api)
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"reason": "no_candidate_available", "previously_offered": []}
    assert _job(seeded_database).status == "ready_for_dispatch"
    assert (_count(seeded_database, JobOffer, JobOffer.job_id == JOB), _count(seeded_database, JobEvent)) == (
        0, events)


def test_offer_lifecycle_and_audit_are_unchanged(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerAvailability(worker_id=W4, status="unavailable"))
    events = _count(seeded_database, JobEvent)
    _candidates(api)  # a scheduled_off exclusion records nothing
    assert _count(seeded_database, JobEvent) == events
    offer = _dispatch(api).json()["offer"]
    assert (offer["worker_id"], offer["status"]) == (W3, "pending")
    assert _job(seeded_database).status == "offered"
    token = bearer(f"dev:{W3}:employee")
    assert api.post(f"/api/v1/worker/offers/{offer['id']}/accept", headers=token).status_code == 200
    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("accepted", W3)
    trail = api.get(f"/api/v1/worker/jobs/{JOB}/events", headers=token).json()["items"]
    assert [(e["event_type"], e["actor_type"]) for e in trail] == [("offered", "system"), ("accepted", "worker")]


def test_rejection_redispatches_only_to_scheduled_workers(api: TestClient) -> None:
    offered = []
    for _ in range(2):
        offer = _dispatch(api).json()["offer"]
        offered.append(offer["worker_id"])
        assert api.post(f"/api/v1/worker/offers/{offer['id']}/reject",
                        headers=bearer(f"dev:{offer['worker_id']}:employee"), json={"reason": "Busy"}).status_code == 200
    assert offered == [W3, W4]
    # Left: W5 and the seeded workers, none scheduled on Monday.
    response = _dispatch(api)
    assert response.status_code == 409
    assert response.json()["error"]["details"]["previously_offered"] == [W3, W4]
    assert _reasons(api, W5) == ["scheduled_off"]


# --- Job-less consumers (Modules 31-33) ---------------------------------------------------


def test_evaluation_without_a_service_time_is_not_schedule_filtered(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session:
        candidates = {c.worker_id: c for c in DispatchService(session, NOW).evaluate_candidates("Cleaning", None)}
        job = session.get(Job, JOB)
        assert job is not None
        with_job = {c.worker_id: c for c in DispatchService(session, NOW).find_candidates(job)}
    assert (candidates[W5].scheduled, candidates[W5].exclusion_reasons) == (None, [])
    assert (with_job[W5].scheduled, with_job[W5].exclusion_reasons) == (False, [ExclusionReason.SCHEDULED_OFF])
    assert with_job[W3].scheduled is True


def test_coverage_consumers_are_unchanged(api: TestClient, seeded_database: Database) -> None:
    assert api.put(f"{OPS_ROOT}/territories/t-north", headers=OPS, json={"name": "N", "code": "N"}).status_code == 200
    for worker_id in (W3, W5):
        assert api.put(f"{OPS_ROOT}/workers/{worker_id}/territories/t-north", headers=OPS,
                       json={"active": True}).status_code == 200
    with seeded_database.session_factory() as session:
        dispatchable = TerritoryCoverageService(session).currently_dispatchable("t-north", "cleaning", NOW)
        [intelligence] = CoverageIntelligenceService(session, NOW).query(territory_id="t-north", service_id="cleaning")
    # No job, so no service time: W5's missing schedule does not exclude it here.
    assert sorted(c.worker_id for c in dispatchable) == [W3, W5]
    assert intelligence.currently_dispatchable.workers == 2
    assert ExclusionReason.SCHEDULED_OFF.value not in intelligence.reason_counts
