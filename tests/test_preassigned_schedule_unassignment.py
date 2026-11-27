"""Module 42: `unassign_worker` on `POST /dev/operations/workers/{id}/schedule-impact/actions`
— operations explicitly release a PRE-ASSIGNED job the worker's CURRENT
schedule no longer covers. Supported only where the existing state machine
has a way back to dispatch: an OFFERED job assigned to the worker with the
worker's live pending offer (Module 22). Effect, in one transaction: the
existing rejection (`offer_rejected`) + OFFERED -> READY_FOR_DISPATCH with
`assigned_worker_id` cleared (`dispatch_reopened`). Nothing is offered to
anyone; a refused action writes nothing.

Module 43 extends the action to ASSIGNED jobs and to OFFERED jobs without a
live offer (tests/test_preassigned_release_state.py); this file keeps the
Module 42 path.

Weekly schedule (w-3003, w-4004): Monday 09:00-17:00 IST. Jobs are on
Monday 2030-01-07 (IST)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.schedule import actions
from app.schedule.models import WorkerScheduleEntry, WorkerScheduleException
from app.schedule.service import SCHEDULE_TIMEZONE
from app.workers.models import Worker
from tests.conftest import bearer

OPS = bearer("dev-operations:ops-1")
OPS_ROOT = "/api/v1/dev/operations"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
IST = SCHEDULE_TIMEZONE
MON = datetime(2030, 1, 7, tzinfo=IST)
W3, W4 = "w-3003", "w-4004"
TOKEN = bearer(f"dev:{W3}:employee")
ACTIONS = f"{OPS_ROOT}/workers/{W3}/schedule-impact/actions"
IMPACT = f"{OPS_ROOT}/workers/{W3}/schedule-impact"
JOB, OFFER = "job-p", "offer-job-p"
UNASSIGN = {"job_id": JOB, "action": "unassign_worker"}
REJECT = {"job_id": JOB, "action": "reject_offer"}


def _block(start: str, end: str, day: int = 0) -> dict[str, Any]:
    return {"day_of_week": day, "start_time": start, "end_time": end}


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    for worker_id in (W3, W4):
        _write(seeded_database, Worker(id=worker_id, workforce_type="employee", name=worker_id,
                                       phone=f"p-{worker_id}", service_category="Cleaning", active=True))
        _write(seeded_database, WorkerAvailability(worker_id=worker_id, status="available"),
               WorkerCapacity(worker_id=worker_id, max_capacity=3),
               WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning", level="basic",
                           status="active"),
               WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning",
                                   status="approved", approved_at=NOW))
        _weekly(api, worker_id, [_block("09:00", "17:00")])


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


def _job(db: Database, job_id: str, hour: int, minutes: int = 120, status: str = "offered",
         assigned: str | None = W3) -> None:
    _write(db, Job(id=job_id, assigned_worker_id=assigned, customer_name="C", service_category="Cleaning",
                   package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
                   scheduled_at=MON.replace(hour=hour).astimezone(UTC), estimated_duration_minutes=minutes,
                   priority="normal", status=status))


def _offer(db: Database, offer_id: str, job_id: str, worker_id: str = W3, status: str = "pending",
           expires_at: datetime = NOW + timedelta(days=1)) -> None:
    _write(db, JobOffer(id=offer_id, job_id=job_id, worker_id=worker_id, offered_at=NOW - timedelta(minutes=5),
                        expires_at=expires_at, status=status, priority="normal",
                        response_at=None if status in ("pending", "cancelled") else NOW,
                        rejection_reason="busy" if status == "rejected" else None))


def _preassigned(db: Database, hour: int, minutes: int = 120) -> None:
    """An OFFERED job assigned to W3 with W3's live pending offer (Module 22)."""
    _job(db, JOB, hour, minutes)
    _offer(db, OFFER, JOB)


def _act(api: TestClient, body: dict[str, Any] = UNASSIGN, headers: dict[str, str] = OPS,
         path: str = ACTIONS) -> Any:
    return api.post(path, headers=headers, json=body)


def _refused(response: Any, status: int = 409) -> dict[str, Any]:
    assert response.status_code == status, response.text
    return response.json()["error"]  # type: ignore[no-any-return]


