"""Module 38: accepting a dispatched offer re-checks the worker's CURRENT
schedule against the job's whole expected window (Module 37
`window_coverage`). Failing it is a 409 with `scheduled_off` /
`schedule_insufficient`; nothing is written and nothing withdraws the
offer — it stays PENDING and can be accepted once the schedule covers the
job again. (Pre-assigned offers: see the Module 39 tests.)

Weekly schedule used here (w-3003, w-4004): Monday 09:00-17:00 IST.
job-1005 is moved to Monday 2030-01-07 10:00-12:00 IST."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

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
JOB = "job-1005"  # seeded: Cleaning, READY_FOR_DISPATCH, unassigned
OFFER = f"/api/v1/dev/dispatch/jobs/{JOB}/offer"
OPS_ROOT = "/api/v1/dev/operations"
OFFERS = "/api/v1/worker/offers"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
IST = SCHEDULE_TIMEZONE
MON = datetime(2030, 1, 7, tzinfo=IST)
W3, W4 = "w-3003", "w-4004"
TOKEN = bearer(f"dev:{W3}:employee")


def _block(start: str, end: str, day: int = 0) -> dict[str, Any]:
    return {"day_of_week": day, "start_time": start, "end_time": end}


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    _at(api, NOW)
    for worker_id in (W3, W4):
        _cleaner(seeded_database, worker_id)
        _weekly(api, worker_id, [_block("09:00", "17:00")])
    _window(seeded_database, MON.replace(hour=10), 120)


def _at(api: TestClient, when: datetime) -> None:
    api.app.dependency_overrides[get_now] = lambda: when  # type: ignore[attr-defined]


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


def _exception(api: TestClient, on: datetime, body: dict[str, Any], worker_id: str = W3) -> None:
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


def _offer(api: TestClient, worker_id: str = W3) -> str:
    response = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30, "worker_id": worker_id})
    assert response.status_code == 200, response.text
    return response.json()["offer"]["id"]  # type: ignore[no-any-return]


def _accept(api: TestClient, offer_id: str, headers: dict[str, str] = TOKEN) -> Any:
    return api.post(f"{OFFERS}/{offer_id}/accept", headers=headers)


def _refused_for(response: Any) -> list[str]:
    assert response.status_code == 409, response.text
    return response.json()["error"]["details"]["exclusion_reasons"]  # type: ignore[no-any-return]


def _state(db: Database) -> tuple[Any, ...]:
    """Job status/assignee, every offer of the job, and its event count."""
    with db.session_factory() as session:
        job = session.get(Job, JOB)
        assert job is not None
        offers = [(o.id, o.worker_id, o.status) for o in session.scalars(
            select(JobOffer).where(JobOffer.job_id == JOB).order_by(JobOffer.id))]
        events = session.scalar(select(func.count()).select_from(JobEvent).where(JobEvent.job_id == JOB))
        return job.status, job.assigned_worker_id, offers, events


def _events(api: TestClient) -> list[tuple[str, str]]:
    items = api.get(f"/api/v1/worker/jobs/{JOB}/events", headers=TOKEN).json()["items"]
    return [(e["event_type"], e["actor_type"]) for e in items]


# --- Unchanged schedule ---------------------------------------------------------------------


def test_unchanged_sufficient_schedule_accepts(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer(api)
    response = _accept(api, offer_id)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "accepted"
    status, assignee, offers, _ = _state(seeded_database)
    assert (status, assignee, offers) == ("accepted", W3, [(offer_id, W3, "accepted")])
    # Exactly the existing events.
    assert _events(api) == [("offered", "system"), ("accepted", "worker")]


# --- Changed schedule -----------------------------------------------------------------------


def test_schedule_becoming_insufficient_blocks_acceptance(api: TestClient) -> None:
    offer_id = _offer(api)
    _weekly(api, W3, [_block("09:00", "11:00")])  # 10:00-12:00 no longer fits
    assert _refused_for(_accept(api, offer_id)) == ["schedule_insufficient"]


@pytest.mark.parametrize("blocks", [[_block("13:00", "17:00")], [_block("09:00", "09:30")], []])
def test_worker_no_longer_scheduled_at_the_start_is_scheduled_off(api: TestClient,
                                                                  blocks: list[dict[str, Any]]) -> None:
    offer_id = _offer(api)
    _weekly(api, W3, blocks)
    assert _refused_for(_accept(api, offer_id)) == ["scheduled_off"]


def test_a_refused_acceptance_writes_nothing(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer(api)
    before = _state(seeded_database)
    assert before[:3] == ("offered", None, [(offer_id, W3, "pending")])
    _weekly(api, W3, [_block("09:00", "11:00")])
    _refused_for(_accept(api, offer_id))
    # Offer still PENDING, job still OFFERED and unassigned, no event.
    assert _state(seeded_database) == before
    assert api.get(f"{OFFERS}/{offer_id}", headers=TOKEN).json()["status"] == "pending"


def test_restoring_the_schedule_lets_the_same_offer_be_accepted(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer(api)
    _weekly(api, W3, [_block("13:00", "17:00")])
    assert _refused_for(_accept(api, offer_id)) == ["scheduled_off"]
    _weekly(api, W3, [_block("09:00", "11:00")])
    assert _refused_for(_accept(api, offer_id)) == ["schedule_insufficient"]
    _weekly(api, W3, [_block("09:00", "17:00")])
    assert _accept(api, offer_id).status_code == 200
    assert _state(seeded_database)[:3] == ("accepted", W3, [(offer_id, W3, "accepted")])
    assert _events(api) == [("offered", "system"), ("accepted", "worker")]


def test_a_schedule_change_withdraws_nothing(api: TestClient, seeded_database: Database) -> None:
    """No cancel / reject / expire / reassign / new offer / status change:
    only acceptance is blocked."""
    offer_id = _offer(api)
    before = _state(seeded_database)
    _weekly(api, W3, [])
    _exception(api, MON, {"exception_type": "day_off", "reason": "leave"})
    assert _state(seeded_database) == before  # the schedule change alone
    _refused_for(_accept(api, offer_id))
    assert api.get(OFFERS, headers=TOKEN).json()["items"][0]["status"] == "pending"
    # Dispatch still sees the live offer: nothing was reopened or re-offered.
    assert api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30}).status_code == 409
    assert _state(seeded_database) == before


def test_the_worker_can_still_reject(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer(api)
    _weekly(api, W3, [])
    response = api.post(f"{OFFERS}/{offer_id}/reject", headers=TOKEN, json={"reason": "Not working that day"})
    assert response.status_code == 200 and response.json()["status"] == "rejected"
    assert _state(seeded_database)[0] == "ready_for_dispatch"  # Module 29, unchanged


# --- Date exceptions (Module 35) ------------------------------------------------------------


def test_working_override_is_respected(api: TestClient) -> None:
    offer_id = _offer(api)
    _exception(api, MON, _override(("10:00", "11:00")))
    assert _refused_for(_accept(api, offer_id)) == ["schedule_insufficient"]
    _exception(api, MON, _override(("08:00", "09:00")))
    assert _refused_for(_accept(api, offer_id)) == ["scheduled_off"]
    _exception(api, MON, _override(("10:00", "11:00"), ("11:00", "12:00")))  # adjacent: covered
    assert _accept(api, offer_id).status_code == 200


def test_day_off_is_respected(api: TestClient) -> None:
    offer_id = _offer(api)
    _exception(api, MON, {"exception_type": "day_off", "reason": "leave"})
    assert _refused_for(_accept(api, offer_id)) == ["scheduled_off"]
    assert api.delete(f"{OPS_ROOT}/workers/{W3}/schedule/exceptions/{MON.date()}", headers=OPS).status_code == 200
    assert _accept(api, offer_id).status_code == 200  # weekly schedule again


# --- Existing guards come first and are unchanged ---------------------------------------------


def test_expiry_is_unchanged(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer(api)
    _weekly(api, W3, [])
    _at(api, NOW + timedelta(minutes=31))
    response = _accept(api, offer_id)
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"offer_status": "expired"}  # the Module 29 answer
    status, assignee, offers, _ = _state(seeded_database)
    assert (status, assignee, offers) == ("ready_for_dispatch", None, [(offer_id, W3, "expired")])


def test_ownership_is_checked_before_the_schedule(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer(api)
    _weekly(api, W3, [])
    before = _state(seeded_database)
    assert _accept(api, offer_id, headers=bearer(f"dev:{W4}:employee")).status_code == 403
    assert _accept(api, offer_id, headers=VENDOR).status_code == 403
    assert _accept(api, "offer-unknown").status_code == 404
    assert _state(seeded_database) == before


def test_another_workers_offer_cannot_be_accepted_even_when_scheduled(api: TestClient) -> None:
    offer_id = _offer(api)
    assert _accept(api, offer_id, headers=bearer(f"dev:{W4}:employee")).status_code == 403  # W4 is scheduled


def test_an_already_accepted_offer_keeps_its_answer(api: TestClient) -> None:
    offer_id = _offer(api)
    assert _accept(api, offer_id).status_code == 200
    _weekly(api, W3, [])
    again = _accept(api, offer_id)
    assert again.status_code == 200  # T-M2b: the same partner repeating an accepted offer gets the same answer, not a schedule re-check
    assert again.json()["status"] == "accepted"


def test_job_transition_rules_are_checked_before_the_schedule(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer(api)
    _weekly(api, W3, [])
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.status = "completed"
    response = _accept(api, offer_id)
    assert response.status_code == 409
    assert response.json()["error"]["message"] == "This job is no longer available."


# Pre-assigned (Module 22) offers are schedule-validated too since the
# Module 39 review fix: tests/test_preassigned_job_schedule_validation.py.


# --- Cross-day windows: Module 37 behaviour ---------------------------------------------------


def test_cross_day_window_follows_module_37(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer(api)
    _weekly(api, W3, [_block("09:00", "23:59"), _block("00:00", "09:00", day=1)])
    _window(seeded_database, MON.replace(hour=23), 120)  # 23:00 Monday - 01:00 Tuesday
    assert _refused_for(_accept(api, offer_id)) == ["schedule_insufficient"]
    _window(seeded_database, MON.replace(hour=21), 120)  # 21:00-23:00, same day
    assert _accept(api, offer_id).status_code == 200


# --- Dispatch-time behaviour is unchanged -----------------------------------------------------


def test_offer_creation_still_filters_on_the_schedule(api: TestClient, seeded_database: Database) -> None:
    _weekly(api, W3, [_block("09:00", "11:00")])
    _weekly(api, W4, [_block("13:00", "17:00")])
    for worker_id, reason in ((W3, "schedule_insufficient"), (W4, "scheduled_off")):
        response = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30, "worker_id": worker_id})
        assert _refused_for(response) == [reason]
    assert _state(seeded_database)[:3] == ("ready_for_dispatch", None, [])
