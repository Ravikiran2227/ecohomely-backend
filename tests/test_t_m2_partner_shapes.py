"""T-M2 partner shapes (handover v1.23 10F; contract v0.6 E-03, E-04):

- E-03: the partner states a home pincode and requested service pincodes (optional, additive: the v0.5 body still
  works); Operations approve the final service pincodes at the decision, each from the service-area table. The partner
  can never set the approved pincodes.
- E-04: a document may name its KYC upload (`upload_id`). 05 has no KYC upload store yet, so every reference fails
  closed with 422 `upload_not_verified` and nothing is written; documents without a reference work as before.

SQLite (create_all); dev applicant and dev Operations tokens; no network."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.db.session import Database
from app.main import create_app
from app.onboarding.models import WorkerApplication, WorkerApplicationEvent, WorkerKycDocument
from app.service_area.table import load_service_area_table, seed_service_area_table
from tests.conftest import bearer, make_settings

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
API = "/api/v1"
APPLY = f"{API}/worker/applications"
APPLICANT = bearer("dev-applicant:uid-applicant-9:+919000000009")
OPS = bearer("dev-operations:ops-1")
CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"
V05 = {"name": "Kiran Rao", "service_categories": ["cleaning"], "preferred_area": "MVP Colony"}


@pytest.fixture
def client(seeded_database: Database) -> Iterator[TestClient]:
    with seeded_database.session_factory() as session, session.begin():
        seed_service_area_table(session, load_service_area_table(CSV), actor="seed-script", now=NOW)
    app = create_app(make_settings(instant_worker_onboarding_enabled=True), database=seeded_database,
                     auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def reason(response: Any) -> str | None:
    details = response.json()["error"]["details"]
    return details.get("reason") if isinstance(details, dict) else None


def application(db: Database) -> WorkerApplication:
    with db.session_factory() as session:
        row = session.scalars(select(WorkerApplication)).one()
        session.expunge(row)
        return row


def under_review_with_documents(client: TestClient, body: dict[str, Any]) -> str:
    created = client.post(APPLY, headers=APPLICANT, json=body)
    assert created.status_code == 201, created.text
    base = f"{API}/dev/operations/worker-applications/{created.json()['id']}"
    assert client.post(f"{base}/start-review", headers=OPS).status_code == 200
    for doc in ("aadhaar", "bank", "photo"):
        assert client.put(f"{APPLY}/me/documents/{doc}", headers=APPLICANT, json={"declaration": True}).status_code == 200
        assert client.post(f"{base}/documents/{doc}/decision", headers=OPS, json={"decision": "verified"}).status_code == 200
    return base


# --- E-03 ---------------------------------------------------------------------------------------------------------

def test_the_v05_body_still_works_and_answers_empty_pincodes(client: TestClient, seeded_database: Database) -> None:
    created = client.post(APPLY, headers=APPLICANT, json=V05)
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["home_pincode"], body["requested_pincodes"], body["approved_pincodes"]) == (None, [], [])
    row = application(seeded_database)
    assert (row.home_pincode, row.requested_pincodes, row.approved_pincodes) == (None, None, None)  # SQL NULL


def test_the_partner_states_home_and_requested_pincodes(client: TestClient, seeded_database: Database) -> None:
    created = client.post(APPLY, headers=APPLICANT, json={**V05, "home_pincode": " 530017 ",
                                                          "requested_pincodes": ["530017", "530002", "530017"]})
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["home_pincode"], body["requested_pincodes"], body["approved_pincodes"]) == (
        "530017", ["530002", "530017"], [])  # de-duplicated and sorted; nothing is approved by the partner
    mine = client.get(f"{APPLY}/me", headers=APPLICANT).json()
    assert mine["requested_pincodes"] == ["530002", "530017"]
    assert application(seeded_database).home_pincode == "530017"


@pytest.mark.parametrize("extra", [
    {"home_pincode": "53001"}, {"home_pincode": "053001"}, {"home_pincode": "53000A"}, {"home_pincode": ""},
    {"requested_pincodes": []}, {"requested_pincodes": ["5300"]},
    {"requested_pincodes": [str(530001 + i) for i in range(11)]},  # more than 10
    {"approved_pincodes": ["530001"]},  # the partner can never approve their own pincodes
    {"service_pincodes": ["530001"]},
])
def test_invalid_partner_pincodes_are_refused(client: TestClient, seeded_database: Database,
                                              extra: dict[str, Any]) -> None:
    refused = client.post(APPLY, headers=APPLICANT, json={**V05, **extra})
    assert refused.status_code == 422, extra
    with seeded_database.session_factory() as session:
        assert session.scalars(select(WorkerApplication)).first() is None


def test_operations_approve_the_final_service_pincodes(client: TestClient, seeded_database: Database) -> None:
    base = under_review_with_documents(client, {**V05, "home_pincode": "530017",
                                                "requested_pincodes": ["530017", "530002"]})
    approved = client.post(f"{base}/decision", headers=OPS,
                           json={"decision": "approved", "service_pincodes": ["530002", "530001", "530002"]})
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["approved_pincodes"] == ["530001", "530002"]  # Ops' final list, not the request
    assert body["requested_pincodes"] == ["530002", "530017"]  # the partner's statement is kept as it was
    assert body["events"][-1]["details"]["service_pincodes"] == ["530001", "530002"]
    assert client.get(f"{APPLY}/me", headers=APPLICANT).json()["approved_pincodes"] == ["530001", "530002"]


def test_unknown_pincodes_refuse_the_approval_and_change_nothing(client: TestClient, seeded_database: Database) -> None:
    base = under_review_with_documents(client, V05)
    unknown = client.post(f"{base}/decision", headers=OPS,
                          json={"decision": "approved", "service_pincodes": ["530001", "999999"]})
    assert unknown.status_code == 422 and reason(unknown) == "pincode_unknown"
    assert unknown.json()["error"]["details"]["pincodes"] == ["999999"]
    row = application(seeded_database)
    assert (row.status, row.approved_pincodes, row.worker_id) == ("under_review", None, None)


def test_pincodes_are_set_only_on_approval(client: TestClient, seeded_database: Database) -> None:
    base = under_review_with_documents(client, V05)
    refused = client.post(f"{base}/decision", headers=OPS, json={"decision": "rejected", "reason": "Duplicate",
                                                                 "service_pincodes": ["530001"]})
    assert refused.status_code == 422 and reason(refused) == "pincodes_only_on_approval"
    assert application(seeded_database).status == "under_review"


def test_a_failed_approval_does_not_keep_the_pincodes(client: TestClient, seeded_database: Database) -> None:
    created = client.post(APPLY, headers=APPLICANT, json=V05)
    base = f"{API}/dev/operations/worker-applications/{created.json()['id']}"
    client.post(f"{base}/start-review", headers=OPS)
    incomplete = client.post(f"{base}/decision", headers=OPS,
                             json={"decision": "approved", "service_pincodes": ["530001"]})
    assert incomplete.status_code == 409 and reason(incomplete) == "kyc_incomplete"
    assert application(seeded_database).approved_pincodes is None


def test_approval_without_pincodes_still_works(client: TestClient, seeded_database: Database) -> None:
    base = under_review_with_documents(client, V05)
    approved = client.post(f"{base}/decision", headers=OPS, json={"decision": "approved"})
    assert approved.status_code == 200 and approved.json()["approved_pincodes"] == []
    assert "service_pincodes" not in approved.json()["events"][-1]["details"]


# --- E-04 ---------------------------------------------------------------------------------------------------------

def test_a_document_upload_reference_fails_closed_and_writes_nothing(client: TestClient,
                                                                     seeded_database: Database) -> None:
    assert client.post(APPLY, headers=APPLICANT, json=V05).status_code == 201
    refused = client.put(f"{APPLY}/me/documents/aadhaar", headers=APPLICANT,
                         json={"number_last4": "9012", "declaration": True, "upload_id": "upl-anything"})
    assert refused.status_code == 422 and reason(refused) == "upload_not_verified"
    with seeded_database.session_factory() as session:
        assert session.scalars(select(WorkerKycDocument)).first() is None
        assert [e.event_type for e in session.scalars(select(WorkerApplicationEvent))] == ["submitted"]
    plain = client.put(f"{APPLY}/me/documents/aadhaar", headers=APPLICANT, json={"number_last4": "9012",
                                                                                "declaration": True})
    assert plain.status_code == 200 and plain.json()["status"] == "submitted"  # without a reference: as before


@pytest.mark.parametrize("upload_id", ["", "   ", "x" * 65, 12])
def test_a_malformed_upload_reference_is_a_validation_error(client: TestClient, upload_id: object) -> None:
    assert client.post(APPLY, headers=APPLICANT, json=V05).status_code == 201
    response = client.put(f"{APPLY}/me/documents/pan", headers=APPLICANT,
                          json={"declaration": True, "upload_id": upload_id})
    assert response.status_code == 422 and reason(response) != "upload_not_verified"


def test_a_decided_application_answers_409_before_the_upload_check(client: TestClient) -> None:
    base = under_review_with_documents(client, V05)
    client.post(f"{base}/decision", headers=OPS, json={"decision": "rejected", "reason": "Duplicate"})
    late = client.put(f"{APPLY}/me/documents/pan", headers=APPLICANT, json={"declaration": True, "upload_id": "u-1"})
    assert late.status_code == 409
