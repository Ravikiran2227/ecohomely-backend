"""Module 53: Operations offer expiry — POST /dev/operations/offers/{id}/expire.

One explicit operations command on an OVERDUE PENDING offer of a DISPATCHED
job, executed by the existing lazy expiry (`_expire`: guarded PENDING ->
EXPIRED, `reopen_for_dispatch` -> `dispatch_reopened` with reason
`offer_expired`) in one transaction, with the operator as `requested_by`.
Refusals write nothing. Nothing is re-dispatched; the worker becomes
`previously_offered`, exactly as after any other expiry."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from app.auth.identity import AuthenticatedWorker, WorkforceType
from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch import service as dispatch_service
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs import release as release_module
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
VALID_FOR = 30
EXPIRES = NOW + timedelta(minutes=VALID_FOR)
LATE = EXPIRES + timedelta(minutes=1)  # the offer is overdue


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


def _dispatch(api: TestClient, **extra: Any) -> dict[str, Any]:
    response = api.post(DISPATCH, headers=OPS, json={"valid_for_minutes": VALID_FOR, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def _overdue_offer(api: TestClient) -> str:
    """A dispatched offer to w-1001, then the server clock moved past its expiry."""
    offer = _dispatch(api, worker_id="w-1001")["offer"]
    assert offer["worker_id"] == "w-1001"
    _at(api, LATE)
    return offer["id"]


def _expire(api: TestClient, offer_id: str, headers: dict[str, str] = OPS, **kwargs: Any) -> Any:
    return api.post(f"{ROOT}/{offer_id}/expire", headers=headers, **kwargs)


def _row(db: Database, model: Any, key: str) -> Any:
    with db.session_factory() as session:
        row = session.get(model, key)
        assert row is not None
        return row


def _events(db: Database, job_id: str = JOB) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        return [(e.event_type, e.from_status, e.to_status, e.actor_type, e.actor_id, e.details)
                for e in session.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]


def _offers(db: Database, job_id: str = JOB) -> list[tuple[str, str]]:
    with db.session_factory() as session:
        return [(o.worker_id, o.status) for o in session.scalars(
            select(JobOffer).where(JobOffer.job_id == job_id).order_by(JobOffer.offered_at, JobOffer.id))]


def _state(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        return (
            sorted((j.id, j.status, j.assigned_worker_id, str(j.updated_at)) for j in session.scalars(select(Job))),
            sorted((o.id, o.status, o.rejection_reason, str(o.response_at), str(o.updated_at))
                   for o in session.scalars(select(JobOffer))),
            session.scalar(select(func.count()).select_from(JobEvent)),
        )


def _conflict(response: Any, message: str) -> dict[str, Any]:
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("conflict", message)
    return error


def _detail(api: TestClient, offer_id: str) -> dict[str, Any]:
    response = api.get(f"{ROOT}/{offer_id}", headers=OPS)
    assert response.status_code == 200
    return response.json()


def _identity(worker_id: str = "w-1001", workforce: str = "vendor_worker") -> AuthenticatedWorker:
    return AuthenticatedWorker(worker_id=worker_id, workforce_type=WorkforceType(workforce))


def _reopened(offer_id: str, **extra: str) -> tuple[Any, ...]:
    """The existing expiry's `dispatch_reopened` (Module 29), as `_expire` writes it."""
    return ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
            {"offer_id": offer_id, "worker_id": "w-1001", "reason": "offer_expired", **extra})


# --- Success ------------------------------------------------------------------------------------------

def test_operations_expire_an_overdue_dispatched_offer(api: TestClient, seeded_database: Database) -> None:
    offer_id = _overdue_offer(api)
    assert _detail(api, offer_id)["expirable"] is True
    response = _expire(api, offer_id)
    assert response.status_code == 200, response.text
    body = response.json()
    # The authoritative re-read, in the Module 50 representation.
    assert {k: body[k] for k in ("id", "job_id", "worker_id", "status", "rejection_reason", "response_at",
                                 "due", "job_status", "job_assigned_worker_id", "rejectable", "expirable")} == {
        "id": offer_id, "job_id": JOB, "worker_id": "w-1001", "status": "expired", "rejection_reason": None,
        "response_at": LATE.isoformat(), "due": False, "job_status": "ready_for_dispatch",
        "job_assigned_worker_id": None, "rejectable": False, "expirable": False,
    }
    offer, job = _row(seeded_database, JobOffer, offer_id), _row(seeded_database, Job, JOB)
    assert offer.status == "expired"
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    assert _detail(api, offer_id) == body


