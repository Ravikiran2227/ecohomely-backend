"""0068: experience and about on the Instant application; police and tool-kit documents."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from tests.evidence_fakes import jpeg_bytes
from tests.gates_support import API, applicant, gates_app, onboard_until, seed_staff, upload_file


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc")


def test_experience_about_and_the_new_documents_are_stored(client: TestClient, db: Database) -> None:
    p = applicant()
    onboard_until(client, db, "gate1")
    body = {"name": "Test Partner", "service_categories": ["cleaning"], "experience_years": 6, "about": "  Bathroom cleaning.  "}
    assert client.post(f"{API}/worker/applications", headers=p, json={**body, "about": "x" * 201}).status_code == 422
    assert client.post(f"{API}/worker/applications", headers=p, json={**body, "experience_years": -1}).status_code == 422
    made = client.post(f"{API}/worker/applications", headers=p, json=body)
    assert made.status_code == 201, made.text
    assert (made.json()["experience_years"], made.json()["about"]) == (6, "Bathroom cleaning.")
    for doc_type in ("police", "tool_kit"):
        upload_id = upload_file(client, p, doc_type, jpeg_bytes(), "image/jpeg")
        sent = client.put(f"{API}/worker/applications/me/documents/{doc_type}", headers=p,
                          json={"upload_id": upload_id, "declaration": True})
        assert sent.status_code == 200, sent.text
    mine = client.get(f"{API}/worker/applications/me", headers=p).json()
    assert {d["doc_type"] for d in mine["documents"]} == {"police", "tool_kit"}
