"""Module 37: the schedule must cover the job's whole expected service
window [scheduled_at, scheduled_at + estimated_duration_minutes).
Not scheduled at the start: `scheduled_off` (Module 36, unchanged).
Scheduled at the start, window not continuously covered:
`schedule_insufficient`. Same-day blocks only: no overnight semantics.

Weekly schedule used here (w-3003, w-4004): Monday 09:00-17:00 IST;
w-5005 Monday 09:00-11:00. 2030-01-07 is a Monday, 2030-01-08 a Tuesday."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch.service import DispatchService
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.schedule.service import SCHEDULE_TIMEZONE, WindowCoverage, is_scheduled_for, window_coverage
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


def _block(start: str, end: str, day: int = 0) -> dict[str, Any]:
    return {"day_of_week": day, "start_time": start, "end_time": end}


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    for worker_id in (W3, W4, W5):
        _cleaner(seeded_database, worker_id)
    for worker_id in (W3, W4):
        _weekly(api, worker_id, [_block("09:00", "17:00")])
    _weekly(api, W5, [_block("09:00", "11:00")])
    _window(seeded_database, MON.replace(hour=10), 120)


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


def _exception(api: TestClient, worker_id: str, on: datetime, body: dict[str, Any]) -> None:
    response = api.put(f"{OPS_ROOT}/workers/{worker_id}/schedule/exceptions/{on.date()}", headers=OPS, json=body)
    assert response.status_code == 200, response.text


def _override(*blocks: tuple[str, str]) -> dict[str, Any]:
    return {"exception_type": "working_override", "reason": None,
            "blocks": [{"start_time": s, "end_time": e} for s, e in blocks]}


def _window(db: Database, start: datetime, minutes: int) -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.scheduled_at, job.estimated_duration_minutes = start.astimezone(UTC), minutes


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


def _candidates(api: TestClient) -> dict[str, dict[str, Any]]:
    response = api.post(PREVIEW, headers=OPS)
    assert response.status_code == 200, response.text
    return {c["worker_id"]: c for c in response.json()["candidates"]}


def _reasons(api: TestClient, worker_id: str = W3) -> list[str]:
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


# --- The coverage rule ----------------------------------------------------------------------


@pytest.mark.parametrize("hour, minutes, expected", [
    (10, 120, []),                          # 10:00-12:00, inside one block
    (9, 120, []),                           # starts exactly at the block start
    (15, 120, []),                          # ends exactly at the block end (end-exclusive)
    (9, 480, []),                           # the whole block
    (16, 120, ["schedule_insufficient"]),   # 16:00-18:00 runs past 17:00
    (16, 61, ["schedule_insufficient"]),    # one minute over
    (17, 60, ["scheduled_off"]),            # the block end is not scheduled
    (18, 120, ["scheduled_off"]),           # not scheduled at the start
    (8, 120, ["scheduled_off"]),            # covered later, but not at the start
])
def test_window_coverage_against_one_block(api: TestClient, seeded_database: Database, hour: int, minutes: int,
                                           expected: list[str]) -> None:
    _window(seeded_database, MON.replace(hour=hour), minutes)
    assert _reasons(api) == expected


def test_adjacent_blocks_are_continuous(api: TestClient, seeded_database: Database) -> None:
    _weekly(api, W3, [_block("09:00", "12:00"), _block("12:00", "17:00")])
    _window(seeded_database, MON.replace(hour=10), 7 * 60)  # 10:00-17:00
    assert _reasons(api) == []


def test_three_adjacent_blocks_are_continuous(api: TestClient, seeded_database: Database) -> None:
    _weekly(api, W3, [_block("09:00", "11:00"), _block("11:00", "13:00"), _block("13:00", "17:00")])
    _window(seeded_database, MON.replace(hour=10), 6 * 60)  # 10:00-16:00
    assert _reasons(api) == []


def test_a_gap_between_blocks_is_insufficient(api: TestClient, seeded_database: Database) -> None:
    _weekly(api, W3, [_block("09:00", "12:00"), _block("13:00", "17:00")])
    _window(seeded_database, MON.replace(hour=10), 4 * 60)  # 10:00-14:00 crosses the 12:00-13:00 gap
    assert _reasons(api) == ["schedule_insufficient"]
    _window(seeded_database, MON.replace(hour=13), 4 * 60)  # 13:00-17:00, inside the second block
    assert _reasons(api) == []


def test_inactive_blocks_never_cover(api: TestClient, seeded_database: Database) -> None:
    _weekly(api, W3, [_block("09:00", "12:00"), {**_block("12:00", "17:00"), "active": False}])
    _window(seeded_database, MON.replace(hour=10), 4 * 60)
    assert _reasons(api) == ["schedule_insufficient"]


# --- Date exceptions (Module 35 semantics) ---------------------------------------------------


def test_day_off_prevents_coverage(api: TestClient) -> None:
    _exception(api, W3, MON, {"exception_type": "day_off", "reason": "leave"})
    assert _reasons(api) == ["scheduled_off"]


def test_working_override_provides_coverage(api: TestClient, seeded_database: Database) -> None:
    _window(seeded_database, TUE.replace(hour=15), 120)  # no weekly block on Tuesday
    assert _reasons(api) == ["scheduled_off"]
    _exception(api, W3, TUE, _override(("14:00", "18:00")))
    assert _reasons(api) == []


def test_working_override_with_insufficient_duration(api: TestClient, seeded_database: Database) -> None:
    _window(seeded_database, TUE.replace(hour=15), 120)
    _exception(api, W3, TUE, _override(("14:00", "16:00")))
    assert _reasons(api) == ["schedule_insufficient"]


def test_working_override_blocks_replace_the_weekly_ones(api: TestClient, seeded_database: Database) -> None:
    # Weekly Monday 09:00-17:00 would cover 10:00-12:00; the override's
    # 10:00-11:00 is what counts.
    _exception(api, W3, MON, _override(("10:00", "11:00"), ("15:00", "17:00")))
    assert _reasons(api) == ["schedule_insufficient"]


# --- Module 36 behaviour is unchanged ----------------------------------------------------------


def test_module_36_scheduled_off_is_unchanged(api: TestClient, seeded_database: Database) -> None:
    _weekly(api, W4, [])
    candidates = _candidates(api)
    assert candidates[W4]["exclusion_reasons"] == ["scheduled_off"]  # no schedule
    _window(seeded_database, MON.replace(hour=18), 30)
    assert _reasons(api) == ["scheduled_off"]  # a short job, still off at its start


def test_the_two_schedule_reasons_never_combine(api: TestClient, seeded_database: Database) -> None:
    for hour in (8, 10, 16, 18):
        _window(seeded_database, MON.replace(hour=hour), 120)
        for reasons in (c["exclusion_reasons"] for c in _candidates(api).values()):
            assert not {"scheduled_off", "schedule_insufficient"} <= set(reasons)


# --- Independent of every other layer ---------------------------------------------------------


def test_availability_still_filters(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerAvailability(worker_id=W3, status="unavailable"),
           WorkerAvailability(worker_id=W5, status="on_break"))
    candidates = _candidates(api)
    assert candidates[W3]["exclusion_reasons"] == ["unavailable"]  # covered, still unavailable
    assert candidates[W5]["exclusion_reasons"] == ["unavailable", "schedule_insufficient"]


def test_capacity_still_filters(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerCapacity(worker_id=W3, max_capacity=1),
           Job(id="job-busy", assigned_worker_id=W3, customer_name="C", service_category="Cleaning",
               package_name="P", address="A", area="B", latitude=0.0, longitude=0.0, scheduled_at=NOW,
               estimated_duration_minutes=60, priority="normal", status="in_progress"))
    assert _reasons(api) == ["at_capacity"]


def test_eligibility_still_filters(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerQualification(id=f"q-{W5}", worker_id=W5, service_id="cleaning",
                                                status="in_progress", approved_at=None))
    candidates = _candidates(api)
    assert candidates[W5]["exclusion_reasons"] == ["training_required", "schedule_insufficient"]


def test_territory_still_filters(api: TestClient) -> None:
    for territory_id, code in (("t-north", "N"), ("t-south", "S")):
        assert api.put(f"{OPS_ROOT}/territories/{territory_id}", headers=OPS,
                       json={"name": territory_id, "code": code}).status_code == 200
    for worker_id, territory_id in ((W3, "t-north"), (W4, "t-south"), (W5, "t-north")):
        assert api.put(f"{OPS_ROOT}/workers/{worker_id}/territories/{territory_id}", headers=OPS,
                       json={"active": True}).status_code == 200
    assert api.put(f"{OPS_ROOT}/jobs/{JOB}/territory", headers=OPS, json={"territory_id": "t-north"}).status_code == 200
    candidates = _candidates(api)
    assert candidates[W3]["exclusion_reasons"] == []
    assert candidates[W4]["exclusion_reasons"] == ["territory_not_covered"]  # covered by schedule only
    assert candidates[W5]["exclusion_reasons"] == ["schedule_insufficient"]  # in territory only


# --- Ranking -------------------------------------------------------------------------------------


def test_ranking_is_unchanged(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, Job(id="job-busy", assigned_worker_id=W3, customer_name="C", service_category="Cleaning",
                                package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
                                scheduled_at=NOW, estimated_duration_minutes=60, priority="normal",
                                status="in_progress"))
    with seeded_database.session_factory() as session:
        service = DispatchService(session, NOW)
        unfiltered = service.rank_candidates(service.evaluate_candidates("Cleaning", None))
    ranked = sorted(_candidates(api).values(), key=lambda c: c["rank"])
    # W5 (workload 0) keeps its position although it is schedule_insufficient.
    assert [c["worker_id"] for c in ranked] == [c.worker_id for c in unfiltered]
    assert [c["worker_id"] for c in ranked if not c["exclusion_reasons"]] == [W4, W3]


# --- Preview and offer ----------------------------------------------------------------------------


def test_preview_automatic_and_named_offer_share_the_evaluation(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerAvailability(worker_id=W4, status="unavailable"))
    # W5 ranks first (workload 0, id) but cannot cover 10:00-12:00.
    assert _reasons(api, W5) == ["schedule_insufficient"]
    refused = _dispatch(api, worker_id=W5)
    assert refused.status_code == 409
    assert refused.json()["error"]["details"] == {"exclusion_reasons": ["schedule_insufficient"]}
    assert (_job(seeded_database).status, _count(seeded_database, JobOffer, JobOffer.job_id == JOB)) == (
        "ready_for_dispatch", 0)
    assert _dispatch(api).json()["offer"]["worker_id"] == W3


def test_nobody_covering_the_window_is_no_candidate(api: TestClient, seeded_database: Database) -> None:
    _window(seeded_database, MON.replace(hour=16), 120)  # W3/W4 insufficient, W5 off
    events = _count(seeded_database, JobEvent)
    response = _dispatch(api)
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"reason": "no_candidate_available", "previously_offered": []}
    assert _job(seeded_database).status == "ready_for_dispatch"
    assert (_count(seeded_database, JobOffer, JobOffer.job_id == JOB), _count(seeded_database, JobEvent)) == (
        0, events)


def test_offer_lifecycle_and_events_are_unchanged(api: TestClient, seeded_database: Database) -> None:
    events = _count(seeded_database, JobEvent)
    _candidates(api)  # schedule_insufficient for W5 records nothing
    assert _count(seeded_database, JobEvent) == events
    offer = _dispatch(api, worker_id=W3).json()["offer"]
    assert (offer["worker_id"], offer["status"]) == (W3, "pending")
    token = bearer(f"dev:{W3}:employee")
    assert api.post(f"/api/v1/worker/offers/{offer['id']}/accept", headers=token).status_code == 200
    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("accepted", W3)
    trail = api.get(f"/api/v1/worker/jobs/{JOB}/events", headers=token).json()["items"]
    assert [(e["event_type"], e["actor_type"]) for e in trail] == [("offered", "system"), ("accepted", "worker")]


# --- Cross-day windows: no overnight semantics -------------------------------------------------


def test_a_window_crossing_midnight_is_never_covered(api: TestClient, seeded_database: Database) -> None:
    _weekly(api, W3, [_block("09:00", "23:59"), _block("00:00", "09:00", day=1)])  # Monday late, Tuesday early
    _window(seeded_database, MON.replace(hour=23), 120)  # 23:00 Monday - 01:00 Tuesday
    assert _reasons(api) == ["schedule_insufficient"]  # Tuesday's block is not joined to Monday's
    _window(seeded_database, MON.replace(hour=22), 120)  # ends exactly at midnight
    assert _reasons(api) == ["schedule_insufficient"]
    _window(seeded_database, MON.replace(hour=21), 120)  # 21:00-23:00, same day
    assert _reasons(api) == []
    _window(seeded_database, TUE.replace(hour=0, minute=30), 120)  # starts on Tuesday: Tuesday's blocks
    assert _reasons(api) == []


def test_a_window_crossing_midnight_starting_off_schedule_is_scheduled_off(api: TestClient,
                                                                         seeded_database: Database) -> None:
    _window(seeded_database, MON.replace(hour=23), 120)
    assert _reasons(api) == ["scheduled_off"]


# --- The schedule service ---------------------------------------------------------------------------


def test_window_coverage_matches_is_scheduled_for_at_the_start(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session:
        for hour in (8, 9, 12, 16, 17, 18):
            start = MON.replace(hour=hour)
            result = window_coverage(session, W3, start, start + timedelta(minutes=90))
            assert result.scheduled_at_start == is_scheduled_for(session, W3, start)
        # A naive datetime is UTC, as everywhere in the backend: 04:30 UTC is 10:00 IST.
        assert window_coverage(session, W3, datetime(2030, 1, 7, 4, 30), datetime(2030, 1, 7, 6, 30)) == \
            WindowCoverage(scheduled_at_start=True, covers_window=True)


@pytest.mark.parametrize("minutes", [0, -30])
def test_window_coverage_refuses_an_empty_or_reversed_window(seeded_database: Database, minutes: int) -> None:
    # Jobs cannot have such a window (estimated_duration_minutes > 0 is a
    # database constraint); the service refuses it rather than guess.
    with seeded_database.session_factory() as session, pytest.raises(ValueError):
        window_coverage(session, W3, MON.replace(hour=10), MON.replace(hour=10) + timedelta(minutes=minutes))


# --- Job-less consumers (Modules 31-33) ---------------------------------------------------------------


def test_evaluation_without_a_job_window_is_not_schedule_filtered(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session:
        job = session.get(Job, JOB)
        assert job is not None
        service = DispatchService(session, NOW)
        jobless = {c.worker_id: c for c in service.evaluate_candidates("Cleaning", None)}
        with_job = {c.worker_id: c for c in service.find_candidates(job)}
    assert (jobless[W5].scheduled, jobless[W5].schedule_covers_window, jobless[W5].exclusion_reasons) == (
        None, None, [])
    assert (with_job[W5].scheduled, with_job[W5].schedule_covers_window) == (True, False)
    assert (with_job[W3].scheduled, with_job[W3].schedule_covers_window) == (True, True)
