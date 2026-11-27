"""Module 39: accepting a PRE-ASSIGNED job (`POST /worker/jobs/{id}/accept`)
checks the worker's CURRENT schedule against the job's whole expected
window — the same `require_schedule_covers` rule as Module 38's dispatched
offer acceptance (Module 37 `window_coverage`). Ownership and the status
check come first; a refusal is a 409 with `scheduled_off` /
`schedule_insufficient` and writes nothing. Accepted work is never
re-checked.

Weekly schedule used here (w-3003): Monday 09:00-17:00 IST. The test job
`job-pre` is assigned to w-3003 on Monday 2030-01-07 10:00-12:00 IST."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app.jobs.router as jobs_router
import app.offers.service as offers_service
from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.schedule.service import SCHEDULE_TIMEZONE
from app.workers.models import Worker
from tests.conftest import VENDOR, bearer

OPS = bearer("dev-operations:ops-1")
OPS_ROOT = "/api/v1/dev/operations"
JOBS = "/api/v1/worker/jobs"
JOB = "job-pre"
ACCEPT = f"{JOBS}/{JOB}/accept"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
IST = SCHEDULE_TIMEZONE
MON = datetime(2030, 1, 7, tzinfo=IST)
W3, W4 = "w-3003", "w-4004"
TOKEN, OTHER = bearer(f"dev:{W3}:employee"), bearer(f"dev:{W4}:employee")


def _block(start: str, end: str, day: int = 0) -> dict[str, Any]:
    return {"day_of_week": day, "start_time": start, "end_time": end}


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    for worker_id in (W3, W4):
        _worker(seeded_database, worker_id)
        _weekly(api, worker_id, [_block("09:00", "17:00")])
    _write(seeded_database, Job(
        id=JOB, assigned_worker_id=W3, customer_name="C", service_category="Cleaning", package_name="P",
        address="A", area="B", latitude=0.0, longitude=0.0, scheduled_at=MON.replace(hour=10).astimezone(UTC),
        estimated_duration_minutes=120, priority="normal", status="assigned"))


def _worker(db: Database, worker_id: str) -> None:
    _write(db, Worker(id=worker_id, workforce_type="employee", name=worker_id, phone=f"p-{worker_id}",
                      service_category="Cleaning", active=True))
    _write(db, WorkerAvailability(worker_id=worker_id, status="available"),
           WorkerCapacity(worker_id=worker_id, max_capacity=3),
           WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning", level="basic",
                       status="active"),
           WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning", status="approved",
                               approved_at=NOW))


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


def _weekly(api: TestClient, worker_id: str, entries: list[dict[str, Any]]) -> None:
    response = api.put(f"{OPS_ROOT}/workers/{worker_id}/schedule", headers=OPS, json={"entries": entries})
    assert response.status_code == 200, response.text


def _exception(api: TestClient, body: dict[str, Any]) -> None:
    response = api.put(f"{OPS_ROOT}/workers/{W3}/schedule/exceptions/{MON.date()}", headers=OPS, json=body)
    assert response.status_code == 200, response.text


def _override(*blocks: tuple[str, str]) -> dict[str, Any]:
    return {"exception_type": "working_override", "reason": None,
            "blocks": [{"start_time": s, "end_time": e} for s, e in blocks]}


def _window(db: Database, start: datetime, minutes: int) -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.scheduled_at, job.estimated_duration_minutes = start.astimezone(UTC), minutes


def _status(db: Database, status: str) -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.status = status


def _refused_for(response: Any) -> list[str]:
    assert response.status_code == 409, response.text
    return response.json()["error"]["details"]["exclusion_reasons"]  # type: ignore[no-any-return]


def _state(db: Database) -> tuple[Any, ...]:
    """Job status/assignee, its events, and the number of offers anywhere."""
    with db.session_factory() as session:
        job = session.get(Job, JOB)
        assert job is not None
        events = [(e.event_type, e.from_status, e.to_status, e.actor_type, e.actor_id) for e in session.scalars(
            select(JobEvent).where(JobEvent.job_id == JOB).order_by(JobEvent.id))]
        offers = session.scalar(select(func.count()).select_from(JobOffer))
        return job.status, job.assigned_worker_id, events, offers


ACCEPTED_EVENT = ("accepted", "assigned", "accepted", "worker", W3)


# --- Schedule coverage ---------------------------------------------------------------------


def test_sufficient_schedule_accepts(api: TestClient, seeded_database: Database) -> None:
    response = api.post(ACCEPT, headers=TOKEN)
    assert response.status_code == 200, response.text
    assert (response.json()["id"], response.json()["status"]) == (JOB, "accepted")
    status, assignee, events, _ = _state(seeded_database)
    assert (status, assignee, events) == ("accepted", W3, [ACCEPTED_EVENT])  # exactly the existing event


@pytest.mark.parametrize("hour, minutes, expected", [
    (10, 120, None),                       # 10:00-12:00
    (9, 120, None),                        # starts on the block start
    (15, 120, None),                       # ends on the block end
    (16, 120, "schedule_insufficient"),    # 16:00-18:00
    (18, 120, "scheduled_off"),            # 18:00-20:00
    (8, 120, "scheduled_off"),             # starts before the block
])
def test_schedule_examples(api: TestClient, seeded_database: Database, hour: int, minutes: int,
                           expected: str | None) -> None:
    _window(seeded_database, MON.replace(hour=hour), minutes)
    response = api.post(ACCEPT, headers=TOKEN)
    if expected is None:
        assert response.status_code == 200, response.text
    else:
        assert _refused_for(response) == [expected]


def test_the_two_reasons_never_appear_together(api: TestClient, seeded_database: Database) -> None:
    for hour in (6, 8, 9, 12, 15, 16, 17, 18, 22):
        _window(seeded_database, MON.replace(hour=hour), 120)
        response = api.post(ACCEPT, headers=TOKEN)
        if response.status_code == 200:
            _status(seeded_database, "assigned")
            continue
        reasons = _refused_for(response)
        assert len(reasons) == 1 and reasons[0] in ("scheduled_off", "schedule_insufficient")


def test_no_schedule_is_scheduled_off(api: TestClient) -> None:
    _weekly(api, W3, [])
    assert _refused_for(api.post(ACCEPT, headers=TOKEN)) == ["scheduled_off"]


def test_offered_pre_assigned_job_is_checked_too(api: TestClient, seeded_database: Database) -> None:
    # The direct route also accepts a pre-assigned job that is OFFERED (Module 22).
    _status(seeded_database, "offered")
    _weekly(api, W3, [_block("09:00", "11:00")])
    assert _refused_for(api.post(ACCEPT, headers=TOKEN)) == ["schedule_insufficient"]
    _weekly(api, W3, [_block("09:00", "17:00")])
    assert api.post(ACCEPT, headers=TOKEN).status_code == 200
    assert _state(seeded_database)[2] == [("accepted", "offered", "accepted", "worker", W3)]


# --- Date exceptions ------------------------------------------------------------------------


def test_day_off_is_scheduled_off(api: TestClient) -> None:
    _exception(api, {"exception_type": "day_off", "reason": "leave"})
    assert _refused_for(api.post(ACCEPT, headers=TOKEN)) == ["scheduled_off"]


def test_sufficient_working_override_accepts(api: TestClient) -> None:
    _exception(api, _override(("10:00", "12:00")))
    assert api.post(ACCEPT, headers=TOKEN).status_code == 200


def test_insufficient_working_override(api: TestClient) -> None:
    _exception(api, _override(("10:00", "11:00")))
    assert _refused_for(api.post(ACCEPT, headers=TOKEN)) == ["schedule_insufficient"]


# --- Refusal writes nothing; the same job can be accepted later -------------------------------


def test_a_refusal_changes_nothing(api: TestClient, seeded_database: Database) -> None:
    before = _state(seeded_database)
    assert before[:3] == ("assigned", W3, [])
    _weekly(api, W3, [_block("09:00", "11:00")])
    _refused_for(api.post(ACCEPT, headers=TOKEN))
    # Status, assignment, events (none) and offers (none created) unchanged.
    assert _state(seeded_database) == before
    assert api.get(f"{JOBS}/{JOB}", headers=TOKEN).json()["status"] == "assigned"


def test_restoring_the_schedule_accepts_the_same_job(api: TestClient, seeded_database: Database) -> None:
    _weekly(api, W3, [_block("13:00", "17:00")])
    assert _refused_for(api.post(ACCEPT, headers=TOKEN)) == ["scheduled_off"]
    _weekly(api, W3, [_block("09:00", "11:00")])
    assert _refused_for(api.post(ACCEPT, headers=TOKEN)) == ["schedule_insufficient"]
    _weekly(api, W3, [_block("09:00", "12:00")])
    assert api.post(ACCEPT, headers=TOKEN).status_code == 200
    assert _state(seeded_database)[:3] == ("accepted", W3, [ACCEPTED_EVENT])


# --- Authorization and the existing guards come first ----------------------------------------


def test_another_worker_cannot_accept_even_when_scheduled(api: TestClient, seeded_database: Database) -> None:
    before = _state(seeded_database)
    response = api.post(ACCEPT, headers=OTHER)  # W4 is scheduled 09:00-17:00 too
    assert response.status_code == 403
    assert _state(seeded_database) == before


def test_an_unauthorized_worker_gets_no_schedule_details(api: TestClient) -> None:
    _weekly(api, W3, [])  # the owner would be scheduled_off
    for headers in (OTHER, VENDOR):
        response = api.post(ACCEPT, headers=headers)
        assert response.status_code == 403
        assert "exclusion_reasons" not in response.text and "schedule" not in response.text.lower()
    assert api.post(f"{JOBS}/job-unknown/accept", headers=TOKEN).status_code == 404
    assert api.post(ACCEPT).status_code == 401


def test_status_check_comes_before_the_schedule(api: TestClient, seeded_database: Database) -> None:
    _status(seeded_database, "en_route")
    _weekly(api, W3, [])
    response = api.post(ACCEPT, headers=TOKEN)
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"current_status": "en_route", "requested_status": "accepted"}


# --- Cross-day: Module 37 behaviour ---------------------------------------------------------


def test_cross_day_window_follows_module_37(api: TestClient, seeded_database: Database) -> None:
    _weekly(api, W3, [_block("09:00", "23:59"), _block("00:00", "09:00", day=1)])
    _window(seeded_database, MON.replace(hour=23), 120)  # 23:00 Monday - 01:00 Tuesday
    assert _refused_for(api.post(ACCEPT, headers=TOKEN)) == ["schedule_insufficient"]
    _window(seeded_database, MON.replace(hour=22), 120)  # ends exactly at midnight
    assert _refused_for(api.post(ACCEPT, headers=TOKEN)) == ["schedule_insufficient"]
    _window(seeded_database, MON.replace(hour=21), 120)  # same day
    assert api.post(ACCEPT, headers=TOKEN).status_code == 200


# --- No retroactive invalidation ------------------------------------------------------------


def test_accepted_work_is_not_invalidated_by_a_schedule_change(api: TestClient, seeded_database: Database) -> None:
    assert api.post(ACCEPT, headers=TOKEN).status_code == 200
    after = _state(seeded_database)
    _weekly(api, W3, [])
    _exception(api, {"exception_type": "day_off", "reason": "leave"})
    assert _state(seeded_database) == after  # still accepted, still W3's, no event, no offer
    again = api.post(ACCEPT, headers=TOKEN)  # the existing status answer, not a schedule one
    assert again.status_code == 409 and "exclusion_reasons" not in again.json()["error"]["details"]
    # The rest of the lifecycle is not schedule-checked.
    assert api.post(f"{JOBS}/{JOB}/start-journey", headers=TOKEN).status_code == 200


# --- One rule for both acceptance paths -----------------------------------------------------


def test_both_paths_share_one_schedule_rule(api: TestClient, seeded_database: Database,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    assert jobs_router.require_schedule_covers is offers_service.require_schedule_covers
    calls: list[tuple[str, datetime, datetime]] = []
    real = offers_service.window_coverage

    def spy(db: Any, worker_id: str, start: datetime, end: datetime) -> Any:
        calls.append((worker_id, start, end))
        return real(db, worker_id, start, end)

    monkeypatch.setattr(offers_service, "window_coverage", spy)
    assert api.post(ACCEPT, headers=TOKEN).status_code == 200
    assert [(w, (e - s).total_seconds()) for w, s, e in calls] == [(W3, 7200.0)]  # one evaluation

    # Module 38's dispatched offer acceptance goes through the same function.
    calls.clear()
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, "job-1005")
        assert job is not None
        job.scheduled_at, job.estimated_duration_minutes = MON.replace(hour=13).astimezone(UTC), 60
    offer = api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS,
                     json={"valid_for_minutes": 30, "worker_id": W4})
    assert offer.status_code == 200, offer.text
    assert api.post(f"/api/v1/worker/offers/{offer.json()['offer']['id']}/accept", headers=OTHER).status_code == 200
    assert [(w, (e - s).total_seconds()) for w, s, e in calls] == [(W4, 3600.0)]


def test_dispatched_offer_acceptance_still_revalidates(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, "job-1005")
        assert job is not None
        job.scheduled_at, job.estimated_duration_minutes = MON.replace(hour=10).astimezone(UTC), 120
    offer = api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS,
                     json={"valid_for_minutes": 30, "worker_id": W4})
    assert offer.status_code == 200, offer.text
    _weekly(api, W4, [_block("09:00", "11:00")])
    response = api.post(f"/api/v1/worker/offers/{offer.json()['offer']['id']}/accept", headers=OTHER)
    assert _refused_for(response) == ["schedule_insufficient"]
    # A dispatched job is not the worker's yet: the direct route stays closed to it.
    assert api.post(f"{JOBS}/job-1005/accept", headers=OTHER).status_code == 403


# --- Pre-assigned offers (review fix: the offer route is checked too) ------------------------

OFFERS = "/api/v1/worker/offers"
PRE_OFFER = "offer-pre"


def _pre_assigned_offer(db: Database) -> None:
    """job-pre as a Module 22 offered job: assigned to W3, OFFERED, with
    W3's PENDING offer."""
    _status(db, "offered")
    _write(db, JobOffer(id=PRE_OFFER, job_id=JOB, worker_id=W3, offered_at=NOW, expires_at=NOW + timedelta(hours=1),
                        status="pending", priority="normal"))


