"""Client-confirmed Instant launch policy: paid subscriptions, never a free UAT trial.

These tests are intentionally separate from legacy trial coverage.  They prove
the safe default and the customer-visible next action without any provider or
network connection.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from tests.gates_support import API, applicant, gates_app, key, onboard_until, reason, seed_staff


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", subscription_trial_enabled=False)


def test_paid_subscription_is_the_safe_default(client: TestClient, db: Database) -> None:
    partner = onboard_until(client, db, "verify")

    gates = client.get(f"{API}/worker/instant-gates", headers=partner["applicant"])
    assert gates.status_code == 200
    assert gates.json()["next_action"] == "purchase_subscription"

    refused = client.post(f"{API}/worker/subscription/trial", headers={**partner["applicant"], **key(900)})
    assert refused.status_code == 403
    assert reason(refused) == "subscription_purchase_required"
