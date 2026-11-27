from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.clock import get_now
from app.db.session import Database
from app.jobs.models import Job
from app.offers import service
from app.offers.models import JobOffer
from tests.conftest import EMPLOYEE, VENDOR

# Module 39: accepting the seeded pre-assigned jobs needs a covering schedule.
pytestmark = pytest.mark.usefixtures("scheduled_seed_workers")

OFFERS = "/api/v1/worker/offers"


def _offer(db: Database, offer_id: str) -> JobOffer:
    with db.session_factory() as session:
        offer = session.get(JobOffer, offer_id)
        assert offer is not None
        session.expunge(offer)
        return offer


def _job(db: Database, job_id: str = "job-1001") -> Job:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        session.expunge(job)
        return job


def _code(response) -> str:  # type: ignore[no-untyped-def]
    return response.json()["error"]["code"]


def _advance_server_clock(api: TestClient, by: timedelta) -> None:
    api.app.dependency_overrides[get_now] = lambda: datetime.now(UTC) + by  # type: ignore[attr-defined]


# --- list / detail / ownership -----------------------------------------------


def test_list_returns_only_my_offers_newest_first(api: TestClient) -> None:
    response = api.get(OFFERS, headers=VENDOR)
    assert response.status_code == 200
    items = response.json()["items"]
    assert [o["id"] for o in items] == ["offer-1001", "offer-1003"]
    assert set(items[0]) == {
        "id", "job_id", "worker_id", "offered_at", "expires_at", "status", "priority",
        "response_at", "rejection_reason",
        "job_summary",  # Instant contract v1 (tests/test_offer_job_summary.py)
    }
    assert [o["id"] for o in api.get(OFFERS, headers=EMPLOYEE).json()["items"]] == ["offer-1002"]


def test_list_can_filter_by_status(api: TestClient) -> None:
    api.post(f"{OFFERS}/offer-1003/reject", headers=VENDOR, json={"reason": "Too far"})
    pending = api.get(OFFERS, headers=VENDOR, params={"status": "pending"}).json()["items"]
    assert [o["id"] for o in pending] == ["offer-1001"]
    assert api.get(OFFERS, headers=VENDOR, params={"status": "bogus"}).status_code == 422


def test_offer_detail_and_ownership(api: TestClient) -> None:
    assert api.get(f"{OFFERS}/offer-1001", headers=VENDOR).json()["job_id"] == "job-1001"
    other = api.get(f"{OFFERS}/offer-1002", headers=VENDOR)
    assert other.status_code == 403
    assert "job-1002" not in other.text
    assert api.get(f"{OFFERS}/offer-nope", headers=VENDOR).status_code == 404


@pytest.mark.parametrize(
    ("method", "path"),
    [("get", OFFERS), ("get", f"{OFFERS}/offer-1001"), ("post", f"{OFFERS}/offer-1001/accept"),
     ("post", f"{OFFERS}/offer-1001/reject")],
)
def test_offers_require_authentication(api: TestClient, method: str, path: str) -> None:
    assert getattr(api, method)(path).status_code == 401


def test_cannot_accept_or_reject_another_workers_offer(api: TestClient, seeded_database: Database) -> None:
    assert api.post(f"{OFFERS}/offer-1001/accept", headers=EMPLOYEE).status_code == 403
    assert api.post(f"{OFFERS}/offer-1001/reject", headers=EMPLOYEE, json={"reason": "x"}).status_code == 403
    assert _offer(seeded_database, "offer-1001").status == "pending"
    assert _job(seeded_database).status == "offered"


# --- accept -----------------------------------------------------------------------


def test_accept_offer_accepts_the_existing_job_without_duplicating_it(
    api: TestClient, seeded_database: Database
) -> None:
    with seeded_database.session_factory() as session:
        jobs_before = session.scalar(select(func.count()).select_from(Job))

    response = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "accepted"
    assert body["response_at"] is not None

    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("accepted", "w-1001")
    with seeded_database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == jobs_before

    # T-M2b (contract E-53): accepting an offer the same partner already accepted is the SAME result, not a conflict.
    again = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert again.status_code == 200 and again.json() == body


