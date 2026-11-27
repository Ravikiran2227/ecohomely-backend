"""Module 51: Operations offer rejection — POST /dev/operations/offers/{id}/reject.

One explicit operations command on a live PENDING offer of a DISPATCHED
job, executed by the existing rejection (`record_rejection`: guarded
PENDING -> REJECTED, `offer_rejected`, `reopen_for_dispatch` ->
`dispatch_reopened`) in one transaction. Refusals write nothing. Nothing is
re-dispatched; the worker becomes `previously_offered`."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch import service as dispatch_service
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers import service as offer_service
from app.offers.models import JobOffer
from app.workers.models import Worker
from tests.conftest import EMPLOYEE, VENDOR, bearer, schedule_every_day

OPS = bearer("dev-operations:ops-1")
OPS_2 = bearer("dev-operations:ops-2")
JOB = "job-1005"  # seeded: Cleaning, READY_FOR_DISPATCH, unassigned
ROOT = "/api/v1/dev/operations/offers"
DISPATCH = f"/api/v1/dev/dispatch/jobs/{JOB}/offer"
CONTEXT = f"/api/v1/dev/operations/jobs/{JOB}/dispatch-context"
NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
REASON = "Customer asked for a different worker"


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    _at(api, NOW)
    schedule_every_day(seeded_database, "w-1001", "w-2002")


def _at(api: TestClient, when: datetime) -> None:
    api.app.dependency_overrides[get_now] = lambda: when  # type: ignore[attr-defined]


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)
            session.flush()


def _cleaner(db: Database, worker_id: str) -> None:
    _write(db, Worker(id=worker_id, workforce_type="employee", name=worker_id, phone=f"p-{worker_id}",
                      service_category="Cleaning", active=True))
    _write(db, WorkerAvailability(worker_id=worker_id, status="available"),
           WorkerCapacity(worker_id=worker_id, max_capacity=3),
           WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning", level="basic",
                       status="active"),
           WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning", status="approved",
                               approved_at=NOW))
    schedule_every_day(db, worker_id)


def _dispatch(api: TestClient, minutes: int = 30, **extra: Any) -> dict[str, Any]:
    response = api.post(DISPATCH, headers=OPS, json={"valid_for_minutes": minutes, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def _dispatched_offer(api: TestClient) -> str:
    offer = _dispatch(api, worker_id="w-1001")["offer"]
    assert offer["worker_id"] == "w-1001"
    return offer["id"]


def _reject(api: TestClient, offer_id: str, reason: Any = REASON, headers: dict[str, str] = OPS) -> Any:
    return api.post(f"{ROOT}/{offer_id}/reject", headers=headers, json={"reason": reason})


def _row(db: Database, model: Any, key: str) -> Any:
    with db.session_factory() as session:
        row = session.get(model, key)
        assert row is not None
        return row


def _events(db: Database, job_id: str = JOB) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        return [(e.event_type, e.from_status, e.to_status, e.actor_type, e.actor_id, e.details)
                for e in session.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]


def _pending(db: Database, job_id: str = JOB) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(JobOffer).where(
            JobOffer.job_id == job_id, JobOffer.status == "pending")) or 0


def _state(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        return (
            sorted((j.id, j.status, j.assigned_worker_id, str(j.updated_at)) for j in session.scalars(select(Job))),
            sorted((o.id, o.status, o.rejection_reason, str(o.response_at)) for o in session.scalars(select(JobOffer))),
            session.scalar(select(func.count()).select_from(JobEvent)),
        )


def _conflict(response: Any, message: str) -> dict[str, Any]:
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("conflict", message)
    return error


# --- Success ------------------------------------------------------------------------------------------

def test_operations_reject_a_pending_dispatched_offer(api: TestClient, seeded_database: Database) -> None:
    offer_id = _dispatched_offer(api)
    response = _reject(api, offer_id)
    assert response.status_code == 200, response.text
    body = response.json()
    # The authoritative re-read, in the Module 50 representation.
    assert {k: body[k] for k in ("id", "job_id", "worker_id", "status", "rejection_reason", "response_at",
                                 "due", "job_status", "job_assigned_worker_id", "rejectable")} == {
        "id": offer_id, "job_id": JOB, "worker_id": "w-1001", "status": "rejected", "rejection_reason": REASON,
        "response_at": NOW.isoformat(), "due": False, "job_status": "ready_for_dispatch",
        "job_assigned_worker_id": None, "rejectable": False,
    }
    offer, job = _row(seeded_database, JobOffer, offer_id), _row(seeded_database, Job, JOB)
    assert (offer.status, offer.rejection_reason) == ("rejected", REASON)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    assert _api_detail(api, offer_id) == body


def _api_detail(api: TestClient, offer_id: str) -> dict[str, Any]:
    response = api.get(f"{ROOT}/{offer_id}", headers=OPS)
    assert response.status_code == 200
    return response.json()


def test_exactly_the_existing_events_with_the_established_metadata(api: TestClient,
                                                                  seeded_database: Database) -> None:
    offer_id = _dispatched_offer(api)
    assert _reject(api, offer_id).status_code == 200
    events = _events(seeded_database)
    assert events[0][:4] == ("offered", "ready_for_dispatch", "offered", "system")  # the dispatch
    assert events[1:] == [
        # The operator via `requested_by` (the Module 25 / 41 precedent); system actor.
        ("offer_rejected", None, None, "system", None,
         {"offer_id": offer_id, "reason": REASON, "requested_by": "ops-1"}),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
         {"offer_id": offer_id, "worker_id": "w-1001", "reason": "offer_rejected"}),
    ]


def test_the_reason_is_the_worker_rejections_contract_trimmed(api: TestClient, seeded_database: Database) -> None:
    offer_id = _dispatched_offer(api)
    assert _reject(api, offer_id, reason="  Worker phoned in sick  ").status_code == 200
    assert _row(seeded_database, JobOffer, offer_id).rejection_reason == "Worker phoned in sick"


@pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": "   "}, {"reason": "x" * 501}, {"reason": None},
                                  {"reason": 5}])
def test_invalid_requests_are_422_and_write_nothing(api: TestClient, seeded_database: Database,
                                                    body: dict[str, Any]) -> None:
    offer_id = _dispatched_offer(api)
    before = _state(seeded_database)
    response = api.post(f"{ROOT}/{offer_id}/reject", headers=OPS, json=body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation"
    assert _state(seeded_database) == before


def test_unknown_fields_are_ignored_as_in_the_worker_contract(api: TestClient, seeded_database: Database) -> None:
    """`RejectOfferRequest` (the worker's contract, reused unchanged) ignores
    unknown fields: they cannot select a worker or set another status."""
    offer_id = _dispatched_offer(api)
    response = api.post(f"{ROOT}/{offer_id}/reject", headers=OPS,
                        json={"reason": "ok", "worker_id": "w-2002", "status": "cancelled"})
    assert response.status_code == 200
    assert (response.json()["status"], response.json()["worker_id"]) == ("rejected", "w-1001")
    assert _pending(seeded_database) == 0


# --- No automatic redispatch; previously offered --------------------------------------------------------

def test_nothing_is_redispatched(api: TestClient, seeded_database: Database,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
    _cleaner(seeded_database, "w-3003")  # a fully dispatchable candidate exists
    offer_id = _dispatched_offer(api)

    def forbidden(*_: Any, **__: Any) -> None:
        raise AssertionError("rejection must never dispatch")

    monkeypatch.setattr(dispatch_service.DispatchService, "offer_job", forbidden)
    monkeypatch.setattr(dispatch_service.DispatchService, "preview", forbidden)
    assert _reject(api, offer_id).status_code == 200
    assert _pending(seeded_database) == 0
    with seeded_database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(JobOffer).where(JobOffer.job_id == JOB)) == 1
    assert [e[0] for e in _events(seeded_database)] == ["offered", "offer_rejected", "dispatch_reopened"]


def test_the_rejected_worker_is_previously_offered(api: TestClient, seeded_database: Database) -> None:
    offer_id = _dispatched_offer(api)
    assert _reject(api, offer_id).status_code == 200
    context = api.get(CONTEXT, headers=OPS).json()
    assert context["dispatchable"] is True
    by_id = {c["worker_id"]: c for c in context["candidates"]}
    assert "previously_offered" in by_id["w-1001"]["exclusion_reasons"]
    # The same worker cannot be offered again, explicitly or automatically.
    selected = api.post(DISPATCH, headers=OPS, json={"valid_for_minutes": 30, "worker_id": "w-1001"})
    assert selected.status_code == 409
    assert "previously_offered" in selected.json()["error"]["details"]["exclusion_reasons"]
    automatic = api.post(DISPATCH, headers=OPS, json={"valid_for_minutes": 30})
    assert automatic.status_code == 409
    assert automatic.json()["error"]["details"] == {"reason": "no_candidate_available",
                                                    "previously_offered": ["w-1001"]}


def test_explicit_dispatch_still_works_afterwards(api: TestClient, seeded_database: Database) -> None:
    """Module 44/49: the existing dispatch then offers the job to the next candidate."""
    _cleaner(seeded_database, "w-3003")
    offer_id = _dispatched_offer(api)
    assert _reject(api, offer_id).status_code == 200
    second = _dispatch(api)
    assert (second["job"]["status"], second["offer"]["worker_id"]) == ("offered", "w-3003")
    assert _pending(seeded_database) == 1
    # And that offer is itself rejectable by operations.
    assert _reject(api, second["offer"]["id"]).status_code == 200


# --- Refusals (nothing written) -----------------------------------------------------------------------

def test_unknown_offer_is_404(api: TestClient, seeded_database: Database) -> None:
    before = _state(seeded_database)
    response = _reject(api, "offer-nope")
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Offer not found."
    assert _state(seeded_database) == before


def test_a_rejected_offer_cannot_be_rejected_again(api: TestClient, seeded_database: Database) -> None:
    offer_id = _dispatched_offer(api)
    assert _reject(api, offer_id).status_code == 200
    before = _state(seeded_database)
    error = _conflict(_reject(api, offer_id, headers=OPS_2), "This offer is already rejected.")
    assert error["details"] == {"offer_status": "rejected"}
    assert _state(seeded_database) == before  # no duplicate event


def test_an_accepted_offer_cannot_be_rejected(api: TestClient, seeded_database: Database) -> None:
    offer_id = _dispatched_offer(api)
    assert api.post(f"/api/v1/worker/offers/{offer_id}/accept", headers=VENDOR).status_code == 200
    before = _state(seeded_database)
    error = _conflict(_reject(api, offer_id), "This job is no longer awaiting this worker's acceptance.")
    assert error["details"] == {"current_status": "accepted"}
    assert _state(seeded_database) == before
    assert _api_detail(api, offer_id)["rejectable"] is False


def test_an_expired_offer_cannot_be_rejected(api: TestClient, seeded_database: Database) -> None:
    offer_id = _dispatched_offer(api)
    _at(api, NOW + timedelta(hours=1))
    assert api.get("/api/v1/worker/offers", headers=VENDOR).status_code == 200  # existing lazy expiry
    before = _state(seeded_database)
    error = _conflict(_reject(api, offer_id), "This offer is already expired.")
    assert error["details"] == {"offer_status": "expired"}
    assert _state(seeded_database) == before


def test_a_due_pending_offer_is_refused_as_expired_without_being_expired(api: TestClient,
                                                                       seeded_database: Database) -> None:
    offer_id = _dispatched_offer(api)
    _at(api, NOW + timedelta(minutes=30))  # exactly at expires_at: due
    assert _api_detail(api, offer_id)["rejectable"] is False
    before = _state(seeded_database)
    error = _conflict(_reject(api, offer_id), "This offer has expired.")
    assert error["details"] == {"offer_status": "expired"}
    assert _state(seeded_database) == before  # still PENDING, job still OFFERED: no lazy expiry here
    assert _row(seeded_database, JobOffer, offer_id).status == "pending"
    _at(api, NOW + timedelta(minutes=29, seconds=59))
    assert _api_detail(api, offer_id)["rejectable"] is True


def test_a_cancelled_offer_cannot_be_rejected(api: TestClient, seeded_database: Database) -> None:
    """No current flow writes `cancelled`; the row is constructed to prove the refusal."""
    _write(seeded_database, JobOffer(id="offer-cancelled", job_id=JOB, worker_id="w-1001", offered_at=NOW,
                                     expires_at=NOW + timedelta(hours=1), status="cancelled", priority="normal"))
    before = _state(seeded_database)
    _conflict(_reject(api, "offer-cancelled"), "This offer is already cancelled.")
    assert _state(seeded_database) == before


@pytest.mark.parametrize("offer_id, job_id", [("offer-1001", "job-1001"), ("offer-1003", "job-1003")])
def test_pre_assigned_work_is_never_rejected_or_released(api: TestClient, seeded_database: Database,
                                                         offer_id: str, job_id: str) -> None:
    """Seeded pre-assigned jobs (OFFERED, assigned to w-1001, pending offer):
    rejecting the offer alone would leave the job assigned and acceptable,
    and releasing it is a different operation (Modules 42/43)."""
    assert _api_detail(api, offer_id)["rejectable"] is False
    before = _state(seeded_database)
    error = _conflict(_reject(api, offer_id), "Pre-assigned work has no supported operations action.")
    assert error["details"] == {"work_type": "pre_assigned", "current_status": "offered"}
    assert _state(seeded_database) == before
    job = _row(seeded_database, Job, job_id)
    assert (job.status, job.assigned_worker_id) == ("offered", "w-1001")


def test_an_offer_whose_job_moved_on_is_refused(api: TestClient, seeded_database: Database) -> None:
    """A pending offer whose (unassigned) job is no longer OFFERED — constructed: no flow produces it."""
    offer_id = _dispatched_offer(api)
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.status = "ready_for_dispatch"
    before = _state(seeded_database)
    error = _conflict(_reject(api, offer_id), "This job is no longer available.")
    assert error["details"] == {"current_status": "ready_for_dispatch"}
    assert _state(seeded_database) == before


# --- Authorization -------------------------------------------------------------------------------------

@pytest.mark.parametrize("headers, status", [
    (VENDOR, 403),                                  # a worker — even the offer's own worker
    (EMPLOYEE, 403),
    (bearer("dev-customer:job-1005"), 403),         # the job's customer
    (bearer("dev-quality:qa-1"), 403),
    ({}, 401),
    (bearer("not-a-token"), 401),
    (bearer("dev-operations:"), 401),
])
def test_only_operations_can_reject(api: TestClient, seeded_database: Database, headers: dict[str, str],
                                    status: int) -> None:
    offer_id = _dispatched_offer(api)
    before = _state(seeded_database)
    response = _reject(api, offer_id, headers=headers)
    assert response.status_code == status
    assert response.json()["error"]["code"] == ("forbidden" if status == 403 else "unauthorized")
    assert _state(seeded_database) == before


@pytest.mark.parametrize("method", ["get", "put", "patch", "delete"])
def test_only_post_is_routed(api: TestClient, method: str) -> None:
    assert getattr(api, method)(f"{ROOT}/offer-1001/reject", headers=OPS).status_code == 405


# --- Atomicity and concurrency ------------------------------------------------------------------------

def test_a_failure_after_the_offer_update_rolls_everything_back(api: TestClient, seeded_database: Database,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """Offer REJECTED + event written, then the reopen fails: the request's
    one transaction rolls back — offer PENDING, job OFFERED, no event."""
    offer_id = _dispatched_offer(api)
    before = _state(seeded_database)

    def broken(*_: Any, **__: Any) -> bool:
        raise RuntimeError("simulated failure inside the rejection")

    monkeypatch.setattr(offer_service, "reopen_for_dispatch", broken)
    response = _reject(api, offer_id)
    assert response.status_code == 500
    assert "Traceback" not in response.text
    assert _state(seeded_database) == before
    assert _row(seeded_database, JobOffer, offer_id).status == "pending"
    assert _row(seeded_database, Job, JOB).status == "offered"


def _race(monkeypatch: pytest.MonkeyPatch, competitor: Any) -> None:
    """Runs `competitor` (committed in its own session) after this
    request's checks pass and before its guarded write."""
    original = offer_service.record_rejection

    def racing(*args: Any, **kwargs: Any) -> Any:
        competitor()
        return original(*args, **kwargs)

    monkeypatch.setattr(offer_service, "record_rejection", racing)


def test_two_operators_rejecting_the_same_offer(api: TestClient, seeded_database: Database,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    offer_id = _dispatched_offer(api)
    original = offer_service.record_rejection

    def other_operator() -> None:
        with seeded_database.session_factory() as session, session.begin():
            offer = session.get(JobOffer, offer_id)
            assert offer is not None
            original(session, offer, "Other operator", offer_service.SYSTEM, NOW,
                     metadata={"requested_by": "ops-2"})

    _race(monkeypatch, other_operator)
    _conflict(_reject(api, offer_id), "This offer was changed by another request.")
    # Exactly one rejection, by the operator who won; one reopen; consistent job.
    assert _events(seeded_database)[1:] == [
        ("offer_rejected", None, None, "system", None,
         {"offer_id": offer_id, "reason": "Other operator", "requested_by": "ops-2"}),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
         {"offer_id": offer_id, "worker_id": "w-1001", "reason": "offer_rejected"}),
    ]
    assert _row(seeded_database, JobOffer, offer_id).rejection_reason == "Other operator"
    assert _row(seeded_database, Job, JOB).status == "ready_for_dispatch"


def test_the_worker_accepting_first_wins(api: TestClient, seeded_database: Database,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    offer_id = _dispatched_offer(api)

    def worker_accepts() -> None:
        with seeded_database.session_factory() as session:
            offer_service.accept_offer(session, offer_id, _identity("w-1001", "vendor_worker"), NOW)
            session.commit()

    _race(monkeypatch, worker_accepts)
    _conflict(_reject(api, offer_id), "This offer was changed by another request.")
    assert _row(seeded_database, JobOffer, offer_id).status == "accepted"
    job = _row(seeded_database, Job, JOB)
    assert (job.status, job.assigned_worker_id) == ("accepted", "w-1001")
    assert [e[0] for e in _events(seeded_database)] == ["offered", "accepted"]


def _identity(worker_id: str, workforce: str) -> Any:
    from app.auth.identity import AuthenticatedWorker, WorkforceType
    return AuthenticatedWorker(worker_id=worker_id, workforce_type=WorkforceType(workforce))


def test_worker_rejection_and_schedule_action_are_unchanged(api: TestClient, seeded_database: Database) -> None:
    """The shared code paths keep their own behaviour (Module 29 / 41)."""
    offer_id = _dispatched_offer(api)
    response = api.post(f"/api/v1/worker/offers/{offer_id}/reject", headers=VENDOR, json={"reason": "Too far"})
    assert response.status_code == 200
    assert [e[:4] for e in _events(seeded_database)][1:] == [
        ("offer_rejected", None, None, "worker"), ("dispatch_reopened", "offered", "ready_for_dispatch", "system")]
    covered = api.post("/api/v1/dev/operations/workers/w-1001/schedule-impact/actions", headers=OPS,
                       json={"job_id": "job-1001", "action": "reject_offer"})
    _conflict(covered, "Pre-assigned work has no supported operations action.")
