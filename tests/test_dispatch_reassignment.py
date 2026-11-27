"""Module 29: a rejected or expired offer makes the job dispatchable again;
the next dispatch request offers it to the next candidate, never to a
worker who already rejected it or let it expire. One request, one offer.

Setup: job-1005 (Cleaning, READY_FOR_DISPATCH). Three extra dispatchable
cleaners w-3003, w-4004, w-5005 (no workload) rank ahead of the seeded
w-1001 in that order; w-1001 is made unavailable so they are the only
candidates."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch.ranking import foundation_rank
from app.dispatch.service import DispatchService
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.workers.models import Worker
from tests.conftest import bearer, schedule_every_day

OPS = bearer("dev-operations:ops-1")
JOB = "job-1005"
OFFER = f"/api/v1/dev/dispatch/jobs/{JOB}/offer"
PREVIEW = f"/api/v1/dev/dispatch/jobs/{JOB}/preview"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
W3, W4, W5 = "w-3003", "w-4004", "w-5005"


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    _at(api, NOW)
    for worker_id in (W3, W4, W5):
        _cleaner(seeded_database, worker_id)
    with seeded_database.session_factory() as session, session.begin():
        session.merge(WorkerAvailability(worker_id="w-1001", status="unavailable"))
    schedule_every_day(seeded_database, W3, W4, W5, "w-1001", "w-2002")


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


def _token(worker_id: str) -> dict[str, str]:
    return bearer(f"dev:{worker_id}:employee")


def _dispatch(api: TestClient, minutes: int = 30, **extra: Any) -> Any:
    return api.post(OFFER, headers=OPS, json={"valid_for_minutes": minutes, **extra})


def _offer_to(api: TestClient, expected_worker: str, minutes: int = 30) -> str:
    response = _dispatch(api, minutes)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["offer"]["worker_id"] == expected_worker
    assert body["job"]["status"] == "offered"
    return body["offer"]["id"]


def _reject(api: TestClient, offer_id: str, worker_id: str) -> Any:
    return api.post(f"/api/v1/worker/offers/{offer_id}/reject", headers=_token(worker_id), json={"reason": "Too far"})


def _job(db: Database, job_id: str = JOB) -> Job:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        return job


def _offers(db: Database) -> list[tuple[str, str]]:
    with db.session_factory() as session:
        return [(o.worker_id, o.status) for o in session.scalars(
            select(JobOffer).where(JobOffer.job_id == JOB).order_by(JobOffer.offered_at, JobOffer.created_at))]


def _pending(db: Database) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(JobOffer).where(
            JobOffer.job_id == JOB, JobOffer.status == "pending")) or 0


def _events(db: Database) -> list[JobEvent]:
    with db.session_factory() as session:
        return list(session.scalars(select(JobEvent).where(JobEvent.job_id == JOB).order_by(JobEvent.id)))


def _trail(db: Database) -> list[tuple[str, str | None, str | None, str, str | None]]:
    return [(e.event_type, e.from_status, e.to_status, e.actor_type, e.actor_id) for e in _events(db)]


def _candidate(api: TestClient, worker_id: str) -> dict[str, Any]:
    response = api.post(PREVIEW, headers=OPS)
    assert response.status_code == 200, response.text
    return {c["worker_id"]: c for c in response.json()["candidates"]}[worker_id]


# --- Rejection ---------------------------------------------------------------------------


def test_rejection_reopens_the_job_and_the_next_candidate_gets_it(api: TestClient,
                                                                   seeded_database: Database) -> None:
    first = _offer_to(api, W3)
    assert _reject(api, first, W3).status_code == 200

    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    assert _candidate(api, W3)["exclusion_reasons"] == ["previously_offered"]
    assert _candidate(api, W4)["exclusion_reasons"] == []

    second = _offer_to(api, W4)
    assert second != first
    assert _offers(seeded_database) == [(W3, "rejected"), (W4, "pending")]


def test_rejection_audit_trail(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer_to(api, W3)
    _reject(api, offer_id, W3)
    _offer_to(api, W4)
    assert _trail(seeded_database) == [
        ("offered", "ready_for_dispatch", "offered", "system", None),
        ("offer_rejected", None, None, "worker", W3),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None),
        ("offered", "ready_for_dispatch", "offered", "system", None),
    ]
    reopened = _events(seeded_database)[2]
    assert reopened.details == {"offer_id": offer_id, "worker_id": W3, "reason": "offer_rejected"}


def test_a_refused_rejection_writes_no_event(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer_to(api, W3)
    _reject(api, offer_id, W3)
    before = len(_events(seeded_database))
    assert _reject(api, offer_id, W3).status_code == 409  # already rejected
    assert _reject(api, offer_id, W4).status_code == 403  # not theirs
    assert len(_events(seeded_database)) == before


def test_another_worker_cannot_reject_the_offer(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer_to(api, W3)
    assert _reject(api, offer_id, W4).status_code == 403
    assert _job(seeded_database).status == "offered"
    assert _offers(seeded_database) == [(W3, "pending")]


# --- Expiry ------------------------------------------------------------------------------


def test_expiry_is_reconciled_when_dispatch_is_requested(api: TestClient, seeded_database: Database) -> None:
    first = _offer_to(api, W3, minutes=30)
    _at(api, NOW + timedelta(minutes=31))  # no worker action at all
    _offer_to(api, W4)
    assert _offers(seeded_database) == [(W3, "expired"), (W4, "pending")]
    reopened = [e for e in _events(seeded_database) if e.event_type == "dispatch_reopened"]
    assert [(e.actor_type, e.details) for e in reopened] == [
        ("system", {"offer_id": first, "worker_id": W3, "reason": "offer_expired"})]


def test_an_offer_is_live_until_its_expiry(api: TestClient, seeded_database: Database) -> None:
    _offer_to(api, W3, minutes=30)
    _at(api, NOW + timedelta(minutes=29))
    assert _dispatch(api).status_code == 409
    assert _offers(seeded_database) == [(W3, "pending")]


def test_expiry_is_reconciled_when_the_worker_reads_offers(api: TestClient, seeded_database: Database) -> None:
    _offer_to(api, W3, minutes=30)
    _at(api, NOW + timedelta(hours=1))
    [offer] = [o for o in api.get("/api/v1/worker/offers", headers=_token(W3)).json()["items"] if o["job_id"] == JOB]
    assert offer["status"] == "expired"
    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)


def test_accepting_an_expired_offer_reopens_the_job(api: TestClient, seeded_database: Database) -> None:
    offer_id = _offer_to(api, W3, minutes=30)
    _at(api, NOW + timedelta(hours=1))
    assert api.post(f"/api/v1/worker/offers/{offer_id}/accept", headers=_token(W3)).status_code == 409
    assert _job(seeded_database).status == "ready_for_dispatch"
    assert _offers(seeded_database) == [(W3, "expired")]


def test_preview_reconciles_expiry_and_excludes_the_expired_worker(api: TestClient,
                                                                   seeded_database: Database) -> None:
    _offer_to(api, W3, minutes=30)
    _at(api, NOW + timedelta(hours=1))
    assert _candidate(api, W3)["exclusion_reasons"] == ["previously_offered"]
    assert _job(seeded_database).status == "ready_for_dispatch"


# --- Multiple attempts ----------------------------------------------------------------------


def test_reject_reject_then_third_candidate(api: TestClient, seeded_database: Database) -> None:
    _reject(api, _offer_to(api, W3), W3)
    _reject(api, _offer_to(api, W4), W4)
    _offer_to(api, W5)
    assert _offers(seeded_database) == [(W3, "rejected"), (W4, "rejected"), (W5, "pending")]


def test_reject_expire_then_third_candidate(api: TestClient, seeded_database: Database) -> None:
    _reject(api, _offer_to(api, W3), W3)
    _offer_to(api, W4, minutes=10)
    _at(api, NOW + timedelta(minutes=11))
    _offer_to(api, W5)
    assert _offers(seeded_database) == [(W3, "rejected"), (W4, "expired"), (W5, "pending")]
    statuses = [(e.from_status, e.to_status) for e in _events(seeded_database) if e.from_status]
    assert statuses == [("ready_for_dispatch", "offered"), ("offered", "ready_for_dispatch")] * 2 + [
        ("ready_for_dispatch", "offered")]


def test_an_explicitly_chosen_previous_candidate_is_refused(api: TestClient, seeded_database: Database) -> None:
    _reject(api, _offer_to(api, W3), W3)
    response = _dispatch(api, worker_id=W3)
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"exclusion_reasons": ["previously_offered"]}
    assert _offer_to(api, W4)


def test_exclusion_is_per_job(api: TestClient, seeded_database: Database) -> None:
    _reject(api, _offer_to(api, W3), W3)
    with seeded_database.session_factory() as session, session.begin():
        session.add(Job(id="job-2000", assigned_worker_id=None, customer_name="C", service_category="Cleaning",
                        package_name="P", address="A", area="B", latitude=0.0, longitude=0.0, scheduled_at=NOW,
                        estimated_duration_minutes=60, priority="normal", status="ready_for_dispatch"))
    other = {c["worker_id"]: c for c in api.post("/api/v1/dev/dispatch/jobs/job-2000/preview",
                                                 headers=OPS).json()["candidates"]}
    assert other[W3]["exclusion_reasons"] == []


# --- No candidates -----------------------------------------------------------------------


def test_exhausted_candidates_is_a_deterministic_no_candidate_result(api: TestClient,
                                                                     seeded_database: Database) -> None:
    for worker_id in (W3, W4, W5):
        _reject(api, _offer_to(api, worker_id), worker_id)
    events, offers = len(_events(seeded_database)), _offers(seeded_database)

    for _ in range(2):
        response = _dispatch(api)
        assert response.status_code == 409
        error = response.json()["error"]
        assert (error["code"], error["details"]) == (
            "conflict", {"reason": "no_candidate_available", "previously_offered": [W3, W4, W5]})

    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    assert _offers(seeded_database) == offers  # no extra offer
    assert len(_events(seeded_database)) == events  # no false events


def test_expiry_found_by_a_failing_dispatch_still_holds(api: TestClient, seeded_database: Database) -> None:
    """The last candidate's offer expires; the dispatch that discovers it
    finds nobody left. The expiry and reopening are facts and are kept; no
    offer or OFFERED event is written."""
    _reject(api, _offer_to(api, W3), W3)
    _reject(api, _offer_to(api, W4), W4)
    _offer_to(api, W5, minutes=10)
    _at(api, NOW + timedelta(minutes=11))
    assert _dispatch(api).status_code == 409
    assert _offers(seeded_database)[-1] == (W5, "expired")
    assert _job(seeded_database).status == "ready_for_dispatch"
    assert _trail(seeded_database)[-1][:3] == ("dispatch_reopened", "offered", "ready_for_dispatch")


# --- One pending offer per job ---------------------------------------------------------------


def test_a_pending_offer_blocks_further_dispatch(api: TestClient, seeded_database: Database) -> None:
    _offer_to(api, W3)
    events = len(_events(seeded_database))
    for body in ({}, {"worker_id": W4}):
        assert _dispatch(api, **body).status_code == 409
    assert _offers(seeded_database) == [(W3, "pending")]
    assert len(_events(seeded_database)) == events


def test_database_allows_only_one_pending_offer_per_job(api: TestClient, seeded_database: Database) -> None:
    _offer_to(api, W3)
    with seeded_database.session_factory() as session:
        session.add(JobOffer(id="offer-second", job_id=JOB, worker_id=W4, offered_at=NOW,
                             expires_at=NOW + timedelta(minutes=30), status="pending", priority="normal"))
        with pytest.raises(IntegrityError):
            session.commit()


def test_concurrent_dispatch_creates_one_offer(api: TestClient, seeded_database: Database) -> None:
    """A competing dispatch lands between this request's candidate ranking
    and its write: the guarded READY_FOR_DISPATCH -> OFFERED update matches
    nothing, so this one is a 409 and writes nothing."""

    def racing_ranker(candidates: Any) -> Any:
        assert api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30}).status_code == 200
        return foundation_rank(candidates)

    with seeded_database.session_factory() as session:
        service = DispatchService(session, NOW, ranker=racing_ranker)
        with pytest.raises(Exception) as raised:
            service.offer_job(JOB, valid_for=timedelta(minutes=30))
        session.rollback()
    assert getattr(raised.value, "status_code", None) == 409
    assert _pending(seeded_database) == 1
    assert [e.event_type for e in _events(seeded_database)] == ["offered"]


# --- Acceptance ----------------------------------------------------------------------------


def test_second_candidate_accepts_and_the_job_is_theirs(api: TestClient, seeded_database: Database) -> None:
    first = _offer_to(api, W3)
    _reject(api, first, W3)
    second = _offer_to(api, W4)

    response = api.post(f"/api/v1/worker/offers/{second}/accept", headers=_token(W4))
    assert response.status_code == 200, response.text
    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("accepted", W4)
    assert _trail(seeded_database)[-1] == ("accepted", "offered", "accepted", "worker", W4)

    # Nothing else can take it now.
    assert api.post(f"/api/v1/worker/offers/{first}/accept", headers=_token(W3)).status_code == 409
    assert _dispatch(api).status_code == 409
    assert _offers(seeded_database) == [(W3, "rejected"), (W4, "accepted")]
    assert _job(seeded_database).assigned_worker_id == W4


def test_accepting_worker_sees_only_their_own_offer_history(api: TestClient, seeded_database: Database) -> None:
    _reject(api, _offer_to(api, W3), W3)
    second = _offer_to(api, W4)
    api.post(f"/api/v1/worker/offers/{second}/accept", headers=_token(W4))

    items = api.get(f"/api/v1/worker/jobs/{JOB}/events", headers=_token(W4)).json()["items"]
    assert [(e["event_type"], e["from_status"], e["to_status"]) for e in items] == [
        ("offered", "ready_for_dispatch", "offered"), ("accepted", "offered", "accepted")]
    assert all(W3 not in str(e) for e in items)
    assert len(_events(seeded_database)) == 5  # the full trail is still stored


def test_accepting_worker_never_sees_an_earlier_workers_expiry(api: TestClient, seeded_database: Database) -> None:
    """Module 29 privacy rule: no other worker's id, offer or expiry reaches
    the history; the worker's own offer events stay complete."""
    first = _offer_to(api, W3, minutes=30)
    _at(api, NOW + timedelta(minutes=31))
    second = _offer_to(api, W4)
    api.post(f"/api/v1/worker/offers/{second}/accept", headers=_token(W4))

    items = api.get(f"/api/v1/worker/jobs/{JOB}/events", headers=_token(W4)).json()["items"]
    assert [(e["event_type"], (e["metadata"] or {}).get("offer_id")) for e in items] == [
        ("offered", second), ("accepted", second)]
    assert items[0]["metadata"]["worker_id"] == W4
    assert all(W3 not in str(e) and first not in str(e) and "offer_expired" not in str(e) for e in items)
    assert [e.event_type for e in _events(seeded_database)] == [
        "offered", "dispatch_reopened", "offered", "accepted"]  # stored in full