def _snapshot(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        def rows(model: Any, *cols: str) -> list[tuple[Any, ...]]:
            return sorted(tuple(getattr(r, c) for c in cols) for r in session.scalars(select(model)))

        return (rows(Job, "id", "status", "assigned_worker_id", "updated_at"),
                rows(JobOffer, "id", "status", "response_at", "rejection_reason", "updated_at"),
                rows(JobEvent, "id"),
                rows(WorkerScheduleEntry, "id", "active", "updated_at"),
                rows(WorkerScheduleException, "id", "active", "updated_at"),
                _readiness(db))


def _readiness(db: Database) -> list[tuple[Any, ...]]:
    """Availability, capacity, skills, qualifications, worker rows."""
    with db.session_factory() as session:
        out: list[tuple[Any, ...]] = []
        for model, cols in ((WorkerAvailability, ("worker_id", "status")),
                            (WorkerCapacity, ("worker_id", "max_capacity")),
                            (WorkerSkill, ("id", "status", "level")),
                            (WorkerQualification, ("id", "status")),
                            (Worker, ("id", "active", "workforce_type"))):
            out += sorted(tuple(getattr(r, c) for c in cols) for r in session.scalars(select(model)))
        return out


def _events(db: Database, job_id: str = JOB) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        return [(e.event_type, e.from_status, e.to_status, e.actor_type, e.actor_id, e.details)
                for e in session.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]


def _offers(db: Database, job_id: str = JOB) -> list[tuple[str, str, str]]:
    with db.session_factory() as session:
        return sorted((o.id, o.worker_id, o.status)
                      for o in session.scalars(select(JobOffer).where(JobOffer.job_id == job_id)))


def _row(db: Database, model: Any, key: str) -> Any:
    with db.session_factory() as session:
        return session.get(model, key)


# --- The supported action --------------------------------------------------------------------


@pytest.mark.parametrize("hour, reason", [(18, "scheduled_off"), (16, "schedule_insufficient")])
def test_operations_unassigns_an_uncovered_preassigned_job(api: TestClient, seeded_database: Database,
                                                           hour: int, reason: str) -> None:
    _preassigned(seeded_database, hour)
    readiness = _readiness(seeded_database)
    response = _act(api)
    assert response.status_code == 200, response.text
    body = response.json()
    assert {k: body[k] for k in ("worker_id", "job_id", "action", "result", "schedule_coverage", "job_status",
                                 "job_assigned_worker_id")} == {
        "worker_id": W3, "job_id": JOB, "action": "unassign_worker", "result": "dispatch_reopened",
        "schedule_coverage": reason, "job_status": "ready_for_dispatch", "job_assigned_worker_id": None}
    assert (body["offer"]["id"], body["offer"]["status"], body["offer"]["rejection_reason"]) == (
        OFFER, "rejected", reason)

    job = _row(seeded_database, Job, JOB)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    # No new offer, to anyone; no replacement worker.
    assert _offers(seeded_database) == [(OFFER, W3, "rejected")]
    # Availability, capacity, eligibility, worker rows untouched.
    assert _readiness(seeded_database) == readiness
    # The existing events, once each, system actor + operator in `requested_by`.
    assert _events(seeded_database) == [
        ("offer_rejected", None, None, "system", None,
         {"offer_id": OFFER, "reason": reason, "requested_by": "ops-1"}),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
         {"offer_id": OFFER, "worker_id": W3, "reason": "offer_rejected", "unassigned_worker_id": W3,
          "requested_by": "ops-1"}),
    ]