def _offer_status(db: Database) -> str:
    with db.session_factory() as session:
        offer = session.get(JobOffer, PRE_OFFER)
        assert offer is not None
        return offer.status


def test_pre_assigned_offer_with_sufficient_schedule_accepts(api: TestClient, seeded_database: Database) -> None:
    _pre_assigned_offer(seeded_database)
    response = api.post(f"{OFFERS}/{PRE_OFFER}/accept", headers=TOKEN)
    assert response.status_code == 200 and response.json()["status"] == "accepted"
    status, assignee, events, _ = _state(seeded_database)
    assert (status, assignee, events) == ("accepted", W3, [("accepted", "offered", "accepted", "worker", W3)])


@pytest.mark.parametrize("blocks, reason", [
    ([_block("13:00", "17:00")], "scheduled_off"),          # not scheduled at 10:00
    ([], "scheduled_off"),                                  # no schedule
    ([_block("09:00", "11:00")], "schedule_insufficient"),  # 10:00-12:00 runs past 11:00
])
def test_pre_assigned_offer_refusal_changes_nothing(api: TestClient, seeded_database: Database,
                                                    blocks: list[dict[str, Any]], reason: str) -> None:
    _pre_assigned_offer(seeded_database)
    before = _state(seeded_database)
    _weekly(api, W3, blocks)
    assert _refused_for(api.post(f"{OFFERS}/{PRE_OFFER}/accept", headers=TOKEN)) == [reason]
    # Offer still PENDING; job OFFERED and still W3's; no event; no offer added.
    assert _offer_status(seeded_database) == "pending"
    assert _state(seeded_database) == before
    assert before[:3] == ("offered", W3, [])