def test_a_worker_offer_list_shows_only_their_own_offers_of_the_job(api: TestClient,
                                                                   seeded_database: Database) -> None:
    first = _offer_to(api, W3)
    _reject(api, first, W3)
    _offer_to(api, W4)
    assert [o["id"] for o in api.get("/api/v1/worker/offers", headers=_token(W3)).json()["items"]
            if o["job_id"] == JOB] == [first]


def test_the_rejecting_worker_cannot_see_the_job(api: TestClient) -> None:
    _reject(api, _offer_to(api, W3), W3)
    second = _offer_to(api, W4)
    api.post(f"/api/v1/worker/offers/{second}/accept", headers=_token(W4))
    assert api.get(f"/api/v1/worker/jobs/{JOB}", headers=_token(W3)).status_code == 403
    assert [o["id"] for o in api.get("/api/v1/worker/offers", headers=_token(W3)).json()["items"]
            if o["job_id"] == JOB] != [second]


# --- Auth ------------------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["dev:w-3003:employee", "dev:w-1001:vendor_worker", "dev-customer:job-1005",
                                   "dev-quality:qa-1"])
def test_only_operations_can_dispatch(api: TestClient, seeded_database: Database, token: str) -> None:
    response = api.post(OFFER, headers=bearer(token), json={"valid_for_minutes": 30})
    assert response.status_code == 403
    assert _offers(seeded_database) == []
    assert _job(seeded_database).status == "ready_for_dispatch"