def test_released_job_is_dispatchable_only_by_an_explicit_call(api: TestClient,
                                                               seeded_database: Database) -> None:
    _preassigned(seeded_database, 18)
    assert _act(api).status_code == 200
    # It leaves the worker's job list and pending work; nobody was offered it.
    assert JOB not in [j["id"] for j in api.get("/api/v1/worker/jobs", headers=TOKEN).json()["items"]]
    assert _refused(api.get(f"/api/v1/worker/jobs/{JOB}", headers=TOKEN), 403)["code"] == "forbidden"
    assert api.get(IMPACT, headers=OPS).json()["summary"]["total_pending"] == 0
    assert api.get(f"{OPS_ROOT}/workers/{W4}/schedule-impact", headers=OPS).json()["summary"]["total_pending"] == 0
    # The former assignee can no longer accept it by either route.
    assert _refused(api.post(f"/api/v1/worker/jobs/{JOB}/accept", headers=TOKEN), 403)
    assert _refused(api.post(f"/api/v1/worker/offers/{OFFER}/accept", headers=TOKEN))

    # Existing dispatch, explicitly: W3 is `previously_offered` (Module 29); W4 can be offered it.
    again = api.post(f"/api/v1/dev/dispatch/jobs/{JOB}/offer", headers=OPS,
                     json={"worker_id": W3, "valid_for_minutes": 60})
    assert "previously_offered" in _refused(again)["details"]["exclusion_reasons"]
    _weekly(api, W4, [_block("09:00", "21:00")])
    offered = api.post(f"/api/v1/dev/dispatch/jobs/{JOB}/offer", headers=OPS,
                       json={"worker_id": W4, "valid_for_minutes": 60})
    assert offered.status_code == 200, offered.text
    assert _row(seeded_database, Job, JOB).status == "offered"


def test_repeated_unassignment_is_refused_without_a_duplicate_event(api: TestClient,
                                                                     seeded_database: Database) -> None:
    _preassigned(seeded_database, 18)
    assert _act(api).status_code == 200
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": "ready_for_dispatch"}
    assert _snapshot(seeded_database) == before
    assert [e[0] for e in _events(seeded_database)] == ["offer_rejected", "dispatch_reopened"]


# --- Access & identification --------------------------------------------------------------------


@pytest.mark.parametrize("headers, status", [
    (TOKEN, 403),                                  # the worker themselves
    (bearer(f"dev:{W4}:employee"), 403),
    (bearer(f"dev-customer:{JOB}"), 403),
    (bearer("dev-quality:qr-1"), 403),
    ({}, 401),
    (bearer("not-a-token"), 401),
])
def test_only_operations_can_unassign(api: TestClient, seeded_database: Database, headers: dict[str, str],
                                      status: int) -> None:
    _preassigned(seeded_database, 18)
    before = _snapshot(seeded_database)
    _refused(_act(api, headers=headers), status)
    assert _snapshot(seeded_database) == before


def test_unknown_worker_or_job(api: TestClient, seeded_database: Database) -> None:
    _preassigned(seeded_database, 18)
    before = _snapshot(seeded_database)
    assert _refused(_act(api, path=f"{OPS_ROOT}/workers/w-nope/schedule-impact/actions"), 404)["code"] == "not_found"
    assert _refused(_act(api, body={"job_id": "job-nope", "action": "unassign_worker"}), 404)["message"] == (
        "Job not found.")
    assert _snapshot(seeded_database) == before


@pytest.mark.parametrize("body", [
    {"job_id": JOB, "action": "unassign"},
    {"job_id": JOB, "action": "reassign_worker"},
    {"job_id": JOB, "action": "unassign_worker", "replacement_worker_id": W4},  # no replacement
    {"job_id": JOB, "action": "unassign_worker", "schedule_coverage": "scheduled_off"},  # no client status
])
def test_invalid_requests_are_422(api: TestClient, seeded_database: Database, body: dict[str, Any]) -> None:
    _preassigned(seeded_database, 18)
    before = _snapshot(seeded_database)
    assert _refused(_act(api, body=body), 422)["code"] == "validation"
    assert _snapshot(seeded_database) == before


def test_job_assigned_to_another_worker_is_refused(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, JOB, 18, assigned=W4)
    _offer(seeded_database, OFFER, JOB, worker_id=W4)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": "offered"}
    assert _snapshot(seeded_database) == before
    assert _row(seeded_database, Job, JOB).assigned_worker_id == W4


# --- Work type: pre-assigned only -----------------------------------------------------------------


def test_dispatched_offer_is_the_wrong_work_type(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, JOB, 18, assigned=None)
    _offer(seeded_database, OFFER, JOB)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"work_type": "dispatched", "current_status": "offered"}
    assert _snapshot(seeded_database) == before


