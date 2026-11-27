"""Module 40: `GET /dev/operations/workers/{id}/schedule-impact` reports
how the worker's CURRENT schedule covers their pending work — pre-assigned
jobs awaiting acceptance and live pending (dispatched) offers — with the
existing `scheduled_off` / `schedule_insufficient` reasons. Read only:
nothing is changed, expired or recorded.

Weekly schedule used here (w-3003): Monday 09:00-17:00 IST. Test jobs are
on Monday 2030-01-07 (IST)."""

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
from app.schedule.models import WorkerScheduleEntry, WorkerScheduleException, WorkerScheduleExceptionBlock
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
IMPACT = f"{OPS_ROOT}/workers/{W3}/schedule-impact"
EMPTY = {"total_pending": 0, "covered": 0, "scheduled_off": 0, "schedule_insufficient": 0}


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


def _job(db: Database, job_id: str, hour: int, minutes: int = 120, status: str = "assigned",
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


def _dispatched(db: Database, job_id: str, hour: int, minutes: int = 120, worker_id: str = W3) -> None:
    """An unassigned OFFERED job with a live pending offer (as dispatch leaves it)."""
    _job(db, job_id, hour, minutes, status="offered", assigned=None)
    _offer(db, f"offer-{job_id}", job_id, worker_id)


def _impact(api: TestClient) -> dict[str, Any]:
    response = api.get(IMPACT, headers=OPS)
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


def _coverage(api: TestClient) -> dict[str, str]:
    return {i["job_id"]: i["schedule_coverage"] for i in _impact(api)["items"]}


def _snapshot(db: Database) -> tuple[Any, ...]:
    """Every row Module 40 must never touch."""
    with db.session_factory() as session:
        def rows(model: Any, *cols: str) -> list[tuple[Any, ...]]:
            return sorted(tuple(getattr(r, c) for c in cols) for r in session.scalars(select(model)))

        return (rows(Job, "id", "status", "assigned_worker_id", "updated_at"),
                rows(JobOffer, "id", "status", "response_at", "rejection_reason", "updated_at"),
                rows(JobEvent, "id"),
                rows(WorkerScheduleEntry, "id", "active", "updated_at"),
                rows(WorkerScheduleException, "id", "active", "updated_at"),
                rows(WorkerScheduleExceptionBlock, "id"),
                rows(WorkerAvailability, "worker_id", "status"),
                rows(WorkerCapacity, "worker_id", "max_capacity"))


# --- Result ---------------------------------------------------------------------------------


def test_no_pending_work_is_an_empty_report(api: TestClient) -> None:
    body = _impact(api)
    assert (body["worker_id"], body["workforce_type"], body["worker_active"]) == (W3, "employee", True)
    assert body["evaluated_at"] == NOW.isoformat()
    assert (body["items"], body["summary"]) == ([], EMPTY)


@pytest.mark.parametrize("hour, minutes, expected", [
    (10, 120, "covered"),                  # 10:00-12:00
    (15, 120, "covered"),                  # ends exactly on the block end (end exclusive)
    (18, 120, "scheduled_off"),            # 18:00-20:00
    (8, 120, "scheduled_off"),             # starts before the block
    (16, 120, "schedule_insufficient"),    # 16:00-18:00
])
def test_pre_assigned_job_coverage(api: TestClient, seeded_database: Database, hour: int, minutes: int,
                                   expected: str) -> None:
    _job(seeded_database, "job-pre", hour, minutes)
    [item] = _impact(api)["items"]
    assert item == {
        "work_type": "pre_assigned", "job_id": "job-pre", "job_status": "assigned", "offer_id": None,
        "offer_expires_at": None, "scheduled_at": MON.replace(hour=hour).astimezone(UTC).isoformat(),
        "estimated_duration_minutes": minutes, "schedule_coverage": expected,
        "exclusion_reasons": [] if expected == "covered" else [expected],
    }


@pytest.mark.parametrize("hour, expected", [
    (10, "covered"), (18, "scheduled_off"), (16, "schedule_insufficient"),
])
def test_pending_dispatched_offer_coverage(api: TestClient, seeded_database: Database, hour: int,
                                           expected: str) -> None:
    _dispatched(seeded_database, "job-d", hour)
    [item] = _impact(api)["items"]
    assert (item["work_type"], item["job_id"], item["job_status"], item["offer_id"]) == (
        "dispatched", "job-d", "offered", "offer-job-d")
    assert item["offer_expires_at"] == (NOW + timedelta(days=1)).isoformat()
    assert (item["schedule_coverage"], item["exclusion_reasons"]) == (
        expected, [] if expected == "covered" else [expected])


def test_pre_assigned_and_dispatched_use_the_same_rule(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, "job-pre", 16)
    _dispatched(seeded_database, "job-d", 16)
    assert _coverage(api) == {"job-pre": "schedule_insufficient", "job-d": "schedule_insufficient"}


def test_day_off_exception_is_respected(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, "job-pre", 10)
    _dispatched(seeded_database, "job-d", 11, 60)
    _exception(api, {"exception_type": "day_off", "reason": "Leave", "blocks": []})
    assert _coverage(api) == {"job-pre": "scheduled_off", "job-d": "scheduled_off"}


def test_working_override_is_respected(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, "job-pre", 18)      # outside the weekly block
    _dispatched(seeded_database, "job-d", 10)  # inside the weekly block
    _exception(api, {"exception_type": "working_override", "reason": None,
                     "blocks": [{"start_time": "18:00", "end_time": "21:00"}]})
    assert _coverage(api) == {"job-pre": "covered", "job-d": "scheduled_off"}


def test_multiple_items_are_counted_and_ordered(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, "job-a", 10)                     # covered
    _job(seeded_database, "job-b", 16, status="offered")   # insufficient (pre-assigned OFFERED)
    _dispatched(seeded_database, "job-c", 18)              # off
    _dispatched(seeded_database, "job-d", 9, 60)           # covered
    _job(seeded_database, "job-e", 20)                     # off
    body = _impact(api)
    assert [i["job_id"] for i in body["items"]] == ["job-d", "job-a", "job-b", "job-c", "job-e"]  # by start
    assert body["summary"] == {"total_pending": 5, "covered": 2, "scheduled_off": 2, "schedule_insufficient": 1}


# --- What counts as pending work -------------------------------------------------------------


@pytest.mark.parametrize("status", [
    "accepted", "en_route", "arrived", "scope_confirmed", "in_progress", "checklist_completed",
    "evidence_submitted", "customer_confirmation", "quality_review", "re_clean_required", "quality_passed",
    "completed",
])
def test_accepted_and_later_work_is_excluded(api: TestClient, seeded_database: Database, status: str) -> None:
    _job(seeded_database, "job-x", 18, status=status)  # would be scheduled_off if it counted
    assert _impact(api)["summary"] == EMPTY


@pytest.mark.parametrize("status", ["requested", "validated", "ready_for_dispatch"])
def test_work_not_yet_offered_is_excluded(api: TestClient, seeded_database: Database, status: str) -> None:
    _job(seeded_database, "job-x", 10, status=status)
    assert _impact(api)["summary"] == EMPTY


@pytest.mark.parametrize("offer_status", ["accepted", "rejected", "expired", "cancelled"])
def test_closed_offers_are_excluded(api: TestClient, seeded_database: Database, offer_status: str) -> None:
    _job(seeded_database, "job-x", 10, status="offered", assigned=None)
    _offer(seeded_database, "offer-x", "job-x", status=offer_status)
    assert _impact(api)["summary"] == EMPTY


def test_offer_whose_job_moved_on_is_excluded(api: TestClient, seeded_database: Database) -> None:
    """A PENDING offer whose job can no longer be accepted (accept_offer would 409)."""
    _job(seeded_database, "job-x", 10, status="ready_for_dispatch", assigned=None)
    _offer(seeded_database, "offer-x", "job-x")
    assert _impact(api)["summary"] == EMPTY


def test_offer_for_a_job_assigned_to_someone_else_is_excluded(api: TestClient,
                                                              seeded_database: Database) -> None:
    _job(seeded_database, "job-x", 10, status="offered", assigned=W4)
    _offer(seeded_database, "offer-x", "job-x", worker_id=W3)
    assert _impact(api)["summary"] == EMPTY


def test_other_workers_pending_work_is_not_reported(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, "job-w4", 10, assigned=W4)
    _dispatched(seeded_database, "job-d4", 11, 60, worker_id=W4)
    assert _impact(api)["summary"] == EMPTY
    assert api.get(f"{OPS_ROOT}/workers/{W4}/schedule-impact", headers=OPS).json()["summary"]["total_pending"] == 2


def test_pre_assigned_job_with_its_offer_is_one_item(api: TestClient, seeded_database: Database) -> None:
    """Module 22: the offer and the job are one acceptance decision."""
    _job(seeded_database, "job-pre", 10, status="offered")
    _offer(seeded_database, "offer-pre", "job-pre")
    body = _impact(api)
    [item] = body["items"]
    assert (item["work_type"], item["job_id"], item["offer_id"]) == ("pre_assigned", "job-pre", "offer-pre")
    assert body["summary"]["total_pending"] == 1


def test_expired_offer_is_left_out_without_being_expired(api: TestClient, seeded_database: Database) -> None:
    """Past `expires_at` but still stored PENDING: not reported, and NOT
    expired here (no lazy-expiry write, no job reopened, no event)."""
    _job(seeded_database, "job-x", 10, status="offered", assigned=None)
    _offer(seeded_database, "offer-x", "job-x", expires_at=NOW)  # expires exactly now
    before = _snapshot(seeded_database)
    assert _impact(api)["summary"] == EMPTY
    assert _snapshot(seeded_database) == before
    with seeded_database.session_factory() as session:
        assert session.get(JobOffer, "offer-x").status == "pending"  # type: ignore[union-attr]
        assert session.get(Job, "job-x").status == "offered"  # type: ignore[union-attr]


def test_pre_assigned_job_stays_pending_when_its_offer_expired(api: TestClient,
                                                                seeded_database: Database) -> None:
    """The direct accept route still accepts it, so it is still pending work."""
    _job(seeded_database, "job-pre", 10, status="offered")
    _offer(seeded_database, "offer-pre", "job-pre", expires_at=NOW - timedelta(minutes=1))
    [item] = _impact(api)["items"]
    assert (item["job_id"], item["offer_id"], item["schedule_coverage"]) == ("job-pre", None, "covered")


# --- Read only ---------------------------------------------------------------------------------


def test_reconciliation_writes_nothing(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, "job-a", 10)
    _job(seeded_database, "job-b", 18, status="offered")
    _offer(seeded_database, "offer-b", "job-b")
    _dispatched(seeded_database, "job-c", 16)
    _job(seeded_database, "job-done", 18, status="completed")
    _exception(api, {"exception_type": "working_override", "reason": None,
                     "blocks": [{"start_time": "09:00", "end_time": "12:00"}]})
    before = _snapshot(seeded_database)
    for _ in range(3):
        assert _impact(api)["summary"]["total_pending"] == 3
    assert _snapshot(seeded_database) == before  # jobs, offers, assignments, events, schedules, readiness


def test_seeded_lazy_expiry_paths_are_not_triggered(api: TestClient, seeded_database: Database) -> None:
    """The seed's offers are past expiry at NOW (2030); the report on their
    worker must not expire them (the worker's own offer list would)."""
    before = _snapshot(seeded_database)
    assert api.get(f"{OPS_ROOT}/workers/w-1001/schedule-impact", headers=OPS).status_code == 200
    assert _snapshot(seeded_database) == before


# --- Access --------------------------------------------------------------------------------------


@pytest.mark.parametrize("headers, status", [
    (TOKEN, 403),                                   # the worker themselves
    (bearer(f"dev:{W4}:employee"), 403),            # another worker
    (bearer("dev-customer:job-pre"), 403),
    (bearer("dev-quality:qr-1"), 403),
    ({}, 401),
])
def test_only_operations_can_read_it(api: TestClient, seeded_database: Database, headers: dict[str, str],
                                     status: int) -> None:
    _job(seeded_database, "job-pre", 18)
    response = api.get(IMPACT, headers=headers)
    assert response.status_code == status, response.text
    assert "items" not in response.json()


def test_unknown_worker_is_404(api: TestClient) -> None:
    response = api.get(f"{OPS_ROOT}/workers/w-nope/schedule-impact", headers=OPS)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


# --- Current schedule authority ------------------------------------------------------------------


def test_report_follows_schedule_changes_and_restores(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, "job-pre", 14)     # 14:00-16:00
    _dispatched(seeded_database, "job-d", 12)  # 12:00-14:00
    assert _coverage(api) == {"job-d": "covered", "job-pre": "covered"}
    _weekly(api, W3, [_block("09:00", "13:00")])
    assert _coverage(api) == {"job-d": "schedule_insufficient", "job-pre": "scheduled_off"}
    _weekly(api, W3, [_block("09:00", "17:00")])
    assert _coverage(api) == {"job-d": "covered", "job-pre": "covered"}


def test_report_matches_acceptance_and_does_not_decide_it(api: TestClient, seeded_database: Database) -> None:
    """The report and Modules 38/39 acceptance agree; the report itself
    changes nothing, so acceptance still decides on the current schedule."""
    _job(seeded_database, "job-pre", 16)
    _dispatched(seeded_database, "job-d", 16)
    assert _coverage(api) == {"job-pre": "schedule_insufficient", "job-d": "schedule_insufficient"}

    refused = api.post("/api/v1/worker/jobs/job-pre/accept", headers=TOKEN)
    assert refused.status_code == 409
    assert refused.json()["error"]["details"] == {"exclusion_reasons": ["schedule_insufficient"]}
    refused = api.post("/api/v1/worker/offers/offer-job-d/accept", headers=TOKEN)
    assert refused.status_code == 409
    assert refused.json()["error"]["details"] == {"exclusion_reasons": ["schedule_insufficient"]}

    _weekly(api, W3, [_block("09:00", "19:00")])
    assert _coverage(api) == {"job-pre": "covered", "job-d": "covered"}
    assert api.post("/api/v1/worker/jobs/job-pre/accept", headers=TOKEN).status_code == 200
    assert api.post("/api/v1/worker/offers/offer-job-d/accept", headers=TOKEN).status_code == 200
    assert _impact(api)["summary"] == EMPTY  # accepted work is no longer pending

    _weekly(api, W3, [_block("09:00", "10:00")])  # no retroactive effect on accepted work
    assert _impact(api)["summary"] == EMPTY
    with seeded_database.session_factory() as session:
        assert {j.id: j.status for j in session.scalars(select(Job).where(Job.id.in_(["job-pre", "job-d"])))} == {
            "job-pre": "accepted", "job-d": "accepted"}


def test_covered_report_does_not_bypass_acceptance(api: TestClient, seeded_database: Database) -> None:
    """A COVERED report is not an approval: if the schedule changes after
    the report, acceptance refuses on the schedule as it then is."""
    _job(seeded_database, "job-pre", 10)
    assert _coverage(api) == {"job-pre": "covered"}
    _exception(api, {"exception_type": "day_off", "reason": None, "blocks": []})
    refused = api.post("/api/v1/worker/jobs/job-pre/accept", headers=TOKEN)
    assert refused.status_code == 409
    assert refused.json()["error"]["details"] == {"exclusion_reasons": ["scheduled_off"]}