def test_exactly_the_existing_events_with_the_operator_as_requested_by(api: TestClient,
                                                                        seeded_database: Database) -> None:
    offer_id = _overdue_offer(api)
    assert _expire(api, offer_id).status_code == 200
    events = _events(seeded_database)
    assert events[0][:4] == ("offered", "ready_for_dispatch", "offered", "system")  # the dispatch
    # No new event type, actor or offer-level event: the existing expiry writes
    # only `dispatch_reopened` (system); the operator is `requested_by`.
    assert events[1:] == [_reopened(offer_id, requested_by="ops-1")]


@pytest.mark.parametrize("existing_path", ["worker_offer_list", "dispatch_reconciliation"])
def test_identical_to_an_existing_expiry_except_requested_by(api: TestClient, seeded_database: Database,
                                                             existing_path: str) -> None:
    """The same offer row and event as the existing lazy expiry paths,
    the only difference being `requested_by`."""
    offer_id = _overdue_offer(api)
    before = _state(seeded_database)
    assert _expire(api, offer_id).status_code == 200
    ops = (_row(seeded_database, JobOffer, offer_id), _row(seeded_database, Job, JOB), _events(seeded_database))

    # Undo it (test only) and let an existing write path expire it instead.
    with seeded_database.session_factory() as session, session.begin():
        offer = session.get(JobOffer, offer_id)
        job = session.get(Job, JOB)
        assert offer is not None and job is not None
        offer.status, offer.response_at = "pending", None
        job.status = "offered"
        session.query(JobEvent).filter(JobEvent.event_type == "dispatch_reopened").delete()
    # Restored (the ORM stamps `updated_at` with the wall clock, so compare the rest).
    assert [o[:4] for o in _state(seeded_database)[1]] == [o[:4] for o in before[1]]
    assert _state(seeded_database)[2] == before[2]
    if existing_path == "worker_offer_list":
        assert api.get("/api/v1/worker/offers", headers=VENDOR).status_code == 200
    else:
        with seeded_database.session_factory() as session:
            job = session.get(Job, JOB)
            assert job is not None
            assert dispatch_service.DispatchService(session, LATE).reconcile(job) is True
    existing = (_row(seeded_database, JobOffer, offer_id), _row(seeded_database, Job, JOB), _events(seeded_database))

    assert (ops[0].status, str(ops[0].response_at)) == (existing[0].status, str(existing[0].response_at))
    assert (ops[1].status, ops[1].assigned_worker_id) == (existing[1].status, existing[1].assigned_worker_id)
    assert existing[2][1:] == [_reopened(offer_id)]
    assert ops[2][1:] == [_reopened(offer_id, requested_by="ops-1")]


def test_the_server_clock_decides_at_the_existing_boundary(api: TestClient, seeded_database: Database) -> None:
    """`expires_at <= now` (the existing `_expire` condition); nothing the
    client sends changes it."""
    offer_id = _dispatch(api, worker_id="w-1001")["offer"]["id"]
    _at(api, EXPIRES - timedelta(seconds=1))
    assert _detail(api, offer_id)["expirable"] is False
    before = _state(seeded_database)
    forged = {"expires_at": NOW.isoformat(), "now": (NOW + timedelta(days=1)).isoformat(), "due": True,
              "status": "expired", "worker_id": "w-2002", "job_id": "job-1001"}
    _conflict(_expire(api, offer_id, json=forged, headers={**OPS, "Date": "Wed, 01 Jan 2031 00:00:00 GMT"}),
              "This offer has not expired yet.")
    assert _state(seeded_database) == before
    _at(api, EXPIRES)  # exactly at expires_at: due
    assert _detail(api, offer_id)["expirable"] is True
    assert _expire(api, offer_id, json=forged).status_code == 200
    assert _offers(seeded_database) == [("w-1001", "expired")]  # the body selected nothing


# --- No automatic redispatch; previously offered; M49 afterwards ---------------------------------------

