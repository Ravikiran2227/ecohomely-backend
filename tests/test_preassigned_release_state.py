"""Module 43: one release operation for pre-assigned work
(`app/jobs/release.py`), used by the schedule-impact `unassign_worker`
action. A pre-assigned job still awaiting acceptance (ASSIGNED or OFFERED)
whose worker's CURRENT schedule no longer covers it goes back to
READY_FOR_DISPATCH with `assigned_worker_id` cleared, whatever its offer
state:

- worker's live PENDING offer -> existing rejection (`offer_rejected`) +
  `dispatch_reopened` reason `offer_rejected` (Module 42, unchanged);
- worker's due PENDING offer  -> existing lazy expiry + `dispatch_reopened`
  reason `assignment_released`;
- no offer / closed offer     -> `dispatch_reopened` reason
  `assignment_released` only — no offer fabricated, rejected or deleted.

Nothing is offered to anyone afterwards; a refused action writes nothing.

Weekly schedule (w-3003, w-4004): Monday 09:00-17:00 IST. Jobs are on
Monday 2030-01-07 (IST)."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.enums import JobStatus
from app.jobs.events import EVENT_TYPE_BY_TARGET, JobEvent, JobEventType
from app.jobs.models import Job
from app.jobs.release import RELEASABLE
from app.jobs.transitions import ALLOWED_FROM
from app.offers.models import JobOffer, OfferStatus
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
TOKEN4 = bearer(f"dev:{W4}:employee")
ACTIONS = f"{OPS_ROOT}/workers/{W3}/schedule-impact/actions"
IMPACT = f"{OPS_ROOT}/workers/{W3}/schedule-impact"
JOB, OFFER = "job-r", "offer-job-r"
RELEASE = {"job_id": JOB, "action": "unassign_worker"}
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


def _job_row(status: str = "assigned", assigned: str | None = W3, hour: int = 18, job_id: str = JOB) -> Job:
    return Job(id=job_id, assigned_worker_id=assigned, customer_name="C", service_category="Cleaning",
               package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
               scheduled_at=MON.replace(hour=hour).astimezone(UTC), estimated_duration_minutes=120,
               priority="normal", status=status,
               # Instant Cycle 2: the terminal statuses carry their recorded facts (DB checks).
               **({"cancelled_at": NOW, "cancellation_reason": "other", "cancelled_by_type": "operations"}
                  if status == "cancelled" else {}),
               **({"no_show_at": NOW} if status == "no_show" else {}))


def _offer_row(status: str = "pending", worker_id: str = W3, expires_at: datetime = NOW + timedelta(days=1),
               offer_id: str = OFFER) -> JobOffer:
    return JobOffer(id=offer_id, job_id=JOB, worker_id=worker_id, offered_at=NOW - timedelta(minutes=5),
                    expires_at=expires_at, status=status, priority="normal",
                    response_at=None if status in ("pending", "cancelled") else NOW - timedelta(minutes=1),
                    rejection_reason="busy" if status == "rejected" else None)


def _job(db: Database, status: str = "assigned", assigned: str | None = W3, hour: int = 18) -> None:
    _write(db, _job_row(status, assigned, hour))


def _offer(db: Database, status: str = "pending", worker_id: str = W3,
           expires_at: datetime = NOW + timedelta(days=1)) -> None:
    _write(db, _offer_row(status, worker_id, expires_at))


def _act(api: TestClient, body: dict[str, Any] = RELEASE, headers: dict[str, str] = OPS,
         path: str = ACTIONS) -> Any:
    return api.post(path, headers=headers, json=body)


def _refused(response: Any, status: int = 409) -> dict[str, Any]:
    assert response.status_code == status, response.text
    return response.json()["error"]  # type: ignore[no-any-return]


def _readiness(db: Database) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        out: list[tuple[Any, ...]] = []
        for model, cols in ((WorkerAvailability, ("worker_id", "status")),
                            (WorkerCapacity, ("worker_id", "max_capacity")),
                            (WorkerSkill, ("id", "status", "level")),
                            (WorkerQualification, ("id", "status")),
                            (Worker, ("id", "active", "workforce_type"))):
            out += sorted(tuple(getattr(r, c) for c in cols) for r in session.scalars(select(model)))
        return out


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


def _events(db: Database, job_id: str = JOB) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        return [(e.event_type, e.from_status, e.to_status, e.actor_type, e.actor_id, e.details)
                for e in session.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]


def _offers(db: Database, job_id: str = JOB) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        return sorted((o.id, o.worker_id, o.status, o.rejection_reason)
                      for o in session.scalars(select(JobOffer).where(JobOffer.job_id == job_id)))


def _job_state(db: Database, job_id: str = JOB) -> tuple[str, str | None]:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        return job.status, job.assigned_worker_id


def _released(**extra: Any) -> dict[str, Any]:
    return {**extra, "worker_id": W3, "reason": "assignment_released", "unassigned_worker_id": W3,
            "requested_by": "ops-1"}


# --- ASSIGNED, no offer ------------------------------------------------------------------------


@pytest.mark.parametrize("hour, reason", [(18, "scheduled_off"), (16, "schedule_insufficient")])
def test_assigned_job_without_offer_is_released(api: TestClient, seeded_database: Database, hour: int,
                                                reason: str) -> None:
    _job(seeded_database, hour=hour)
    readiness = _readiness(seeded_database)
    response = _act(api)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {"worker_id": W3, "job_id": JOB, "action": "unassign_worker", "result": "dispatch_reopened",
                    "schedule_coverage": reason, "job_status": "ready_for_dispatch",
                    "job_assigned_worker_id": None, "offer": None}
    assert _job_state(seeded_database) == ("ready_for_dispatch", None)
    assert _offers(seeded_database) == []                       # no offer created
    assert _readiness(seeded_database) == readiness             # availability/capacity/eligibility untouched
    # Exactly one existing event: no fabricated offer_rejected.
    assert _events(seeded_database) == [
        ("dispatch_reopened", "assigned", "ready_for_dispatch", "system", None, _released())]


def test_assigned_job_with_live_offer_closes_it_through_the_rejection(api: TestClient,
                                                                      seeded_database: Database) -> None:
    """The seed's shape (job-1002 + offer-1002): the worker's real pending
    offer is closed by the existing rejection, as in Module 42."""
    _job(seeded_database)
    _offer(seeded_database)
    response = _act(api)
    assert response.status_code == 200, response.text
    assert (response.json()["offer"]["id"], response.json()["offer"]["status"]) == (OFFER, "rejected")
    assert _job_state(seeded_database) == ("ready_for_dispatch", None)
    assert _offers(seeded_database) == [(OFFER, W3, "rejected", "scheduled_off")]
    assert _events(seeded_database) == [
        ("offer_rejected", None, None, "system", None,
         {"offer_id": OFFER, "reason": "scheduled_off", "requested_by": "ops-1"}),
        ("dispatch_reopened", "assigned", "ready_for_dispatch", "system", None,
         {"offer_id": OFFER, "worker_id": W3, "reason": "offer_rejected", "unassigned_worker_id": W3,
          "requested_by": "ops-1"}),
    ]


# --- OFFERED ------------------------------------------------------------------------------------


def test_offered_job_with_live_offer_keeps_module_42_behaviour(api: TestClient,
                                                               seeded_database: Database) -> None:
    _job(seeded_database, status="offered")
    _offer(seeded_database)
    response = _act(api)
    assert response.status_code == 200, response.text
    assert (response.json()["result"], response.json()["offer"]["status"]) == ("dispatch_reopened", "rejected")
    assert _events(seeded_database) == [
        ("offer_rejected", None, None, "system", None,
         {"offer_id": OFFER, "reason": "scheduled_off", "requested_by": "ops-1"}),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
         {"offer_id": OFFER, "worker_id": W3, "reason": "offer_rejected", "unassigned_worker_id": W3,
          "requested_by": "ops-1"}),
    ]


@pytest.mark.parametrize("offer_status", [None, "rejected", "expired", "cancelled"])
def test_offered_job_without_live_offer_is_released(api: TestClient, seeded_database: Database,
                                                    offer_status: str | None) -> None:
    _job(seeded_database, status="offered")
    if offer_status is not None:
        _offer(seeded_database, status=offer_status)
    offers_before = _snapshot(seeded_database)[1]
    response = _act(api)
    assert response.status_code == 200, response.text
    assert response.json()["offer"] is None                     # the action closed no offer
    assert _job_state(seeded_database) == ("ready_for_dispatch", None)
    assert _snapshot(seeded_database)[1] == offers_before       # closed offer untouched, nothing deleted/created
    assert _events(seeded_database) == [
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None, _released())]


@pytest.mark.parametrize("status", ["offered", "assigned"])
def test_a_due_pending_offer_is_expired_not_rejected(api: TestClient, seeded_database: Database,
                                                     status: str) -> None:
    """Past `expires_at` but not yet lazily expired: the existing expiry
    write closes it (PENDING -> EXPIRED, no event of its own); nothing
    pretends it was rejected."""
    _job(seeded_database, status=status)
    _offer(seeded_database, expires_at=NOW)
    response = _act(api)
    assert response.status_code == 200, response.text
    assert (response.json()["offer"]["id"], response.json()["offer"]["status"]) == (OFFER, "expired")
    with seeded_database.session_factory() as session:
        offer = session.get(JobOffer, OFFER)
        assert offer is not None
        assert (offer.status, offer.rejection_reason, offer.response_at.replace(tzinfo=UTC)) == (
            "expired", None, NOW)
    assert _job_state(seeded_database) == ("ready_for_dispatch", None)
    assert _events(seeded_database) == [
        ("dispatch_reopened", status, "ready_for_dispatch", "system", None, _released(offer_id=OFFER))]


def test_no_offer_record_is_ever_deleted(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, status="offered")
    _write(seeded_database, _offer_row("rejected", offer_id="o-1"), _offer_row("expired", offer_id="o-2"),
           _offer_row("pending", offer_id="o-3"))
    assert _act(api).status_code == 200
    assert [o[:3] for o in _offers(seeded_database)] == [("o-1", W3, "rejected"), ("o-2", W3, "expired"),
                                                         ("o-3", W3, "rejected")]


# --- Refusals ------------------------------------------------------------------------------------


def test_an_accepted_offer_on_a_pending_job_is_never_released_over(api: TestClient,
                                                                   seeded_database: Database) -> None:
    _job(seeded_database, status="offered")
    _offer(seeded_database, status="accepted")
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"work_type": "pre_assigned", "current_status": "offered",
                                              "offer_status": "accepted"}
    assert _snapshot(seeded_database) == before


def test_another_workers_pending_offer_blocks_the_release(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, status="offered")
    _offer(seeded_database, worker_id=W4)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"work_type": "pre_assigned", "current_status": "offered"}
    assert _snapshot(seeded_database) == before


@pytest.mark.parametrize("status", sorted(s.value for s in JobStatus if s not in RELEASABLE))
def test_only_work_awaiting_acceptance_is_releasable(api: TestClient, seeded_database: Database,
                                                     status: str) -> None:
    """Every other status in the repository — accepted, en_route, arrived,
    in_progress, …, completed, re_clean_required, and the pre-dispatch ones."""
    _job(seeded_database, status=status)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": status}
    assert _snapshot(seeded_database) == before
    assert _job_state(seeded_database) == (status, W3)


def test_wrong_worker_assignment_is_refused(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, assigned=W4)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": "assigned"}
    assert _snapshot(seeded_database) == before


def test_dispatched_work_is_the_wrong_work_type(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, status="offered", assigned=None)
    _offer(seeded_database)
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"work_type": "dispatched", "current_status": "offered"}
    assert _snapshot(seeded_database) == before


@pytest.mark.parametrize("headers, status", [
    (TOKEN, 403), (TOKEN4, 403), (bearer(f"dev-customer:{JOB}"), 403), (bearer("dev-quality:qr-1"), 403),
    ({}, 401), (bearer("not-a-token"), 401),
])
def test_only_operations_can_release(api: TestClient, seeded_database: Database, headers: dict[str, str],
                                     status: int) -> None:
    _job(seeded_database)
    before = _snapshot(seeded_database)
    _refused(_act(api, headers=headers), status)
    assert _snapshot(seeded_database) == before


def test_unknown_worker_or_job(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database)
    before = _snapshot(seeded_database)
    assert _refused(_act(api, path=f"{OPS_ROOT}/workers/w-nope/schedule-impact/actions"), 404)["code"] == "not_found"
    assert _refused(_act(api, body={"job_id": "job-nope", "action": "unassign_worker"}), 404)["code"] == "not_found"
    assert _snapshot(seeded_database) == before


# --- Schedule conflict is required ----------------------------------------------------------------


@pytest.mark.parametrize("status, with_offer", [("assigned", False), ("offered", False), ("offered", True)])
def test_covered_work_is_never_released(api: TestClient, seeded_database: Database, status: str,
                                        with_offer: bool) -> None:
    _job(seeded_database, status=status, hour=10)
    if with_offer:
        _offer(seeded_database, status="rejected")
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"schedule_coverage": "covered"}
    assert _snapshot(seeded_database) == before


def test_schedule_is_re_evaluated_at_action_time(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, hour=14)
    _weekly(api, W3, [_block("09:00", "13:00")])
    assert api.get(IMPACT, headers=OPS).json()["summary"]["scheduled_off"] == 1  # what operations saw
    _weekly(api, W3, [_block("09:00", "17:00")])                                 # fixed meanwhile
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"schedule_coverage": "covered"}
    assert _snapshot(seeded_database) == before
    assert api.post(f"/api/v1/worker/jobs/{JOB}/accept", headers=TOKEN).status_code == 200


def test_day_off_exception_counts(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, hour=10)
    response = api.put(f"{OPS_ROOT}/workers/{W3}/schedule/exceptions/{MON.date()}", headers=OPS,
                       json={"exception_type": "day_off", "reason": "Leave", "blocks": []})
    assert response.status_code == 200, response.text
    released = _act(api)
    assert released.status_code == 200, released.text
    assert released.json()["schedule_coverage"] == "scheduled_off"


# --- Concurrency (a change committed between validation and the writes) ----------------------------


def _race(monkeypatch: pytest.MonkeyPatch, seeded_database: Database, *rows: Any) -> None:
    original = actions.schedule_exclusion

    def concurrent(db: Any, job: Any, worker_id: str) -> Any:
        reason = original(db, job, worker_id)
        _write(seeded_database, *rows)
        return reason

    monkeypatch.setattr(actions, "schedule_exclusion", concurrent)


@pytest.mark.parametrize("setup, rows", [
    # worker directly accepts the ASSIGNED job
    ("assigned", (_job_row("accepted"),)),
    # another operations request released it first
    ("assigned", (_job_row("ready_for_dispatch", assigned=None),)),
    # reassigned to another worker
    ("assigned", (_job_row("assigned", assigned=W4),)),
    # job advanced past acceptance
    ("assigned", (_job_row("en_route"),)),
    # worker accepts their due-but-unexpired offer / the OFFERED job
    ("offered-due", (_job_row("accepted"), _offer_row("accepted", expires_at=NOW))),
    # worker accepts their live offer
    ("offered-live", (_job_row("accepted"), _offer_row("accepted"))),
    # a new pending offer appeared on an OFFERED job without one
    ("offered-none", (_offer_row("pending", worker_id=W4, offer_id="o-new"),)),
])
def test_a_concurrent_change_is_a_conflict_with_no_partial_write(
        api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch, setup: str,
        rows: tuple[Any, ...]) -> None:
    if setup == "assigned":
        _job(seeded_database)
    else:
        _job(seeded_database, status="offered")
        if setup == "offered-due":
            _offer(seeded_database, expires_at=NOW)
        elif setup == "offered-live":
            _offer(seeded_database)
    _race(monkeypatch, seeded_database, *rows)
    _refused(_act(api))
    assert _events(seeded_database) == []                       # no event from the action
    job_rows = [r for r in rows if isinstance(r, Job)]
    if job_rows:                                                # only the concurrent write landed
        assert _job_state(seeded_database) == (job_rows[0].status, job_rows[0].assigned_worker_id)
    else:
        assert _job_state(seeded_database) == ("offered", W3)
    for offer in (r for r in rows if isinstance(r, JobOffer)):
        assert [o[2] for o in _offers(seeded_database) if o[0] == offer.id] == [offer.status]


def test_a_second_release_is_refused(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database)
    assert _act(api).status_code == 200
    before = _snapshot(seeded_database)
    assert _refused(_act(api))["details"] == {"current_status": "ready_for_dispatch"}
    assert _snapshot(seeded_database) == before


# --- After the release: dispatchable, nothing automatic -------------------------------------------


def test_released_job_waits_for_an_explicit_dispatch(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database)
    assert _act(api).status_code == 200
    # No offer, no candidate selected, nobody's pending work.
    assert _offers(seeded_database) == []
    assert api.get(IMPACT, headers=OPS).json()["summary"]["total_pending"] == 0
    assert api.get(f"{OPS_ROOT}/workers/{W4}/schedule-impact", headers=OPS).json()["summary"]["total_pending"] == 0
    # The former assignee lost it.
    assert JOB not in [j["id"] for j in api.get("/api/v1/worker/jobs", headers=TOKEN).json()["items"]]
    _refused(api.post(f"/api/v1/worker/jobs/{JOB}/accept", headers=TOKEN), 403)

    # The existing dispatch consumes it: W3 is still excluded by the schedule, W4 can be offered it.
    w3 = api.post(f"/api/v1/dev/dispatch/jobs/{JOB}/offer", headers=OPS,
                  json={"worker_id": W3, "valid_for_minutes": 60})
    assert "scheduled_off" in _refused(w3)["details"]["exclusion_reasons"]
    _weekly(api, W4, [_block("09:00", "21:00")])
    offered = api.post(f"/api/v1/dev/dispatch/jobs/{JOB}/offer", headers=OPS,
                       json={"worker_id": W4, "valid_for_minutes": 60})
    assert offered.status_code == 200, offered.text
    offer_id = offered.json()["offer"]["id"]
    assert api.post(f"/api/v1/worker/offers/{offer_id}/accept", headers=TOKEN4).status_code == 200
    assert _job_state(seeded_database) == ("accepted", W4)

    # W4's history never shows W3's released assignment; the chain starts at ready_for_dispatch.
    items = api.get(f"/api/v1/worker/jobs/{JOB}/events", headers=TOKEN4).json()["items"]
    assert [(e["event_type"], e["from_status"], e["to_status"]) for e in items] == [
        ("offered", "ready_for_dispatch", "offered"), ("accepted", "offered", "accepted")]
    assert all(W3 not in str(e["metadata"]) for e in items)


def test_seeded_assigned_job_with_its_offer(api: TestClient, seeded_database: Database) -> None:
    """Seed job-1002 (ASSIGNED, w-2002, offer-1002 pending). w-2002 has no
    schedule, so the job is uncovered; at real time the offer is live."""
    api.app.dependency_overrides[get_now] = lambda: datetime.now(UTC)  # type: ignore[attr-defined]
    response = _act(api, body={"job_id": "job-1002", "action": "unassign_worker"},
                    path=f"{OPS_ROOT}/workers/w-2002/schedule-impact/actions")
    assert response.status_code == 200, response.text
    assert _job_state(seeded_database, "job-1002") == ("ready_for_dispatch", None)
    assert [e[:3] for e in _events(seeded_database, "job-1002")] == [
        ("offer_rejected", None, None), ("dispatch_reopened", "assigned", "ready_for_dispatch")]


def test_schedule_conflict_alone_changes_nothing(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, hour=14)
    _weekly(api, W3, [_block("09:00", "13:00")])
    before = _snapshot(seeded_database)
    api.get(IMPACT, headers=OPS)                                # Module 40 stays read only
    assert _snapshot(seeded_database) == before
    assert _job_state(seeded_database) == ("assigned", W3)


# --- Existing behaviour and state model ----------------------------------------------------------


@pytest.mark.parametrize("status, with_offer", [("assigned", False), ("assigned", True), ("offered", True)])
def test_reject_offer_still_refuses_pre_assigned_work(api: TestClient, seeded_database: Database, status: str,
                                                      with_offer: bool) -> None:
    _job(seeded_database, status=status)
    if with_offer:
        _offer(seeded_database)
    before = _snapshot(seeded_database)
    assert _refused(_act(api, body=REJECT))["details"] == {"work_type": "pre_assigned", "current_status": status}
    assert _snapshot(seeded_database) == before


def test_reject_offer_on_dispatched_work_is_unchanged(api: TestClient, seeded_database: Database) -> None:
    _job(seeded_database, status="offered", assigned=None)
    _offer(seeded_database)
    response = _act(api, body=REJECT)
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "offer_rejected"
    assert _events(seeded_database) == [
        ("offer_rejected", None, None, "system", None,
         {"offer_id": OFFER, "reason": "scheduled_off", "requested_by": "ops-1"}),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
         {"offer_id": OFFER, "worker_id": W3, "reason": "offer_rejected"}),
    ]


def test_state_model_is_extended_by_one_backend_edge_only() -> None:
    # + VALIDATED: Module 54's first entry of a validated customer job.
    assert ALLOWED_FROM[JobStatus.READY_FOR_DISPATCH] == {JobStatus.OFFERED, JobStatus.ASSIGNED, JobStatus.VALIDATED}
    assert RELEASABLE == ALLOWED_FROM[JobStatus.ACCEPTED] == {JobStatus.OFFERED, JobStatus.ASSIGNED}
    assert EVENT_TYPE_BY_TARGET[JobStatus.READY_FOR_DISPATCH] == JobEventType.DISPATCH_REOPENED
    # Nothing new here; Module 54 later added requested / validated / dispatch_ready (15 -> 18),
    # and Phase 2.4C the three re-clean audit events (18 -> 21), none of which is a status change.
    # Instant Cycle 2 (0024): + payment_pending / cancelled / no_show (17 -> 20) and their four
    # events (21 -> 25); every one of them is a backend-only move (`_BACKEND_ONLY` below).
    # T-M2 (E-93): + `assigned` (READY_FOR_DISPATCH -> ASSIGNED, 25 -> 26 event types); no new status.
    assert len(JobStatus) == 20 and len(OfferStatus) == 5 and len(JobEventType) == 26
    re_clean = {JobEventType.RE_CLEAN_CREATED, JobEventType.RE_CLEAN_FAILED, JobEventType.RE_CLEAN_RESOLVED}
    assert not re_clean & set(EVENT_TYPE_BY_TARGET.values())


_FLUTTER_STATUS = (Path(__file__).resolve().parents[2] / "worker" / "ecohomely_worker" / "lib" / "features"
                   / "jobs" / "data" / "models" / "job_status.dart")
# Backend-only targets the app never performs (dispatch, Module 29 reopen, Modules 42/43 release,
# Module 54 operations validation).
_BACKEND_ONLY = {JobStatus.READY_FOR_DISPATCH, JobStatus.OFFERED, JobStatus.VALIDATED,
                 # Instant Cycle 2: payment confirmation, cancellation and no-show (customer / Operations).
                 JobStatus.REQUESTED, JobStatus.CANCELLED, JobStatus.NO_SHOW}


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)([A-Z])", r"_\1", name).lower()


@pytest.mark.skipif(not _FLUTTER_STATUS.exists(), reason="worker app not checked out alongside the backend")
def test_backend_and_flutter_transition_maps_agree() -> None:
    source = _FLUTTER_STATUS.read_text(encoding="utf-8")
    body = source[source.index("_validNextStatuses = {"):]
    body = body[:body.index("};")]
    app_moves = {(JobStatus(_snake(src)), JobStatus(_snake(dst)))
                 for src, targets in re.findall(r"JobStatus\.(\w+): \{([^}]*)\}", body)
                 for dst in re.findall(r"JobStatus\.(\w+)", targets)}
    backend_moves = {(src, dst) for dst, sources in ALLOWED_FROM.items() if dst not in _BACKEND_ONLY
                     for src in sources}
    assert app_moves == backend_moves
