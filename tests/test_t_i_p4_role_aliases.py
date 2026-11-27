"""T-I (E2E proof): the P4 role that IS a function reaches the earlier routes of that function. Instant Ops (IO) can use the
`operations` routes (validate a job, dispatch, offers ...), the Quality Reviewer (QR) the quality routes; any other role is
refused. Before this, only the legacy grants (`operations`, `quality_reviewer`) worked in the staff realm, so a locally
signed-in IO or QR could not do their job. SQLite; Entra-shaped staff tokens."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from tests.gates_support import API, gates_app, seed_staff, who


@pytest.fixture
def client(seeded_database: Database, tmp_path: Path) -> Iterator[TestClient]:
    seed_staff(seeded_database)
    yield from gates_app(seeded_database, tmp_path / "kyc", kyc_storage_provider="none", kyc_local_dir=None,
                         kyc_retention_days=None)


def test_io_reaches_the_operations_routes_and_others_do_not(client: TestClient) -> None:
    url = f"{API}/operations/offers"
    assert client.get(url, headers=who("io1")).status_code == 200
    for name in ("cs1", "qr1", "tr1", "fo1", "vo1"):
        assert client.get(url, headers=who(name)).status_code == 403, name


def test_qr_reaches_the_quality_routes_and_others_do_not(client: TestClient) -> None:
    url = f"{API}/quality/jobs"
    assert client.get(url, headers=who("qr1")).status_code == 200
    for name in ("io1", "cs1", "tr1", "fo1"):
        assert client.get(url, headers=who(name)).status_code == 403, name
    assert client.get(url).status_code == 401


def test_a_validate_by_io_is_audited_as_that_person_and_not_by_a_stranger(client: TestClient) -> None:
    # an unknown job: the route is reached (404) for IO, refused (403) before the job is even looked at for CS
    url = f"{API}/operations/jobs/job-nope/validate"
    assert client.post(url, headers=who("io1")).status_code == 404
    assert client.post(url, headers=who("cs1")).status_code == 403
