"""Module 41: `POST /dev/operations/workers/{id}/schedule-impact/actions`
— one explicit operations action, re-validated against current state and
the CURRENT schedule. Supported: `reject_offer` for a dispatched offer the
schedule no longer covers, through the existing rejection (offer REJECTED,
one `offer_rejected` event, job reopened for dispatch). Nothing is offered
to anyone; a refused action writes nothing.

Weekly schedule (w-3003, w-4004): Monday 09:00-17:00 IST. Jobs are on
Monday 2030-01-07 (IST)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.core.errors import ApiError
from app.db.session import Database
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import SYSTEM, JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.offers.service import record_rejection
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
JOB, OFFER = "job-d", "offer-job-d"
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
         assigned: str | None = None) -> None:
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


def _dispatched(db: Database, hour: int, minutes: int = 120) -> None:
    """An unassigned OFFERED job with W3's live pending offer."""
    _job(db, JOB, hour, minutes)
    _offer(db, OFFER, JOB)


def _act(api: TestClient, body: dict[str, Any] = REJECT, headers: dict[str, str] = OPS,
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
                rows(WorkerScheduleException, "id", "active", "updated_at"))


def _events(db: Database, job_id: str = JOB) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        return [(e.event_type, e.from_status, e.to_status, e.actor_type, e.actor_id, e.details)
                for e in session.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]


def _row(db: Database, model: Any, key: str) -> Any:
    with db.session_factory() as session:
        return session.get(model, key)


# --- The supported action --------------------------------------------------------------------


@pytest.mark.parametrize("hour, reason", [(18, "scheduled_off"), (16, "schedule_insufficient")])
def test_operations_rejects_an_uncovered_dispatched_offer(api: TestClient, seeded_database: Database,
                                                          hour: int, reason: str) -> None:
    _dispatched(seeded_database, hour)
    response = _act(api)
    assert response.status_code == 200, response.text
    body = response.json()
    assert {k: body[k] for k in ("worker_id", "job_id", "action", "result", "schedule_coverage", "job_status",
                                 "job_assigned_worker_id")} == {
        "worker_id": W3, "job_id": JOB, "action": "reject_offer", "result": "offer_rejected",
        "schedule_coverage": reason, "job_status": "ready_for_dispatch", "job_assigned_worker_id": None}
    assert (body["offer"]["id"], body["offer"]["status"], body["offer"]["rejection_reason"],
            body["offer"]["response_at"]) == (OFFER, "rejected", reason, NOW.isoformat())

    offer, job = _row(seeded_database, JobOffer, OFFER), _row(seeded_database, Job, JOB)
    assert (offer.status, offer.rejection_reason) == ("rejected", reason)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    # Exactly the existing rejection's events, once each; the operator via `requested_by` (dispatch precedent).
    assert _events(seeded_database) == [
        ("offer_rejected", None, None, "system", None,
         {"offer_id": OFFER, "reason": reason, "requested_by": "ops-1"}),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
         {"offer_id": OFFER, "worker_id": W3, "reason": "offer_rejected"}),
    ]


def test_end_to_end_with_a_real_dispatch(api: TestClient, seeded_database: Database) -> None:
    """Dispatch -> schedule change -> Module 40 reports it -> operations
    rejects -> nobody is offered the job until dispatch is asked again."""
    _job(seeded_database, JOB, 14, status="ready_for_dispatch")
    created = api.post(f"/api/v1/dev/dispatch/jobs/{JOB}/offer", headers=OPS,
                       json={"worker_id": W3, "valid_for_minutes": 60})
    assert created.status_code == 200, created.text
    offer_id = created.json()["offer"]["id"]

    _weekly(api, W3, [_block("09:00", "13:00")])
    [item] = api.get(IMPACT, headers=OPS).json()["items"]
    assert (item["offer_id"], item["schedule_coverage"]) == (offer_id, "scheduled_off")

    assert _act(api).status_code == 200
    with seeded_database.session_factory() as session:
        offers = list(session.scalars(select(JobOffer).where(JobOffer.job_id == JOB)))
        assert [(o.id, o.status) for o in offers] == [(offer_id, "rejected")]  # no new offer, to anyone
    assert _row(seeded_database, Job, JOB).status == "ready_for_dispatch"
    assert api.get(f"{OPS_ROOT}/workers/{W4}/schedule-impact", headers=OPS).json()["summary"]["total_pending"] == 0

    # Re-dispatch is a separate, explicit call; W3 is now `previously_offered` (Module 29).
    again = api.post(f"/api/v1/dev/dispatch/jobs/{JOB}/offer", headers=OPS,
                     json={"worker_id": W3, "valid_for_minutes": 60})
    assert _refused(again)["details"]["exclusion_reasons"] == ["previously_offered", "scheduled_off"]
    assert api.post(f"/api/v1/dev/dispatch/jobs/{JOB}/offer", headers=OPS,
                    json={"worker_id": W4, "valid_for_minutes": 60}).status_code == 200


