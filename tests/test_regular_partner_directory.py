"""Gate 1 list of Regular partners. The Firestore reader is replaced by a fake: synthetic data only."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from tests.gates_support import gates_app, seed_staff, who

URL = "/api/v1/operations/regular-partners"
PARTNERS = [{"uid": f"uid-r{n:02d}", "name": f"Test Partner {n}", "phone": "+919000000000"} for n in range(12)]


class _Fake:
    def page(self, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        return PARTNERS[offset:offset + limit], len(PARTNERS)


@pytest.fixture
def client(seeded_database: Database, tmp_path: Path) -> Iterator[TestClient]:
    seed_staff(seeded_database)
    for api in gates_app(seeded_database, tmp_path, regular_partner_directory_enabled=True):
        api.app.state.regular_partner_directory = _Fake()  # type: ignore[attr-defined]
        yield api


def test_ten_per_page_with_masked_phone_and_approval(client: TestClient) -> None:
    first = client.get(URL, headers=who("pm1")).json()
    assert (len(first["items"]), first["total"], first["has_more"]) == (10, 12, True)
    row = first["items"][0]
    assert row["name"] == "Test Partner 0" and row["approved"] is False
    assert "9000000000" not in row["phone_masked"]
    link = client.put("/api/v1/operations/partner-identities/uid-r00/regular-approval", headers=who("pm1"),
                      json={"regular_approval_ref": "servicemen/uid-r00", "reason_code": "regular_record_checked"})
    assert link.status_code == 200, link.text
    assert client.get(URL, headers=who("pm1")).json()["items"][0]["approved"] is True
    second = client.get(f"{URL}?offset=10", headers=who("pm1")).json()
    assert (len(second["items"]), second["has_more"]) == (2, False)


def test_off_by_default(seeded_database: Database, tmp_path: Path) -> None:
    seed_staff(seeded_database)
    for api in gates_app(seeded_database, tmp_path):
        assert api.get(URL, headers=who("pm1")).status_code == 503


def test_a_record_without_a_phone_is_still_listed(client: TestClient) -> None:
    class NoPhone:
        def page(self, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
            return [{"uid": "uid-x", "name": None, "phone": None}], 1

    client.app.state.regular_partner_directory = NoPhone()  # type: ignore[attr-defined]
    answer = client.get(URL, headers=who("pm1"))
    assert answer.status_code == 200, answer.text
    assert answer.json()["items"][0]["phone_masked"] is None
