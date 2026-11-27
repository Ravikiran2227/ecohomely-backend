"""Module 25: dispatch foundation — candidates, exclusions, deterministic
ranking, and one offer for one selected worker."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch import service as dispatch_service
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.workers.models import Worker
from tests.conftest import EMPLOYEE, VENDOR, bearer, schedule_every_day

OPS = bearer("dev-operations:ops-1")
JOB = "job-1005"  # seeded: Cleaning, READY_FOR_DISPATCH, unassigned
PREVIEW = f"/api/v1/dev/dispatch/jobs/{JOB}/preview"
OFFER = f"/api/v1/dev/dispatch/jobs/{JOB}/offer"
NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _clock(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    schedule_every_day(seeded_database, "w-1001", "w-2002")


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


def _cleaner(db: Database, worker_id: str, *, workforce: str = "employee", active: bool = True) -> None:
    """A worker with an active Cleaning skill, an approved qualification and
    complete operational records (available, max capacity 3)."""
    _write(db, Worker(id=worker_id, workforce_type=workforce, name=worker_id, phone=f"p-{worker_id}",
                      service_category="Cleaning", active=active))
    _write(db, WorkerAvailability(worker_id=worker_id, status="available"),
           WorkerCapacity(worker_id=worker_id, max_capacity=3))
    _write(db,
           WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning", level="basic", status="active"),
           WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning", status="approved",
                               approved_at=NOW))
    schedule_every_day(db, worker_id)


def _candidates(api: TestClient, body: object = None) -> dict[str, dict[str, Any]]:
    response = api.post(PREVIEW, headers=OPS, json=body)
    assert response.status_code == 200, response.text
    return {c["worker_id"]: c for c in response.json()["candidates"]}


def _order(api: TestClient) -> list[str]:
    return [c["worker_id"] for c in api.post(PREVIEW, headers=OPS).json()["candidates"]]


def _count(db: Database, model: Any, *where: Any) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


def _job(db: Database, job_id: str = JOB) -> Job:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        return job


# --- Candidates -----------------------------------------------------------------


def test_candidate_discovery_keeps_each_concept_separate(api: TestClient) -> None:
    candidates = _candidates(api)
    vendor = candidates["w-1001"]
    assert vendor["rank"] == 1 and vendor["exclusion_reasons"] == []
    assert (vendor["eligibility_status"], vendor["training_status"]) == ("eligible", "approved")
    assert (vendor["availability_status"], vendor["is_available"]) == ("available", True)
    # job-1001 and job-1003 (assigned + pending offers, each counted once).
    assert (vendor["max_capacity"], vendor["current_workload"], vendor["has_capacity"]) == (3, 2, True)
    assert vendor["workforce_type"] == "vendor_worker"


def test_service_mismatch_is_excluded(api: TestClient) -> None:
    employee = _candidates(api)["w-2002"]  # Electrical / Plumbing only
    assert employee["eligibility_status"] == "not_eligible"
    assert employee["exclusion_reasons"] == ["not_eligible"]
    assert employee["rank"] == 2


def test_inactive_worker_is_excluded(api: TestClient, seeded_database: Database) -> None:
    _cleaner(seeded_database, "w-3003", active=False)
    candidate = _candidates(api)["w-3003"]
    assert candidate["exclusion_reasons"] == ["worker_inactive"]
    assert candidate["eligibility_status"] == "eligible"  # still reported separately


@pytest.mark.parametrize("status", ["unavailable", "on_break"])
def test_unavailable_worker_is_excluded(api: TestClient, seeded_database: Database, status: str) -> None:
    _write(seeded_database, WorkerAvailability(worker_id="w-1001", status=status))
    vendor = _candidates(api)["w-1001"]
    assert (vendor["availability_status"], vendor["exclusion_reasons"]) == (status, ["unavailable"])


def test_no_capacity_is_excluded(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerCapacity(worker_id="w-1001", max_capacity=2))
    vendor = _candidates(api)["w-1001"]
    assert (vendor["current_workload"], vendor["has_capacity"]) == (2, False)
    assert vendor["exclusion_reasons"] == ["at_capacity"]


def test_inactive_skill_is_excluded(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerSkill(id="skill-w-1001-cleaning", worker_id="w-1001", service_id="cleaning",
                                        level="intermediate", status="inactive"))
    assert _candidates(api)["w-1001"]["exclusion_reasons"] == ["skill_inactive"]


def test_missing_qualification_is_excluded(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.execute(delete(WorkerQualification).where(WorkerQualification.worker_id == "w-1001",
                                                          WorkerQualification.service_id == "cleaning"))
    vendor = _candidates(api)["w-1001"]
    assert (vendor["eligibility_status"], vendor["training_status"]) == ("training_required", None)
    assert vendor["exclusion_reasons"] == ["training_required"]


@pytest.mark.parametrize("status", ["not_started", "in_progress", "completed", "assessment_required",
                                    "retraining_required"])
def test_qualification_not_approved_is_excluded(api: TestClient, seeded_database: Database, status: str) -> None:
    _write(seeded_database, WorkerQualification(id="qual-w-1001-cleaning", worker_id="w-1001",
                                                service_id="cleaning", status=status, approved_at=None))
    vendor = _candidates(api)["w-1001"]
    assert (vendor["training_status"], vendor["exclusion_reasons"]) == (status, ["training_required"])


def test_every_exclusion_reason_is_reported(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerAvailability(worker_id="w-2002", status="unavailable"),
           WorkerCapacity(worker_id="w-2002", max_capacity=1))
    assert _candidates(api, {"workforce_type": "vendor_worker"})["w-2002"]["exclusion_reasons"] == [
        "workforce_type_not_requested", "not_eligible", "unavailable", "at_capacity",
    ]


def test_expired_pending_offers_do_not_count_as_workload(api: TestClient, seeded_database: Database) -> None:
    _cleaner(seeded_database, "w-3003")
    _write(seeded_database, JobOffer(id="o-old", job_id="job-1004", worker_id="w-3003",
                                     offered_at=NOW - timedelta(hours=3), expires_at=NOW - timedelta(hours=1),
                                     status="pending", priority="low"))
    assert _candidates(api)["w-3003"]["current_workload"] == 0


# --- Ranking ---------------------------------------------------------------------


def test_lower_workload_ranks_first(api: TestClient, seeded_database: Database) -> None:
    _cleaner(seeded_database, "w-0001")  # sorts before w-1001 by id, but busier
    _cleaner(seeded_database, "w-3003")
    _write(seeded_database, Job(id="job-busy", assigned_worker_id="w-0001", customer_name="C",
                                service_category="Cleaning", package_name="P", address="A", area="B",
                                latitude=0.0, longitude=0.0, scheduled_at=NOW, estimated_duration_minutes=60,
                                priority="normal", status="in_progress"))
    candidates = _candidates(api)
    assert [w for w, _ in sorted(candidates.items(), key=lambda kv: kv[1]["rank"])] == [
        "w-3003", "w-0001", "w-1001", "w-2002"]
    assert [candidates[w]["current_workload"] for w in ("w-3003", "w-0001", "w-1001")] == [0, 1, 2]


def test_ties_break_on_worker_id_deterministically(api: TestClient, seeded_database: Database) -> None:
    for worker_id in ("w-4004", "w-3003"):  # inserted out of order
        _cleaner(seeded_database, worker_id)
    first = _order(api)
    assert first[:2] == ["w-3003", "w-4004"]
    assert all(_order(api) == first for _ in range(3))


def test_excluded_workers_rank_after_dispatchable_ones(api: TestClient, seeded_database: Database) -> None:
    _cleaner(seeded_database, "w-0000", active=False)
    order = _order(api)
    assert order.index("w-1001") < order.index("w-0000")


def test_ranking_is_replaceable(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session:
        reverse = dispatch_service.DispatchService(session, NOW, ranker=lambda cs: sorted(
            cs, key=lambda c: c.worker_id, reverse=True))
        _, ranked = reverse.preview(JOB)
    assert [c.worker_id for c in ranked] == ["w-2002", "w-1001"]
    assert [c.rank for c in ranked] == [1, 2]


# --- Preview has no side effects ------------------------------------------------


def test_preview_does_not_mutate_state(api: TestClient, seeded_database: Database) -> None:
    before = _job(seeded_database)
    offers, events = _count(seeded_database, JobOffer), _count(seeded_database, JobEvent)
    for _ in range(2):
        api.post(PREVIEW, headers=OPS)
    after = _job(seeded_database)
    assert (after.status, after.assigned_worker_id, after.updated_at) == (
        before.status, before.assigned_worker_id, before.updated_at)
    assert (_count(seeded_database, JobOffer), _count(seeded_database, JobEvent)) == (offers, events)


# --- Offer -----------------------------------------------------------------------


def test_top_candidate_receives_exactly_one_offer(api: TestClient, seeded_database: Database) -> None:
    jobs_before = _count(seeded_database, Job)
    response = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["candidate"]["worker_id"] == "w-1001"
    assert data["job"]["id"] == JOB and data["job"]["status"] == "offered"
    assert data["job"]["assigned_worker_id"] is None  # assigned only when the worker accepts
    offer = data["offer"]
    assert (offer["job_id"], offer["worker_id"], offer["status"], offer["priority"]) == (
        JOB, "w-1001", "pending", "normal")
    assert datetime.fromisoformat(offer["expires_at"]) - datetime.fromisoformat(offer["offered_at"]) == timedelta(
        minutes=30)

    assert _count(seeded_database, JobOffer, JobOffer.job_id == JOB) == 1
    assert _count(seeded_database, Job) == jobs_before  # no duplicate job
    with seeded_database.session_factory() as session:
        [event] = session.scalars(select(JobEvent).where(JobEvent.job_id == JOB)).all()
    assert (event.event_type, event.from_status, event.to_status, event.actor_type) == (
        "offered", "ready_for_dispatch", "offered", "system")
    assert event.details == {"offer_id": offer["id"], "worker_id": "w-1001", "requested_by": "ops-1"}

    # The worker sees it through the existing Module 22 offers API.
    mine = api.get("/api/v1/worker/offers?status=pending", headers=VENDOR).json()["items"]
    assert offer["id"] in {o["id"] for o in mine}


def test_offered_worker_accepts_through_the_existing_lifecycle(api: TestClient, seeded_database: Database) -> None:
    offer_id = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30}).json()["offer"]["id"]
    assert api.post(f"/api/v1/worker/offers/{offer_id}/accept", headers=VENDOR).status_code == 200
    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("accepted", "w-1001")
    events = api.get(f"/api/v1/worker/jobs/{JOB}/events", headers=VENDOR).json()["items"]
    assert [(e["event_type"], e["actor_type"]) for e in events] == [("offered", "system"), ("accepted", "worker")]


def test_selected_worker_gets_the_offer(api: TestClient, seeded_database: Database) -> None:
    _cleaner(seeded_database, "w-3003")  # would be top-ranked (workload 0)
    response = api.post(OFFER, headers=OPS, json={"worker_id": "w-1001", "valid_for_minutes": 10})
    assert response.status_code == 200
    assert response.json()["offer"]["worker_id"] == "w-1001"


def test_duplicate_offers_are_prevented(api: TestClient, seeded_database: Database) -> None:
    assert api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30}).status_code == 200
    for body in ({"valid_for_minutes": 30}, {"worker_id": "w-1001", "valid_for_minutes": 30}):
        assert api.post(OFFER, headers=OPS, json=body).status_code == 409
    assert _count(seeded_database, JobOffer, JobOffer.job_id == JOB) == 1


def test_database_refuses_a_second_pending_offer_for_the_same_worker_and_job(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session:
        session.add(JobOffer(id="offer-dup", job_id="job-1001", worker_id="w-1001", offered_at=NOW,
                             expires_at=NOW + timedelta(hours=1), status="pending", priority="normal"))
        with pytest.raises(IntegrityError):
            session.commit()


@pytest.mark.parametrize(
    ("worker_id", "status", "reasons"),
    [
        ("w-2002", 409, ["not_eligible"]),  # exists but excluded
        ("w-9999", 404, None),  # unknown worker
    ],
)
def test_an_excluded_or_unknown_worker_cannot_be_selected(
    api: TestClient, seeded_database: Database, worker_id: str, status: int, reasons: list[str] | None
) -> None:
    response = api.post(OFFER, headers=OPS, json={"worker_id": worker_id, "valid_for_minutes": 30})
    assert response.status_code == status
    if reasons:
        assert response.json()["error"]["details"] == {"exclusion_reasons": reasons}
    assert _job(seeded_database).status == "ready_for_dispatch"
    assert _count(seeded_database, JobOffer, JobOffer.job_id == JOB) == 0


def test_no_dispatchable_candidate_is_a_conflict(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, WorkerAvailability(worker_id="w-1001", status="unavailable"))
    assert api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30}).status_code == 409
    assert _count(seeded_database, JobOffer, JobOffer.job_id == JOB) == 0


@pytest.mark.parametrize(
    ("job_id", "change", "status"),
    [
        ("job-1001", None, 409),  # already offered
        ("job-1002", None, 409),  # assigned
        (JOB, {"status": "accepted"}, 409),
        (JOB, {"status": "completed"}, 409),
        (JOB, {"status": "requested"}, 409),  # not yet ready
        (JOB, {"assigned_worker_id": "w-1001"}, 409),  # ready but already someone's
        ("job-9999", None, 404),
    ],
)
def test_non_dispatchable_jobs_are_rejected(api: TestClient, seeded_database: Database, job_id: str,
                                            change: dict[str, str] | None, status: int) -> None:
    if change:
        with seeded_database.session_factory() as session, session.begin():
            for key, value in change.items():
                setattr(session.get(Job, JOB), key, value)
    offers = _count(seeded_database, JobOffer)
    for path in ("preview", "offer"):
        response = api.post(f"/api/v1/dev/dispatch/jobs/{job_id}/{path}", headers=OPS,
                            json={"valid_for_minutes": 30} if path == "offer" else None)
        assert response.status_code == status, (path, response.text)
    assert _count(seeded_database, JobOffer) == offers
    assert _count(seeded_database, JobEvent) == 0


@pytest.mark.parametrize("body", [None, {}, {"valid_for_minutes": 0}, {"valid_for_minutes": 2000},
                                  {"valid_for_minutes": 30, "workforce_type": "robot"},
                                  {"valid_for_minutes": 30, "extra": True}])
def test_malformed_offer_request_is_422(api: TestClient, body: object) -> None:
    assert api.post(OFFER, headers=OPS, json=body).status_code == 422


@pytest.mark.parametrize("path", ["preview", "offer"])
def test_only_operations_may_dispatch(api: TestClient, seeded_database: Database, path: str) -> None:
    url = f"/api/v1/dev/dispatch/jobs/{JOB}/{path}"
    body = {"valid_for_minutes": 30}
    assert api.post(url, json=body).status_code == 401
    assert api.post(url, headers=bearer("dev-operations:"), json=body).status_code == 401
    for headers in (VENDOR, EMPLOYEE, bearer(f"dev-customer:{JOB}"), bearer("dev-quality:qa-1")):
        response = api.post(url, headers=headers, json=body)
        assert response.status_code == 403, headers
    assert _job(seeded_database).status == "ready_for_dispatch"
    assert _count(seeded_database, JobOffer, JobOffer.job_id == JOB) == 0


def test_failed_offer_insert_rolls_back_the_job_change_and_event(
    api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Force an offer id that already exists, so the insert fails after the
    # guarded job update and its event were written.
    monkeypatch.setattr(dispatch_service, "uuid4", lambda: SimpleNamespace(hex="1001"))
    response = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30})
    assert response.status_code == 500
    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    assert _count(seeded_database, JobEvent) == 0
    with seeded_database.session_factory() as session:
        assert session.get(JobOffer, "offer-1001").job_id == "job-1001"  # type: ignore[union-attr]


def test_rejection_does_not_trigger_reassignment(api: TestClient, seeded_database: Database) -> None:
    """Module 29: the job becomes dispatchable again, but nothing is
    offered until dispatch is requested."""
    offer_id = api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30}).json()["offer"]["id"]
    _cleaner(seeded_database, "w-3003")
    assert api.post(f"/api/v1/worker/offers/{offer_id}/reject", headers=VENDOR,
                    json={"reason": "Too far"}).status_code == 200
    assert _count(seeded_database, JobOffer, JobOffer.job_id == JOB) == 1
    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
