"""T-M2b: E-53 atomic accept (the same partner's repeat accept is the same 200, exactly one `accepted` event) and E-56 the
assignment payload for the customer: first name, verified badge, photo as a signed 300 s URL, never a phone number.
SQLite; dev tokens; the KYC photo is stored through the local development adapter with a test encryption hook."""

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.clock import get_now
from app.db.session import Database
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from tests.conftest import VENDOR, bearer
from tests.evidence_fakes import jpeg_bytes
from tests.gates_support import API, NOW, gates_app, onboard_until, seed_staff
from tests.test_t_m2b_kyc_store import XorEncryptor

OFFERS = f"{API}/worker/offers"
CUSTOMER = bearer("dev-customer-account:cust-1001")


# --- E-53 ---------------------------------------------------------------------------------------------------------


def events(db: Database, job_id: str, kind: str) -> list[JobEvent]:
    with db.session_factory() as session:
        return list(session.scalars(select(JobEvent).where(JobEvent.job_id == job_id, JobEvent.event_type == kind)))


@pytest.mark.usefixtures("scheduled_seed_workers")
def test_a_repeat_accept_by_the_same_partner_is_the_same_result(api: TestClient, seeded_database: Database) -> None:
    first = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert first.status_code == 200, first.text
    again = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert again.status_code == 200 and again.json() == first.json()
    assert first.json()["status"] == "accepted"
    assert len(events(seeded_database, "job-1001", "accepted")) == 1  # nothing was written the second time
    with seeded_database.session_factory() as session:
        job = session.get(Job, "job-1001")
        assert job is not None and (job.status, job.assigned_worker_id) == ("accepted", "w-1001")


@pytest.mark.usefixtures("scheduled_seed_workers")
def test_another_partner_or_a_rejected_offer_is_still_refused(api: TestClient, seeded_database: Database) -> None:
    other = api.post(f"{OFFERS}/offer-1001/accept", headers=bearer("dev:w-2002:employee"))
    assert other.status_code == 403  # not their offer
    assert api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json={"reason_code": "busy"}).status_code == 200
    late = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert late.status_code == 409  # a rejected offer cannot be accepted, and is not "the same result"
    assert events(seeded_database, "job-1001", "accepted") == []


@pytest.mark.usefixtures("scheduled_seed_workers")
def test_an_expired_offer_is_not_accepted(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session:
        offer = session.get(JobOffer, "offer-1001")
        assert offer is not None
        expires = offer.expires_at if offer.expires_at.tzinfo else offer.expires_at.replace(tzinfo=NOW.tzinfo)
    api.app.dependency_overrides[get_now] = lambda: expires + timedelta(seconds=1)  # type: ignore[attr-defined]
    late = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert late.status_code == 409
    assert events(seeded_database, "job-1001", "accepted") == []


# --- E-56 ---------------------------------------------------------------------------------------------------------


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    return seeded_database


def assign_to(db: Database, worker_id: str, status: str = "accepted") -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, "job-1001")
        assert job is not None
        job.customer_id, job.assigned_worker_id, job.status = "cust-1001", worker_id, status


def detail(client: TestClient) -> dict:
    response = client.get(f"{API}/customer/jobs/job-1001", headers=CUSTOMER)
    assert response.status_code == 200, response.text
    return response.json()


def test_the_professional_has_the_badge_and_a_signed_short_lived_photo(db: Database, tmp_path: Path) -> None:
    clock = [NOW]
    for client in gates_app(db, tmp_path / "kyc", now=lambda: clock[0], kyc_encryptor=XorEncryptor()):
        out = onboard_until(client, db, "activate")
        assign_to(db, out["worker_id"])
        professional = detail(client)["professional"]
        assert set(professional) == {"first_name", "service_category", "verified", "photo_url"}
        assert professional["first_name"] == "Kiran" and professional["verified"] is True
        url = professional["photo_url"]
        assert url.startswith(f"{API}/customer/professional-photos/kup-") and f"exp={int(NOW.timestamp()) + 300}" in url
        assert "phone" not in str(detail(client)).lower().replace("telephone", "")
        photo = client.get(url)  # no bearer token: the signature authorises
        assert photo.status_code == 200 and photo.content == jpeg_bytes() and photo.headers["content-type"] == "image/jpeg"
        assert "no-store" in photo.headers["cache-control"]
        # tampered, wrong file, and expired URLs are all a plain 404
        assert client.get(url.replace("sig=", "sig=0")).status_code == 404
        assert client.get(url.replace("exp=", "exp=1")).status_code == 404
        other = url.split("?")[0].rsplit("/", 1)[0] + "/kup-someoneelse?" + url.split("?")[1]
        assert client.get(other).status_code == 404
        clock[0] = NOW + timedelta(seconds=301)
        assert client.get(url).status_code == 404
        # a new detail read signs a fresh URL
        assert detail(client)["professional"]["photo_url"] != url


def test_a_partner_without_an_approved_application_is_not_verified_and_has_no_photo(db: Database,
                                                                                    tmp_path: Path) -> None:
    for client in gates_app(db, tmp_path / "kyc"):
        assign_to(db, "w-1001")  # a seeded partner created before onboarding existed
        professional = detail(client)["professional"]
        assert professional["verified"] is False and professional["photo_url"] is None
        assert professional["first_name"] == "Ravi"


def test_the_list_shows_the_badge_but_no_photo_url(db: Database, tmp_path: Path) -> None:
    for client in gates_app(db, tmp_path / "kyc", kyc_encryptor=XorEncryptor()):
        out = onboard_until(client, db, "activate")
        assign_to(db, out["worker_id"])
        items = client.get(f"{API}/customer/jobs", headers=CUSTOMER).json()["items"]
        professional = next(i for i in items if i["id"] == "job-1001")["professional"]
        assert professional["verified"] is True and professional["photo_url"] is None


def test_before_acceptance_there_is_no_professional(db: Database, tmp_path: Path) -> None:
    for client in gates_app(db, tmp_path / "kyc"):
        assign_to(db, "w-1001", status="assigned")
        assert detail(client)["professional"] is None


def test_without_a_kyc_store_there_is_no_photo_route_and_no_url(db: Database, tmp_path: Path) -> None:
    for client in gates_app(db, tmp_path, kyc_storage_provider="none", kyc_local_dir=None, kyc_retention_days=None):
        assign_to(db, "w-1001")
        assert detail(client)["professional"]["photo_url"] is None
        assert client.get(f"{API}/customer/professional-photos/kup-1?exp=9999999999&sig=x").status_code == 404