def test_dispatch_needs_a_token(api: TestClient) -> None:
    assert api.post(OFFER, json={"valid_for_minutes": 30}).status_code == 401


# --- State left by earlier modules ----------------------------------------------------------


def test_an_offered_job_with_only_closed_offers_is_reopened_on_dispatch(api: TestClient,
                                                                        seeded_database: Database) -> None:
    """A job left OFFERED by a rejection from before reassignment existed."""
    with seeded_database.session_factory() as session, session.begin():
        session.get(Job, JOB).status = "offered"  # type: ignore[union-attr]
        session.add(JobOffer(id="offer-old", job_id=JOB, worker_id=W3, offered_at=NOW - timedelta(hours=1),
                             expires_at=NOW + timedelta(hours=1), status="rejected", priority="normal",
                             response_at=NOW - timedelta(minutes=30), rejection_reason="Busy"))
    _offer_to(api, W4)
    reopened = [e for e in _events(seeded_database) if e.event_type == "dispatch_reopened"]
    assert [e.details for e in reopened] == [{"offer_id": "offer-old", "worker_id": W3, "reason": "offer_rejected"}]


def test_a_pre_assigned_offer_rejection_keeps_module_22_behaviour(api: TestClient,
                                                                  seeded_database: Database) -> None:
    """Seed job-1001 was offered to its pre-assigned worker; it is not a
    dispatched job and is not reopened."""
    _at(api, datetime.now(UTC))  # the seed offer's expiry is relative to real time
    response = api.post("/api/v1/worker/offers/offer-1001/reject", headers=bearer("dev:w-1001:vendor_worker"),
                        json={"reason": "Too far"})
    assert response.status_code == 200
    job = _job(seeded_database, "job-1001")
    assert (job.status, job.assigned_worker_id) == ("offered", "w-1001")
    with seeded_database.session_factory() as session:
        assert not session.scalar(select(func.count()).select_from(JobEvent).where(
            JobEvent.job_id == "job-1001", JobEvent.event_type == "dispatch_reopened"))