def test_pre_assigned_offer_day_off_and_override(api: TestClient, seeded_database: Database) -> None:
    _pre_assigned_offer(seeded_database)
    _exception(api, {"exception_type": "day_off", "reason": "leave"})
    assert _refused_for(api.post(f"{OFFERS}/{PRE_OFFER}/accept", headers=TOKEN)) == ["scheduled_off"]
    _exception(api, _override(("10:00", "11:00")))
    assert _refused_for(api.post(f"{OFFERS}/{PRE_OFFER}/accept", headers=TOKEN)) == ["schedule_insufficient"]
    _exception(api, _override(("10:00", "12:00")))
    assert api.post(f"{OFFERS}/{PRE_OFFER}/accept", headers=TOKEN).status_code == 200


def test_restoring_the_schedule_accepts_the_same_pre_assigned_offer(api: TestClient,
                                                                    seeded_database: Database) -> None:
    _pre_assigned_offer(seeded_database)
    _weekly(api, W3, [_block("09:00", "11:00")])
    assert _refused_for(api.post(f"{OFFERS}/{PRE_OFFER}/accept", headers=TOKEN)) == ["schedule_insufficient"]
    _weekly(api, W3, [_block("09:00", "17:00")])
    assert api.post(f"{OFFERS}/{PRE_OFFER}/accept", headers=TOKEN).status_code == 200
    assert (_offer_status(seeded_database), _state(seeded_database)[:2]) == ("accepted", ("accepted", W3))


