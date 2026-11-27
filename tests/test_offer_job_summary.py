"""Instant contract v1: the worker offer's customer-safe `job_summary`
(`app/offers/schemas.OfferJobSummary`), on the worker offer routes only."""

import pytest
from fastapi.testclient import TestClient

from app.jobs.models import Job
from app.offers.models import JobOffer
from app.offers.schemas import OfferJobSummary, OfferResponse
from tests.conftest import EMPLOYEE, VENDOR

pytestmark = pytest.mark.usefixtures("scheduled_seed_workers")

OFFERS = "/api/v1/worker/offers"
SUMMARY_FIELDS = {"service_id", "service_name", "package_name", "area", "scheduled_at",
                  "estimated_duration_minutes", "distance_km", "payout", "fee_minor"}
# S1-T6 (E-52): the partner's fixed fee from the fee table (PROVISIONAL test value, app/earnings/fee_table.py).
FEE = 25_000
# Seeded job-1001 (`app/dev/seed.py`): what must never reach an offer.
JOB_1001_PRIVATE = ("Priya Verma", "12 Lake View Residency", "2nd Floor", "eco-friendly", "12.9352", "77.6245")


def test_list_items_carry_the_job_summary(api: TestClient) -> None:
    items = {o["id"]: o for o in api.get(OFFERS, headers=VENDOR).json()["items"]}
    summary = items["offer-1001"]["job_summary"]
    assert set(summary) == SUMMARY_FIELDS
    assert {k: v for k, v in summary.items() if k != "scheduled_at"} == {
        "service_id": "cleaning", "service_name": "Cleaning", "package_name": "Deep Home Cleaning",
        "area": "Koramangala", "estimated_duration_minutes": 180, "distance_km": None,
        "payout": {"amount_minor": FEE, "currency": "INR"}, "fee_minor": FEE,
    }
    assert summary["scheduled_at"].endswith("+00:00")
    assert items["offer-1003"]["job_summary"]["service_id"] == "ac servicing"
    assert items["offer-1003"]["job_summary"]["area"] == "Whitefield"


def test_detail_carries_the_same_summary_as_the_list(api: TestClient) -> None:
    detail = api.get(f"{OFFERS}/offer-1001", headers=VENDOR).json()
    listed = next(o for o in api.get(OFFERS, headers=VENDOR).json()["items"] if o["id"] == "offer-1001")
    assert detail["job_summary"] == listed["job_summary"]
    assert detail == listed


def test_the_summary_never_carries_private_customer_data(api: TestClient) -> None:
    for response in (api.get(OFFERS, headers=VENDOR), api.get(f"{OFFERS}/offer-1001", headers=VENDOR)):
        assert response.status_code == 200
        for private in JOB_1001_PRIVATE:
            assert private not in response.text


def test_accept_and_reject_answer_with_the_summary(api: TestClient) -> None:
    rejected = api.post(f"{OFFERS}/offer-1003/reject", headers=VENDOR, json={"reason": "Too far"})
    assert rejected.status_code == 200
    assert rejected.json()["job_summary"]["package_name"] == "Split AC Deep Service (1 Unit)"
    accepted = api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR)
    assert accepted.status_code == 200
    assert accepted.json()["job_summary"]["area"] == "Koramangala"


def test_ownership_is_unchanged(api: TestClient) -> None:
    other = api.get(f"{OFFERS}/offer-1002", headers=VENDOR)
    assert other.status_code == 403
    assert "job_summary" not in other.text
    assert [o["job_summary"]["service_name"] for o in api.get(OFFERS, headers=EMPLOYEE).json()["items"]] \
        == ["Electrical"]


def test_worker_job_detail_access_is_not_widened(api: TestClient) -> None:
    # A worker still cannot read another worker's job (job-1002 is w-2002's).
    assert api.get("/api/v1/worker/jobs/job-1002", headers=VENDOR).status_code in (403, 404)


def test_operations_offer_reads_carry_a_null_summary(api: TestClient) -> None:
    ops = {"Authorization": "Bearer dev-operations:ops-1"}
    response = api.get("/api/v1/dev/operations/offers/offer-1002", headers=ops)
    assert response.status_code == 200
    assert response.json()["job_summary"] is None


def test_from_offer_without_a_job_has_no_summary() -> None:
    from datetime import UTC, datetime

    offer = JobOffer(id="o", job_id="j", worker_id="w", offered_at=datetime(2030, 1, 1, tzinfo=UTC),
                     expires_at=datetime(2030, 1, 1, 1, tzinfo=UTC), status="pending", priority="normal",
                     response_at=None, rejection_reason=None)
    assert OfferResponse.from_offer(offer).job_summary is None
    job = Job(id="j", service_category="Bathroom Cleaning", package_name="", area="", address="secret",
              customer_name="secret", latitude=1.0, longitude=1.0, scheduled_at=datetime(2030, 1, 2, tzinfo=UTC),
              estimated_duration_minutes=60, priority="normal", status="offered")
    summary = OfferJobSummary.from_job(job)
    assert (summary.service_id, summary.package_name, summary.area) == ("bathroom cleaning", None, None)
    assert "secret" not in OfferResponse.from_offer(offer, job).model_dump_json()
    assert summary.fee_minor == FEE


def test_a_follow_up_re_clean_offer_shows_no_fee() -> None:
    """The ledger credits nothing for a re-clean (OPEN-T2-9), so its offer shows fee 0, never the normal fee."""
    from datetime import UTC, datetime

    from app.earnings.fee_table import fee_for

    assert fee_for("instant") is not None and fee_for("instant").fee_minor == FEE  # type: ignore[union-attr]
    job = Job(id="j2", service_category="Cleaning", package_name="P", area="A", address="x", customer_name="x",
              latitude=1.0, longitude=1.0, scheduled_at=datetime(2030, 1, 2, tzinfo=UTC), estimated_duration_minutes=60,
              priority="normal", status="offered", re_clean_of_job_id="j1")
    summary = OfferJobSummary.from_job(job)
    assert summary.fee_minor == 0 and summary.payout is not None and summary.payout.amount_minor == 0