def test_a_repeated_action_is_refused_without_a_duplicate_event(api: TestClient,
                                                                 seeded_database: Database) -> None:
    _dispatched(seeded_database, 18)
    assert _act(api).status_code == 200
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"offer_status": "rejected"}
    assert _snapshot(seeded_database) == before
    assert [e[0] for e in _events(seeded_database)] == ["offer_rejected", "dispatch_reopened"]


def test_impact_report_after_the_action(api: TestClient, seeded_database: Database) -> None:
    _dispatched(seeded_database, 18)
    assert api.get(IMPACT, headers=OPS).json()["summary"]["scheduled_off"] == 1
    assert _act(api).status_code == 200
    before = _snapshot(seeded_database)
    assert api.get(IMPACT, headers=OPS).json()["summary"]["total_pending"] == 0
    assert _snapshot(seeded_database) == before  # Module 40 stays read only


# --- Access & identification --------------------------------------------------------------------


@pytest.mark.parametrize("headers, status", [
    (TOKEN, 403),                                  # the worker themselves
    (bearer(f"dev:{W4}:employee"), 403),
    (bearer(f"dev-customer:{JOB}"), 403),
    (bearer("dev-quality:qr-1"), 403),
    ({}, 401),
    (bearer("not-a-token"), 401),
])
def test_only_operations_can_act(api: TestClient, seeded_database: Database, headers: dict[str, str],
                                 status: int) -> None:
    _dispatched(seeded_database, 18)
    before = _snapshot(seeded_database)
    _refused(_act(api, headers=headers), status)
    assert _snapshot(seeded_database) == before


def test_unknown_worker_job_or_offer(api: TestClient, seeded_database: Database) -> None:
    _dispatched(seeded_database, 18)
    before = _snapshot(seeded_database)
    assert _refused(_act(api, path=f"{OPS_ROOT}/workers/w-nope/schedule-impact/actions"), 404)["code"] == "not_found"
    assert _refused(_act(api, body={"job_id": "job-nope", "action": "reject_offer"}), 404)["code"] == "not_found"
    # W4 exists but has no offer for this job.
    assert _refused(_act(api, path=f"{OPS_ROOT}/workers/{W4}/schedule-impact/actions"), 404)["message"] == (
        "Offer not found.")
    assert _snapshot(seeded_database) == before


@pytest.mark.parametrize("body", [
    {"job_id": JOB, "action": "cancel_job"},       # unsupported actions are not invented
    {"job_id": JOB, "action": "reassign"},
    {"job_id": JOB},
    {"action": "reject_offer"},
    {"job_id": JOB, "action": "reject_offer", "offer_id": OFFER},  # no redundant ids
])
def test_invalid_requests_are_422(api: TestClient, seeded_database: Database, body: dict[str, Any]) -> None:
    _dispatched(seeded_database, 18)
    before = _snapshot(seeded_database)
    assert _refused(_act(api, body=body), 422)["code"] == "validation"
    assert _snapshot(seeded_database) == before


# --- Current-state revalidation ---------------------------------------------------------------


@pytest.mark.parametrize("offer_status", ["accepted", "rejected", "expired", "cancelled"])
def test_a_closed_offer_cannot_be_acted_on(api: TestClient, seeded_database: Database, offer_status: str) -> None:
    _job(seeded_database, JOB, 18)
    _offer(seeded_database, OFFER, JOB, status=offer_status)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"offer_status": offer_status}
    assert _snapshot(seeded_database) == before


def test_a_due_offer_is_refused_as_expired_without_being_expired(api: TestClient,
                                                                 seeded_database: Database) -> None:
    _job(seeded_database, JOB, 18)
    _offer(seeded_database, OFFER, JOB, expires_at=NOW)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"offer_status": "expired"}
    assert _snapshot(seeded_database) == before  # no lazy-expiry write, no reopen event
    assert _row(seeded_database, JobOffer, OFFER).status == "pending"


def test_accepted_work_cannot_be_modified(api: TestClient, seeded_database: Database) -> None:
    """Stale report: uncovered when read; the worker accepted after a
    temporary schedule restore; the schedule narrowed again."""
    _dispatched(seeded_database, 14)
    _weekly(api, W3, [_block("09:00", "13:00")])
    assert api.get(IMPACT, headers=OPS).json()["items"][0]["schedule_coverage"] == "scheduled_off"
    _weekly(api, W3, [_block("09:00", "17:00")])
    assert api.post(f"/api/v1/worker/offers/{OFFER}/accept", headers=TOKEN).status_code == 200
    _weekly(api, W3, [_block("09:00", "13:00")])
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": "accepted"}
    assert _snapshot(seeded_database) == before


@pytest.mark.parametrize("status", ["en_route", "in_progress", "completed"])
def test_work_that_moved_forward_cannot_be_modified(api: TestClient, seeded_database: Database,
                                                    status: str) -> None:
    _job(seeded_database, JOB, 18, status=status, assigned=W3)
    _offer(seeded_database, OFFER, JOB, status="accepted")
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": status}
    assert _snapshot(seeded_database) == before


