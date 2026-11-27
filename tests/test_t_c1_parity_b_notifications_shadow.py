"""CR-B-C1-1 regression: PM-01 keeps `/operations/notifications` when the Instant notification feature is on.

The existing PM-01 tests (`test_t_c1_parity_b.py`) build the app without `instant_notifications_enabled`, so they
never met the collision that broke the console. With the flag on, `app.notifications.router.dev_operations_router`
— the operations-realm delivery log — was re-mounted from `/dev/operations` onto `/operations`, and it was
registered before `app.workspace.parity_b`. FastAPI serves the first matching route, so:

  * `GET /operations/notifications`        reached `ops_notifications`, not the staff feed;
  * `GET /operations/notifications/count`  reached `ops_notification` with "count" bound as a notification id.

Both demand the operations role, so every other staff member saw `403 Only the operations may make this decision.`

These tests run with the flag ON and assert the contract behaviour, so the shadow cannot come back unnoticed.
SQLite; Entra-shaped staff tokens; synthetic data; no network.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from app.staff.models import StaffMember, StaffRoleGrant
from tests.gates_support import API, NOW, gates_app, seed_staff, who
from tests.production_auth import TENANT

OPS = f"{API}/operations"


@pytest.fixture
def db(seeded_database: Database) -> Database:
    """`seed_staff` already gives cs1, vo1, io1 and the department heads; only a Super Admin is added."""
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        s.add(StaffMember(id="stf-sa1", entra_tenant_id=TENANT, entra_object_id="oid-sa1",
                          display_name="sa1", active=True))
        s.flush()
        s.add(StaffRoleGrant(id="g-sa1-sa", staff_id="stf-sa1", role="sa", granted_by="test"))
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    """The combination that broke: the notification feature on, so the delivery log wants the same path."""
    yield from gates_app(db, tmp_path / "kyc", now=lambda: NOW, instant_notifications_enabled=True)


def test_the_staff_feed_is_served_and_not_the_operations_delivery_log(client: TestClient) -> None:
    for name in ("sa1", "cs1", "dh4"):
        r = client.get(f"{OPS}/notifications", headers=who(name))
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text}"
        body = r.json()
        # The staff feed's shape (PM-01), which the delivery log does not have.
        assert "unread_count" in body and "generated_at" in body, body
        assert "items" in body


def test_count_is_the_bell_badge_and_not_a_notification_id(client: TestClient) -> None:
    r = client.get(f"{OPS}/notifications/count", headers=who("cs1"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"unread_count", "total"}, body


def test_read_marks_still_work(client: TestClient) -> None:
    r = client.post(f"{OPS}/notifications/read", headers=who("cs1"), json={"all": True})
    assert r.status_code == 200, r.text
    assert "unread_count" in r.json()


def test_the_delivery_log_keeps_its_own_dev_path(client: TestClient) -> None:
    """The operations view was not deleted, only un-re-mounted: it answers where it always did."""
    # An Entra staff token is not an operations-realm credential, so the answer is 401 — which is the realm
    # working as intended. The claim here is only that the route still exists: 404 would mean it was lost.
    r = client.get(f"{API}/dev/operations/notifications", headers=who("sa1"))
    assert r.status_code != 404, "the delivery log should still be reachable at /dev/operations/notifications"
    assert r.status_code in (200, 401, 403), r.text
