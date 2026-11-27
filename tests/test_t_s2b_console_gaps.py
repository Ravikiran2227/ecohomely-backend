"""CR-B-S2-2 / I-17 (Session T): the E-12 course list and the newest training assignment on the application read.
SQLite; Entra-shaped staff tokens; synthetic data only; no network."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from app.training.catalog import COURSES
from tests.gates_support import API, gates_app, onboard_until, seed_staff, who


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc")


def test_the_course_list_roles(client: TestClient) -> None:
    url = f"{API}/operations/training-courses"
    body = client.get(url, headers=who("tr1"))
    assert body.status_code == 200, body.text
    assert [i["training_id"] for i in body.json()["items"]] == list(COURSES)
    assert set(body.json()["items"][0]) == {"training_id", "service_id", "required"}
    for name in ("vo1", "dh11"):
        assert client.get(url, headers=who(name)).status_code == 200, name
    assert client.get(url, headers=who("cs1")).status_code == 403


def test_the_application_read_names_the_newest_assignment(client: TestClient, db: Database) -> None:
    out = onboard_until(client, db, "trial")
    url = f"{API}/operations/worker-applications/{out['application_id']}"
    before = client.get(url, headers=who("vo1")).json()
    assert (before["training_assignment_id"], before["training_assignment_status"]) == (None, None)
    assigned = client.post(f"{API}/operations/workers/{out['worker_id']}/training", headers=who("tr1"),
                           json={"training_id": next(iter(COURSES))})
    assert assigned.status_code == 200, assigned.text
    after = client.get(url, headers=who("vo1")).json()
    assert after["training_assignment_id"] == assigned.json()["id"]
    assert after["training_assignment_status"] == assigned.json()["status"]