def test_nothing_is_redispatched(api: TestClient, seeded_database: Database,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
    _cleaner(seeded_database, "w-3003")  # a fully dispatchable candidate exists
    offer_id = _overdue_offer(api)

    def forbidden(*_: Any, **__: Any) -> None:
        raise AssertionError("expiry must never dispatch")

    for name in ("offer_job", "preview", "load_dispatchable_job", "reconcile"):
        monkeypatch.setattr(dispatch_service.DispatchService, name, forbidden)
    assert _expire(api, offer_id).status_code == 200
    assert _offers(seeded_database) == [("w-1001", "expired")]  # no new offer
    assert [e[0] for e in _events(seeded_database)] == ["offered", "dispatch_reopened"]


def test_explicit_dispatch_still_works_afterwards(api: TestClient, seeded_database: Database) -> None:
    """Module 44/49: the next step is the operator's explicit dispatch."""
    _cleaner(seeded_database, "w-3003")
    offer_id = _overdue_offer(api)
    assert _expire(api, offer_id).status_code == 200
    context = api.get(CONTEXT, headers=OPS).json()
    assert (context["dispatchable"], context["reconciliation_pending"], context["pending_offers"]) == (True, False, [])
    by_id = {c["worker_id"]: c for c in context["candidates"]}
    assert "previously_offered" in by_id["w-1001"]["exclusion_reasons"]
    second = _dispatch(api)
    assert (second["job"]["status"], second["offer"]["worker_id"]) == ("offered", "w-3003")
    assert _offers(seeded_database) == [("w-1001", "expired"), ("w-3003", "pending")]
    # The new offer is not overdue, so it is not expirable.
    assert _detail(api, second["offer"]["id"])["expirable"] is False


def test_dispatch_reconciliation_is_unchanged(api: TestClient, seeded_database: Database) -> None:
    """Module 44 without Module 53: the dispatch write reconciles the overdue
    offer itself (expire + reopen, no `requested_by`) and offers again."""
    _cleaner(seeded_database, "w-3003")
    offer_id = _overdue_offer(api)
    second = _dispatch(api)
    assert second["offer"]["worker_id"] == "w-3003"
    assert _offers(seeded_database) == [("w-1001", "expired"), ("w-3003", "pending")]
    events = _events(seeded_database)
    assert [e[0] for e in events] == ["offered", "dispatch_reopened", "offered"]
    assert events[1] == _reopened(offer_id)


# --- Refusals (nothing written) -----------------------------------------------------------------------

def test_unknown_offer_is_404(api: TestClient, seeded_database: Database) -> None:
    before = _state(seeded_database)
    response = _expire(api, "offer-nope")
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Offer not found."
    assert _state(seeded_database) == before


def test_a_pending_offer_that_is_not_overdue_is_refused(api: TestClient, seeded_database: Database) -> None:
    offer_id = _dispatch(api, worker_id="w-1001")["offer"]["id"]
    detail = _detail(api, offer_id)
    assert (detail["due"], detail["expirable"], detail["rejectable"]) == (False, False, True)
    before = _state(seeded_database)
    error = _conflict(_expire(api, offer_id), "This offer has not expired yet.")
    assert error["details"] == {"offer_status": "pending"}
    assert _state(seeded_database) == before


def test_an_expired_offer_cannot_be_expired_again(api: TestClient, seeded_database: Database) -> None:
    offer_id = _overdue_offer(api)
    assert api.get("/api/v1/worker/offers", headers=VENDOR).status_code == 200  # existing lazy expiry
    before = _state(seeded_database)
    error = _conflict(_expire(api, offer_id), "This offer is already expired.")
    assert error["details"] == {"offer_status": "expired"}
    assert _state(seeded_database) == before


def test_a_second_operations_expiry_is_refused_without_a_duplicate_event(api: TestClient,
                                                                         seeded_database: Database) -> None:
    offer_id = _overdue_offer(api)
    assert _expire(api, offer_id).status_code == 200
    before = _state(seeded_database)
    _conflict(_expire(api, offer_id, headers=OPS_2), "This offer is already expired.")
    assert _state(seeded_database) == before
    assert [e[0] for e in _events(seeded_database)] == ["offered", "dispatch_reopened"]


def test_an_accepted_offer_cannot_be_expired(api: TestClient, seeded_database: Database) -> None:
    offer_id = _dispatch(api, worker_id="w-1001")["offer"]["id"]
    assert api.post(f"/api/v1/worker/offers/{offer_id}/accept", headers=VENDOR).status_code == 200
    _at(api, LATE)
    assert _detail(api, offer_id)["expirable"] is False
    before = _state(seeded_database)
    error = _conflict(_expire(api, offer_id), "This job is no longer awaiting this worker's acceptance.")
    assert error["details"] == {"current_status": "accepted"}
    assert _state(seeded_database) == before


def test_a_rejected_offer_cannot_be_expired(api: TestClient, seeded_database: Database) -> None:
    offer_id = _dispatch(api, worker_id="w-1001")["offer"]["id"]
    assert api.post(f"/api/v1/worker/offers/{offer_id}/reject", headers=VENDOR,
                    json={"reason": "Too far"}).status_code == 200
    _at(api, LATE)
    assert _detail(api, offer_id)["expirable"] is False
    before = _state(seeded_database)
    error = _conflict(_expire(api, offer_id), "This offer is already rejected.")
    assert error["details"] == {"offer_status": "rejected"}
    assert _state(seeded_database) == before


def test_a_cancelled_offer_cannot_be_expired(api: TestClient, seeded_database: Database) -> None:
    """No current flow writes `cancelled`; the row is constructed to prove the refusal."""
    _write(seeded_database, JobOffer(id="offer-cancelled", job_id=JOB, worker_id="w-1001", offered_at=NOW,
                                     expires_at=EXPIRES, status="cancelled", priority="normal"))
    _at(api, LATE)
    assert _detail(api, "offer-cancelled")["expirable"] is False
    before = _state(seeded_database)
    _conflict(_expire(api, "offer-cancelled"), "This offer is already cancelled.")
    assert _state(seeded_database) == before


@pytest.mark.parametrize("offer_id, job_id", [("offer-1001", "job-1001"), ("offer-1003", "job-1003")])
def test_overdue_pre_assigned_work_is_never_expired_or_released(api: TestClient, seeded_database: Database,
                                                                monkeypatch: pytest.MonkeyPatch,
                                                                offer_id: str, job_id: str) -> None:
    """Seeded pre-assigned jobs (OFFERED, assigned to w-1001, pending offer),
    overdue: no worker is unassigned and the Module 43 release is not used."""
    def forbidden(*_: Any, **__: Any) -> None:
        raise AssertionError("Module 53 must never release pre-assigned work")

    monkeypatch.setattr(release_module, "release_preassigned_assignment", forbidden)
    _at(api, datetime.now(UTC) + timedelta(days=30))
    detail = _detail(api, offer_id)
    assert (detail["due"], detail["expirable"]) == (True, False)
    before = _state(seeded_database)
    error = _conflict(_expire(api, offer_id), "Pre-assigned work has no supported operations action.")
    assert error["details"] == {"work_type": "pre_assigned", "current_status": "offered"}
    assert _state(seeded_database) == before
    assert _row(seeded_database, JobOffer, offer_id).status == "pending"
    job = _row(seeded_database, Job, job_id)
    assert (job.status, job.assigned_worker_id) == ("offered", "w-1001")


def test_an_offer_whose_job_is_already_ready_for_dispatch_is_refused(api: TestClient,
                                                                     seeded_database: Database) -> None:
    """A pending offer whose (unassigned) job is no longer OFFERED — constructed: no flow produces it."""
    offer_id = _overdue_offer(api)
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.status = "ready_for_dispatch"
    assert _detail(api, offer_id)["expirable"] is False
    before = _state(seeded_database)
    error = _conflict(_expire(api, offer_id), "This job is no longer available.")
    assert error["details"] == {"current_status": "ready_for_dispatch"}
    assert _state(seeded_database) == before


def test_an_offer_whose_job_was_given_to_another_worker_is_refused(api: TestClient,
                                                                   seeded_database: Database) -> None:
    """Constructed: the job is assigned to someone else while this offer is still pending."""
    offer_id = _overdue_offer(api)
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.status, job.assigned_worker_id = "accepted", "w-2002"
    before = _state(seeded_database)
    error = _conflict(_expire(api, offer_id), "This job is no longer awaiting this worker's acceptance.")
    assert error["details"] == {"current_status": "accepted"}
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
def test_only_operations_can_expire(api: TestClient, seeded_database: Database, headers: dict[str, str],
                                    status: int) -> None:
    offer_id = _overdue_offer(api)
    before = _state(seeded_database)
    response = _expire(api, offer_id, headers=headers)
    assert response.status_code == status
    assert response.json()["error"]["code"] == ("forbidden" if status == 403 else "unauthorized")
    assert _state(seeded_database) == before


@pytest.mark.parametrize("method", ["get", "put", "patch", "delete"])
def test_only_post_is_routed(api: TestClient, method: str) -> None:
    assert getattr(api, method)(f"{ROOT}/offer-1001/expire", headers=OPS).status_code == 405


# --- Reads stay read-only -------------------------------------------------------------------------------

def test_viewing_an_expirable_offer_changes_nothing(api: TestClient, seeded_database: Database) -> None:
    offer_id = _overdue_offer(api)
    before = _state(seeded_database)
    statements: list[str] = []

    def capture(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(seeded_database.engine, "before_cursor_execute", capture)
    try:
        for path in (f"{ROOT}/{offer_id}", ROOT, f"{ROOT}?status=pending", CONTEXT):
            assert api.get(path, headers=OPS).status_code == 200
    finally:
        event.remove(seeded_database.engine, "before_cursor_execute", capture)
    assert statements and [s for s in statements if not s.upper().startswith("SELECT")] == []
    assert _state(seeded_database) == before
    assert _row(seeded_database, JobOffer, offer_id).status == "pending"  # only the explicit POST expires it
    assert _expire(api, offer_id).status_code == 200
    assert _row(seeded_database, JobOffer, offer_id).status == "expired"


def test_expirable_is_true_only_for_overdue_dispatched_pending_offers(api: TestClient,
                                                                      seeded_database: Database) -> None:
    offer_id = _overdue_offer(api)
    items = {o["id"]: o for o in api.get(ROOT, headers=OPS).json()["items"]}
    assert items[offer_id]["expirable"] is True
    # The seeded pre-assigned offers are overdue at LATE too (due), but never expirable.
    assert {o["expirable"] for k, o in items.items() if k != offer_id} == {False}


# --- Atomicity ------------------------------------------------------------------------------------------

def test_a_failure_after_the_offer_update_rolls_everything_back(api: TestClient, seeded_database: Database,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """Offer EXPIRED in the session, then the reopen fails: the request's one
    transaction rolls back — offer PENDING, job OFFERED, no event."""
    offer_id = _overdue_offer(api)
    before = _state(seeded_database)

    def broken(*_: Any, **__: Any) -> bool:
        raise RuntimeError("simulated failure inside the expiry")

    monkeypatch.setattr(offer_service, "reopen_for_dispatch", broken)
    response = _expire(api, offer_id)
    assert response.status_code == 500
    assert "Traceback" not in response.text
    assert _state(seeded_database) == before
    assert _row(seeded_database, JobOffer, offer_id).status == "pending"
    assert _row(seeded_database, Job, JOB).status == "offered"


def test_a_reopen_that_loses_its_race_rolls_the_expiry_back(api: TestClient, seeded_database: Database,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """`_expire` tolerates a reopen that changes nothing (its lazy callers
    must); the explicit command does not: 409, and the offer stays PENDING."""
    offer_id = _overdue_offer(api)
    before = _state(seeded_database)
    monkeypatch.setattr(offer_service, "reopen_for_dispatch", lambda *_, **__: False)
    error = _conflict(_expire(api, offer_id), "This job was changed by another request.")
    assert error["details"] == {"current_status": "offered"}
    assert _state(seeded_database) == before


# --- Concurrency ----------------------------------------------------------------------------------------

def _race(monkeypatch: pytest.MonkeyPatch, competitor: Any) -> None:
    """Runs `competitor` (committed in its own session) after this request's
    checks pass and before its guarded write."""
    original = offer_service.expire_due_offer
    pending = [competitor]  # once: a competing Operations expiry goes through this same function

    def racing(*args: Any, **kwargs: Any) -> Any:
        if pending:
            pending.pop()()
        return original(*args, **kwargs)

    monkeypatch.setattr(offer_service, "expire_due_offer", racing)


def _worker_call(db: Database, call: Any) -> Any:
    with db.session_factory() as session:
        try:
            result = call(session)
            session.commit()
            return result
        except offer_service.ApiError as error:
            session.rollback()
            return error


def test_two_operators_expiring_the_same_offer(api: TestClient, seeded_database: Database,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    offer_id = _overdue_offer(api)
    original = offer_service.expire_dispatched_offer

    def other_operator() -> None:
        with seeded_database.session_factory() as session, session.begin():
            original(session, offer_id, "ops-2", LATE)

    _race(monkeypatch, other_operator)
    _conflict(_expire(api, offer_id), "This offer was changed by another request.")
    # Exactly one expiry, by the operator who won; one reopen; no second offer.
    assert _events(seeded_database)[1:] == [_reopened(offer_id, requested_by="ops-2")]
    assert _offers(seeded_database) == [("w-1001", "expired")]
    assert _row(seeded_database, Job, JOB).status == "ready_for_dispatch"


def test_the_worker_accepting_first_cannot_accept_an_overdue_offer(api: TestClient, seeded_database: Database,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's acceptance applies the existing lazy expiry first, so its
    request is the one that expires the offer (and 409s); Operations loses."""
    offer_id = _overdue_offer(api)
    outcome: list[Any] = []
    _race(monkeypatch, lambda: outcome.append(_worker_call(
        seeded_database, lambda s: offer_service.accept_offer(s, offer_id, _identity(), LATE))))
    _conflict(_expire(api, offer_id), "This offer was changed by another request.")
    assert (outcome[0].code, outcome[0].message) == ("conflict", "This offer has expired.")
    assert _offers(seeded_database) == [("w-1001", "expired")]
    job = _row(seeded_database, Job, JOB)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    assert _events(seeded_database)[1:] == [_reopened(offer_id)]  # the worker's lazy expiry, once


def test_operations_first_then_the_worker_accepts(api: TestClient, seeded_database: Database) -> None:
    offer_id = _overdue_offer(api)
    assert _expire(api, offer_id).status_code == 200
    response = api.post(f"/api/v1/worker/offers/{offer_id}/accept", headers=VENDOR)
    _conflict(response, "This offer has expired.")
    job = _row(seeded_database, Job, JOB)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    assert [e[0] for e in _events(seeded_database)] == ["offered", "dispatch_reopened"]


def test_the_worker_rejecting_first(api: TestClient, seeded_database: Database,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    offer_id = _overdue_offer(api)
    outcome: list[Any] = []
    _race(monkeypatch, lambda: outcome.append(_worker_call(
        seeded_database, lambda s: offer_service.reject_offer(s, offer_id, _identity(), "Too far", LATE))))
    _conflict(_expire(api, offer_id), "This offer was changed by another request.")
    assert (outcome[0].code, outcome[0].message) == ("conflict", "This offer has expired.")
    assert _offers(seeded_database) == [("w-1001", "expired")]
    assert _events(seeded_database)[1:] == [_reopened(offer_id)]  # no offer_rejected


def test_operations_first_then_the_worker_rejects(api: TestClient, seeded_database: Database) -> None:
    offer_id = _overdue_offer(api)
    assert _expire(api, offer_id).status_code == 200
    response = api.post(f"/api/v1/worker/offers/{offer_id}/reject", headers=VENDOR, json={"reason": "Too far"})
    _conflict(response, "This offer has expired.")
    assert [e[0] for e in _events(seeded_database)] == ["offered", "dispatch_reopened"]


def test_dispatch_reconciliation_first(api: TestClient, seeded_database: Database,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    offer_id = _overdue_offer(api)

    def reconcile() -> None:
        with seeded_database.session_factory() as session:
            job = session.get(Job, JOB)
            assert job is not None
            assert dispatch_service.DispatchService(session, LATE).reconcile(job) is True  # commits

    _race(monkeypatch, reconcile)
    _conflict(_expire(api, offer_id), "This offer was changed by another request.")
    assert _events(seeded_database)[1:] == [_reopened(offer_id)]  # reconciliation's, once
    assert _offers(seeded_database) == [("w-1001", "expired")]
    assert _row(seeded_database, Job, JOB).status == "ready_for_dispatch"


def test_operations_first_then_dispatch_reconciliation(api: TestClient, seeded_database: Database) -> None:
    offer_id = _overdue_offer(api)
    assert _expire(api, offer_id).status_code == 200
    with seeded_database.session_factory() as session:
        job = session.get(Job, JOB)
        assert job is not None
        assert dispatch_service.DispatchService(session, LATE).reconcile(job) is False  # nothing left to do
    assert _events(seeded_database)[1:] == [_reopened(offer_id, requested_by="ops-1")]


def test_worker_rejection_and_m51_are_unchanged(api: TestClient, seeded_database: Database) -> None:
    """The shared code paths keep their own behaviour (Modules 29 / 51)."""
    offer_id = _dispatch(api, worker_id="w-1001")["offer"]["id"]
    response = api.post(f"{ROOT}/{offer_id}/reject", headers=OPS, json={"reason": "No answer"})
    assert response.status_code == 200
    assert response.json()["expirable"] is False
    assert _events(seeded_database)[2] == ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None,
                                           {"offer_id": offer_id, "worker_id": "w-1001",
                                            "reason": "offer_rejected"})