# ASSIGNED pre-assigned jobs, and OFFERED ones without a live offer (none,
# closed, or due), were refused here as architectural gaps; Module 43
# releases them through the shared release operation. Their behaviour is
# tested in tests/test_preassigned_release_state.py.


@pytest.mark.parametrize("status", ["accepted", "en_route", "arrived", "scope_confirmed", "in_progress",
                                    "quality_review", "re_clean_required", "completed"])
def test_work_past_acceptance_cannot_be_unassigned(api: TestClient, seeded_database: Database,
                                                   status: str) -> None:
    _job(seeded_database, JOB, 18, status=status)
    _offer(seeded_database, OFFER, JOB, status="accepted")
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": status}
    assert _snapshot(seeded_database) == before
    assert _row(seeded_database, Job, JOB).assigned_worker_id == W3


def test_accepted_after_the_report_cannot_be_unassigned(api: TestClient, seeded_database: Database) -> None:
    """Stale report: uncovered when read; the worker accepted after a
    temporary schedule restore; the schedule narrowed again."""
    _preassigned(seeded_database, 14)
    _weekly(api, W3, [_block("09:00", "13:00")])
    [item] = api.get(IMPACT, headers=OPS).json()["items"]
    assert (item["work_type"], item["schedule_coverage"]) == ("pre_assigned", "scheduled_off")
    _weekly(api, W3, [_block("09:00", "17:00")])
    assert api.post(f"/api/v1/worker/jobs/{JOB}/accept", headers=TOKEN).status_code == 200
    _weekly(api, W3, [_block("09:00", "13:00")])
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": "accepted"}
    assert _snapshot(seeded_database) == before


# --- Schedule revalidation ----------------------------------------------------------------------


def test_covered_work_is_not_unassigned(api: TestClient, seeded_database: Database) -> None:
    _preassigned(seeded_database, 10)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"schedule_coverage": "covered"}
    assert _snapshot(seeded_database) == before


def test_schedule_is_re_evaluated_not_the_report(api: TestClient, seeded_database: Database) -> None:
    _preassigned(seeded_database, 14)
    _weekly(api, W3, [_block("09:00", "13:00")])
    assert api.get(IMPACT, headers=OPS).json()["summary"]["scheduled_off"] == 1   # what operations saw
    _weekly(api, W3, [_block("09:00", "17:00")])                                  # fixed meanwhile
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"schedule_coverage": "covered"}
    assert _snapshot(seeded_database) == before
    assert api.post(f"/api/v1/worker/jobs/{JOB}/accept", headers=TOKEN).status_code == 200

    # And the other way: covered when reported, uncovered now -> succeeds.
    _job(seeded_database, "job-q", 14)
    _offer(seeded_database, "offer-q", "job-q")
    assert api.get(IMPACT, headers=OPS).json()["items"][-1]["schedule_coverage"] == "covered"
    _weekly(api, W3, [_block("09:00", "15:00")])
    response = _act(api, body={"job_id": "job-q", "action": "unassign_worker"})
    assert response.status_code == 200, response.text
    assert response.json()["schedule_coverage"] == "schedule_insufficient"


def test_day_off_exception_counts(api: TestClient, seeded_database: Database) -> None:
    _preassigned(seeded_database, 10)
    _exception(api, {"exception_type": "day_off", "reason": "Leave", "blocks": []})
    response = _act(api)
    assert response.status_code == 200, response.text
    assert response.json()["schedule_coverage"] == "scheduled_off"


def test_working_override_counts(api: TestClient, seeded_database: Database) -> None:
    _preassigned(seeded_database, 18)  # outside the weekly block
    _exception(api, {"exception_type": "working_override", "reason": None,
                     "blocks": [{"start_time": "18:00", "end_time": "21:00"}]})
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"schedule_coverage": "covered"}
    assert _snapshot(seeded_database) == before


# --- Concurrency (a change between validation and the writes) -------------------------------------


def _race(monkeypatch: pytest.MonkeyPatch, seeded_database: Database, *rows: Any) -> None:
    """Commits `rows` from another session right after the action has
    validated everything (as the schedule is read), before it writes."""
    original = actions.schedule_exclusion

    def concurrent(db: Any, job: Any, worker_id: str) -> Any:
        reason = original(db, job, worker_id)
        _write(seeded_database, *rows)
        return reason

    monkeypatch.setattr(actions, "schedule_exclusion", concurrent)