def test_pre_assigned_offer_ownership_comes_first(api: TestClient, seeded_database: Database) -> None:
    _pre_assigned_offer(seeded_database)
    _weekly(api, W3, [])
    response = api.post(f"{OFFERS}/{PRE_OFFER}/accept", headers=OTHER)  # W4 is scheduled
    assert response.status_code == 403 and "exclusion_reasons" not in response.text
    assert _offer_status(seeded_database) == "pending"


def test_seeded_pre_assigned_offer_no_longer_bypasses_the_schedule(api: TestClient,
                                                                   seeded_database: Database) -> None:
    # Seeded offer-1001 (w-1001's pre-assigned job-1001); w-1001 has no
    # schedule. Seeded offers expire relative to the real clock.
    api.app.dependency_overrides[get_now] = lambda: datetime.now(UTC)  # type: ignore[attr-defined]
    response = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert _refused_for(response) == ["scheduled_off"]
    with seeded_database.session_factory() as session:
        job, offer = session.get(Job, "job-1001"), session.get(JobOffer, "offer-1001")
        assert job is not None and offer is not None
        assert (job.status, job.assigned_worker_id, offer.status) == ("offered", "w-1001", "pending")
        assert session.scalar(select(func.count()).select_from(JobEvent).where(JobEvent.job_id == "job-1001")) == 0


def test_pre_assigned_offer_acceptance_uses_the_shared_rule(api: TestClient, seeded_database: Database,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """One call of `require_schedule_covers` (the direct and dispatched
    paths: `test_both_paths_share_one_schedule_rule`)."""
    seen: list[str] = []
    real = offers_service.require_schedule_covers

    def spy(db: Any, job: Job, worker_id: str, *rest: Any) -> None:  # S1-T2 follow-up: callers also pass the buffer
        seen.append(job.id)
        real(db, job, worker_id, *rest)

    monkeypatch.setattr(offers_service, "require_schedule_covers", spy)
    monkeypatch.setattr(jobs_router, "require_schedule_covers", spy)
    _pre_assigned_offer(seeded_database)
    assert api.post(f"{OFFERS}/{PRE_OFFER}/accept", headers=TOKEN).status_code == 200
    assert seen == [JOB]