def test_job_assigned_to_another_worker_is_refused(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, JOB, 18, assigned=W4)
    _offer(seeded_database, OFFER, JOB)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": "offered"}
    assert _snapshot(seeded_database) == before


def test_pending_offer_on_a_job_that_moved_on_is_refused(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, JOB, 18, status="ready_for_dispatch")
    _offer(seeded_database, OFFER, JOB)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": "ready_for_dispatch"}
    assert _snapshot(seeded_database) == before


@pytest.mark.parametrize("status, with_offer", [("assigned", False), ("offered", True), ("offered", False)])
def test_pre_assigned_work_has_no_supported_action(api: TestClient, seeded_database: Database, status: str,
                                                   with_offer: bool) -> None:
    _job(seeded_database, JOB, 18, status=status, assigned=W3)  # uncovered, but pre-assigned
    if with_offer:
        _offer(seeded_database, OFFER, JOB)
    before = _snapshot(seeded_database)
    error = _refused(_act(api))
    assert error["details"] == {"work_type": "pre_assigned", "current_status": status}
    assert _snapshot(seeded_database) == before


def test_rejection_is_guarded_against_a_concurrent_change(api: TestClient, seeded_database: Database) -> None:
    """The shared write is a compare-and-set on PENDING: an offer accepted
    after validation is not overwritten and nothing is recorded."""
    _dispatched(seeded_database, 18)
    with seeded_database.session_factory() as session:
        offer = session.get(JobOffer, OFFER)
        assert offer is not None
        _write(seeded_database, JobOffer(id=OFFER, job_id=JOB, worker_id=W3, offered_at=offer.offered_at,
                                         expires_at=offer.expires_at, status="accepted", priority="normal",
                                         response_at=NOW))
        with pytest.raises(ApiError) as refused:
            record_rejection(session, offer, "scheduled_off", SYSTEM, NOW, metadata={"requested_by": "ops-1"})
        assert refused.value.status_code == 409
        session.rollback()
    assert _row(seeded_database, JobOffer, OFFER).status == "accepted"
    assert _events(seeded_database) == []


# --- Schedule revalidation ----------------------------------------------------------------------


def test_covered_work_is_not_acted_on(api: TestClient, seeded_database: Database) -> None:
    _dispatched(seeded_database, 10)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"schedule_coverage": "covered"}
    assert _snapshot(seeded_database) == before


def test_stale_report_cannot_drive_the_action(api: TestClient, seeded_database: Database) -> None:
    _dispatched(seeded_database, 14)
    _weekly(api, W3, [_block("09:00", "13:00")])
    assert api.get(IMPACT, headers=OPS).json()["summary"]["scheduled_off"] == 1  # what operations saw
    _weekly(api, W3, [_block("09:00", "17:00")])                                 # fixed meanwhile
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"schedule_coverage": "covered"}
    assert _snapshot(seeded_database) == before
    assert api.post(f"/api/v1/worker/offers/{OFFER}/accept", headers=TOKEN).status_code == 200


def test_day_off_exception_counts(api: TestClient, seeded_database: Database) -> None:
    _dispatched(seeded_database, 10)
    _exception(api, {"exception_type": "day_off", "reason": "Leave", "blocks": []})
    response = _act(api)
    assert response.status_code == 200, response.text
    assert response.json()["schedule_coverage"] == "scheduled_off"


def test_working_override_counts(api: TestClient, seeded_database: Database) -> None:
    _dispatched(seeded_database, 18)  # outside the weekly block
    _exception(api, {"exception_type": "working_override", "reason": None,
                     "blocks": [{"start_time": "18:00", "end_time": "21:00"}]})
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"schedule_coverage": "covered"}
    assert _snapshot(seeded_database) == before


# --- Existing behaviour unchanged -----------------------------------------------------------------


def test_worker_rejection_is_unchanged(api: TestClient, seeded_database: Database) -> None:
    _dispatched(seeded_database, 10)
    response = api.post(f"/api/v1/worker/offers/{OFFER}/reject", headers=TOKEN, json={"reason": "Too far"})
    assert response.status_code == 200, response.text
    assert _events(seeded_database) == [
        ("offer_rejected", None, None, "worker", W3, {"offer_id": OFFER, "reason": "Too far"}),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
         {"offer_id": OFFER, "worker_id": W3, "reason": "offer_rejected"}),
    ]


def test_schedule_conflict_alone_changes_nothing(api: TestClient, seeded_database: Database) -> None:
    """No automatic rejection, expiry, cancellation or reassignment: an
    uncovered offer stays PENDING until operations act."""
    _dispatched(seeded_database, 14)
    _weekly(api, W3, [_block("09:00", "13:00")])
    api.get(IMPACT, headers=OPS)
    assert _row(seeded_database, JobOffer, OFFER).status == "pending"
    assert _row(seeded_database, Job, JOB).status == "offered"
    assert _events(seeded_database) == []