def test_competing_acceptance_for_the_same_job_is_a_conflict(
    api: TestClient, seeded_database: Database
) -> None:
    now = datetime.now(UTC)

    def rival_offer() -> JobOffer:
        return JobOffer(id="offer-rival", job_id="job-1001", worker_id="w-2002",
                        offered_at=now - timedelta(minutes=1), expires_at=now + timedelta(hours=1),
                        status="pending", priority="normal")

    # While offer-1001 is live, a second pending offer for job-1001 cannot
    # even be stored (one pending offer per job, Module 29).
    with seeded_database.session_factory() as session:
        session.add(rival_offer())
        with pytest.raises(IntegrityError):
            session.commit()

    assert api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR).status_code == 200
    # A stray offer for the now-taken job still cannot be accepted.
    with seeded_database.session_factory() as session, session.begin():
        session.add(rival_offer())
    rival = api.post(f"{OFFERS}/offer-rival/accept", headers=EMPLOYEE)
    assert rival.status_code == 409
    assert _code(rival) == "conflict"

    assert _offer(seeded_database, "offer-rival").status == "pending"  # nothing written
    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("accepted", "w-1001")


def test_offer_for_a_job_already_past_offered_is_a_conflict(api: TestClient, seeded_database: Database) -> None:
    assert api.post("/api/v1/worker/jobs/job-1001/accept", headers=VENDOR).status_code == 200
    response = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert response.status_code == 409
    assert _offer(seeded_database, "offer-1001").status == "pending"


def test_offer_and_job_update_are_atomic(
    api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the offer write fails after the job write, the job write is undone."""
    with seeded_database.session_factory() as session, session.begin():
        offer = session.get(JobOffer, "offer-1001")
        assert offer is not None
        offer.status, offer.response_at, offer.rejection_reason = "rejected", datetime.now(UTC), "x"
    # Simulate the offer changing between the pending check and the write.
    monkeypatch.setattr(service, "_require_pending", lambda db, offer: None)

    response = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert response.status_code == 409
    assert _job(seeded_database).status == "offered"
    assert _offer(seeded_database, "offer-1001").status == "rejected"


# --- reject ----------------------------------------------------------------------


@pytest.mark.parametrize("body", [None, {}, {"reason": ""}, {"reason": "   "}, {"reason": "x" * 501}])
def test_reject_requires_a_valid_reason(api: TestClient, seeded_database: Database, body: object) -> None:
    response = api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json=body)
    assert response.status_code == 422
    assert _code(response) == "validation"
    assert _offer(seeded_database, "offer-1001").status == "pending"


def test_reject_records_reason_and_leaves_the_job_alone(api: TestClient, seeded_database: Database) -> None:
    response = api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json={"reason": "  Too far  "})
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert response.json()["rejection_reason"] == "Too far"
    assert response.json()["response_at"] is not None
    job = _job(seeded_database)
    assert (job.status, job.assigned_worker_id) == ("offered", "w-1001")  # no reassignment
    assert api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR).status_code == 409


# --- expiry (server clock, lazy) -------------------------------------------------


def test_past_due_offers_expire_on_read(api: TestClient, seeded_database: Database) -> None:
    _advance_server_clock(api, timedelta(hours=3))  # offer-1001 expires after 2h, offer-1003 after 6h
    items = {o["id"]: o for o in api.get(OFFERS, headers=VENDOR).json()["items"]}
    assert items["offer-1001"]["status"] == "expired"
    assert items["offer-1001"]["response_at"] is not None
    assert items["offer-1003"]["status"] == "pending"
    assert _offer(seeded_database, "offer-1001").status == "expired"  # persisted


def test_accepting_an_expired_offer_is_a_conflict_and_expiry_sticks(
    api: TestClient, seeded_database: Database
) -> None:
    _advance_server_clock(api, timedelta(hours=3))
    response = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert response.status_code == 409
    assert response.json()["error"]["message"] == "This offer has expired."
    assert _offer(seeded_database, "offer-1001").status == "expired"
    assert _job(seeded_database).status == "offered"
    assert api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json={"reason": "late"}).status_code == 409