def _offer_row(status: str) -> JobOffer:
    return JobOffer(id=OFFER, job_id=JOB, worker_id=W3, offered_at=NOW - timedelta(minutes=5),
                    expires_at=NOW + timedelta(days=1), status=status, priority="normal",
                    response_at=NOW if status != "pending" else None,
                    rejection_reason="scheduled_off" if status == "rejected" else None)


def _job_row(status: str, assigned: str | None) -> Job:
    return Job(id=JOB, assigned_worker_id=assigned, customer_name="C", service_category="Cleaning",
               package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
               scheduled_at=MON.replace(hour=18).astimezone(UTC), estimated_duration_minutes=120,
               priority="normal", status=status)


@pytest.mark.parametrize("label, rows", [
    ("worker accepted the offer", (_job_row("accepted", W3), _offer_row("accepted"))),
    ("worker accepted the job directly", (_job_row("accepted", W3),)),
    ("assignment moved to another worker", (_job_row("offered", W4),)),
    ("another request released it", (_job_row("ready_for_dispatch", None), _offer_row("rejected"))),
])
def test_a_concurrent_change_is_a_conflict_with_no_partial_write(
        api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch, label: str,
        rows: tuple[Any, ...]) -> None:
    _preassigned(seeded_database, 18)
    _race(monkeypatch, seeded_database, *rows)
    _refused(_act(api))
    # Only the concurrent write landed: no rejection, no unassignment, no event from the action.
    assert _events(seeded_database) == []
    job = _row(seeded_database, Job, JOB)
    expected = rows[0]
    assert (job.status, job.assigned_worker_id) == (expected.status, expected.assigned_worker_id)
    if len(rows) == 1:
        assert _row(seeded_database, JobOffer, OFFER).status == "pending"


# --- Existing behaviour unchanged -----------------------------------------------------------------


def test_reject_offer_still_refuses_preassigned_work(api: TestClient, seeded_database: Database) -> None:
    _preassigned(seeded_database, 18)
    before = _snapshot(seeded_database)
    assert _refused(_act(api, body=REJECT))["details"] == {"work_type": "pre_assigned", "current_status": "offered"}
    assert _snapshot(seeded_database) == before


def test_reject_offer_on_dispatched_work_is_unchanged(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, JOB, 18, assigned=None)
    _offer(seeded_database, OFFER, JOB)
    response = _act(api, body=REJECT)
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "offer_rejected"
    assert _events(seeded_database) == [
        ("offer_rejected", None, None, "system", None,
         {"offer_id": OFFER, "reason": "scheduled_off", "requested_by": "ops-1"}),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
         {"offer_id": OFFER, "worker_id": W3, "reason": "offer_rejected"}),
    ]


def test_impact_report_stays_read_only(api: TestClient, seeded_database: Database) -> None:
    _preassigned(seeded_database, 18)
    before = _snapshot(seeded_database)
    [item] = api.get(IMPACT, headers=OPS).json()["items"]
    assert (item["work_type"], item["offer_id"], item["schedule_coverage"]) == ("pre_assigned", OFFER,
                                                                                 "scheduled_off")
    assert _snapshot(seeded_database) == before
    assert _act(api).status_code == 200
    after = _snapshot(seeded_database)
    assert api.get(IMPACT, headers=OPS).json()["summary"]["total_pending"] == 0
    assert _snapshot(seeded_database) == after


def test_schedule_conflict_alone_changes_nothing(api: TestClient, seeded_database: Database) -> None:
    """No automatic unassignment, rejection or dispatch: the uncovered
    pre-assigned job stays assigned until operations act."""
    _preassigned(seeded_database, 14)
    _weekly(api, W3, [_block("09:00", "13:00")])
    api.get(IMPACT, headers=OPS)
    job = _row(seeded_database, Job, JOB)
    assert (job.status, job.assigned_worker_id) == ("offered", W3)
    assert _row(seeded_database, JobOffer, OFFER).status == "pending"
    assert _events(seeded_database) == []
