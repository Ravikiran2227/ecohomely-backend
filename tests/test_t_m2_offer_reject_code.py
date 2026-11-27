"""T-M2 (E-54, handover 10F decision): the partner's offer rejection accepts an optional quick-pick `reason_code`
(`too_far`, `busy`, `not_my_service`, `other`) next to the free-text `reason` that 05 already requires. The free text is
required unless a code other than `other` is sent; no penalty is attached. Additive: every earlier request still works."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.session import Database
from app.jobs.events import JobEvent
from app.offers.models import JobOffer
from tests.conftest import VENDOR

pytestmark = pytest.mark.usefixtures("scheduled_seed_workers")
OFFERS = "/api/v1/worker/offers"


def _offer(db: Database, offer_id: str) -> JobOffer:
    with db.session_factory() as session:
        offer = session.get(JobOffer, offer_id)
        assert offer is not None
        session.expunge(offer)
        return offer


def _rejection_events(db: Database, job_id: str) -> list[JobEvent]:
    with db.session_factory() as session:
        return list(session.scalars(select(JobEvent).where(JobEvent.job_id == job_id,
                                                           JobEvent.event_type == "offer_rejected")))


def test_the_old_request_with_only_a_reason_still_works(api: TestClient, seeded_database: Database) -> None:
    response = api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json={"reason": "  Too far  "})
    assert response.status_code == 200 and response.json()["rejection_reason"] == "Too far"
    [event] = _rejection_events(seeded_database, _offer(seeded_database, "offer-1001").job_id)
    assert "reason_code" not in event.details  # nothing new is recorded when no code is sent


@pytest.mark.parametrize("code", ["too_far", "busy", "not_my_service"])
def test_a_quick_pick_code_alone_is_enough(api: TestClient, seeded_database: Database, code: str) -> None:
    response = api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json={"reason_code": code})
    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["rejection_reason"]) == ("rejected", code)
    [event] = _rejection_events(seeded_database, _offer(seeded_database, "offer-1001").job_id)
    assert event.details["reason_code"] == code and event.details["reason"] == code


def test_a_code_with_free_text_keeps_both(api: TestClient, seeded_database: Database) -> None:
    response = api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR,
                        json={"reason_code": "busy", "reason": "  another job until 6  "})
    assert response.status_code == 200 and response.json()["rejection_reason"] == "another job until 6"
    [event] = _rejection_events(seeded_database, _offer(seeded_database, "offer-1001").job_id)
    assert (event.details["reason_code"], event.details["reason"]) == ("busy", "another job until 6")


def test_other_needs_the_free_text(api: TestClient, seeded_database: Database) -> None:
    for body in ({"reason_code": "other"}, {"reason_code": "other", "reason": "   "}, {"reason_code": "other",
                                                                                      "reason": ""}):
        response = api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json=body)
        assert response.status_code == 422 and response.json()["error"]["code"] == "validation", body
    assert _offer(seeded_database, "offer-1001").status == "pending"
    ok = api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json={"reason_code": "other", "reason": "family"})
    assert ok.status_code == 200 and ok.json()["rejection_reason"] == "family"


@pytest.mark.parametrize("body", [None, {}, {"reason": ""}, {"reason": "   "}, {"reason": "x" * 501},
                                  {"reason_code": "lazy"}, {"reason_code": "TOO_FAR"}, {"reason_code": ""},
                                  {"reason_code": "busy", "reason": "x" * 501}])
def test_invalid_rejections_are_refused_and_change_nothing(api: TestClient, seeded_database: Database,
                                                           body: object) -> None:
    response = api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json=body)
    assert response.status_code == 422 and response.json()["error"]["code"] == "validation"
    assert _offer(seeded_database, "offer-1001").status == "pending"


def test_a_rejected_offer_cannot_be_rejected_again_and_no_penalty_exists(api: TestClient,
                                                                         seeded_database: Database) -> None:
    assert api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json={"reason_code": "busy"}).status_code == 200
    again = api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json={"reason_code": "busy"})
    assert again.status_code == 409
    assert len(_rejection_events(seeded_database, _offer(seeded_database, "offer-1001").job_id)) == 1
    worker = api.get("/api/v1/worker/me", headers=VENDOR).json()
    assert worker["active"] is True  # a rejection never deactivates or restricts the partner
