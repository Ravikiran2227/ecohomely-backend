"""Handover v1.32 10P item 4 (OS 3.8; NEW / RECONSTRUCTED, CR-T85, CR-T86): dynamic content - draft, review by a
different head, publish, the public slot read with targeting and window, impression/click counters, deactivation, the
review queue. Entra-shaped staff tokens, SQLite. Synthetic data only."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who
from tests.test_t_mkt_agencies import _setup_extra_staff

OPS = f"{API}/operations"
PUB = f"{API}/app-content"
ON = {"dynamic_content_enabled": True}
ITEM = {"content_type": "banner", "slot": "customer_home_hero", "title": "Deep clean week",
        "body": "Book a deep clean this week.", "image_url": "https://cdn.example.test/b1.png",
        "link_url": "ecohomely://catalog/bathroom", "start_at": "2030-01-01T00:00:00Z",
        "end_at": "2030-01-10T00:00:00Z", "priority": 60}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    _setup_extra_staff(seeded_database)
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _published(client: TestClient, by: str = "sm1", reviewer: str = "dh13", **change: Any) -> dict:
    made = client.post(f"{OPS}/content-items", headers=who(by), json={**ITEM, **change})
    assert made.status_code == 201, made.text
    item = made.json()
    assert client.post(f"{OPS}/content-items/{item['id']}/submit", headers=who(by)).status_code == 200
    done = client.post(f"{OPS}/content-items/{item['id']}/decision", headers=who(reviewer),
                       json={"decision": "approve"})
    assert done.status_code == 200, done.text
    return done.json()


def test_draft_review_publish_with_two_people(client: TestClient) -> None:
    for bad, why in (({"slot": "nowhere"}, "slot_unknown"), ({"slot": "partner_home_banner", "content_type": "offer"},
                                                             "type_not_allowed_in_slot"),
                     ({"end_at": "2029-12-31T00:00:00Z"}, "window_invalid")):
        assert reason(client.post(f"{OPS}/content-items", headers=who("sm1"), json={**ITEM, **bad})) == why
    for bad in ({"image_url": "http://cdn.example.test/x.png"}, {"link_url": "https://u:p@evil.example/"},
                {"link_url": "javascript:alert(1)"}, {"priority": 101}):
        assert client.post(f"{OPS}/content-items", headers=who("sm1"), json={**ITEM, **bad}).status_code == 422, bad
    assert client.post(f"{OPS}/content-items", headers=who("cs1"), json=ITEM).status_code == 403
    item = client.post(f"{OPS}/content-items", headers=who("mk1"), json=ITEM).json()
    assert item["status"] == "draft" and item["app"] == "customer"
    url = f"{OPS}/content-items/{item['id']}"
    assert reason(client.post(f"{url}/decision", headers=who("dh13"), json={"decision": "approve"})) \
        == "already_decided"  # not submitted yet
    assert client.post(f"{url}/submit", headers=who("sm1")).json()["status"] == "in_review"
    queue = client.get(f"{OPS}/departments/D13/queue", headers=who("dh13"), params={"kind": "content_review"}).json()
    assert [i["ref"] for i in queue["items"]] == [item["id"]]
    assert client.post(f"{url}/decision", headers=who("sm2"), json={"decision": "approve"}).status_code == 403
    assert reason(client.post(f"{url}/decision", headers=who("dh13"), json={"decision": "reject"})) \
        == "reason_required"
    rejected = client.post(f"{url}/decision", headers=who("dh8"), json={"decision": "reject", "reason_code": "tone"})
    assert rejected.json()["status"] == "rejected" and rejected.json()["reviewed_by"] == "stf-dh8"
    edited = client.patch(url, headers=who("mk1"), json={**ITEM, "title": "Deep clean days", "version": 3})
    assert edited.status_code == 200 and edited.json()["status"] == "draft" and edited.json()["reviewed_by"] is None
    assert reason(client.patch(url, headers=who("mk1"), json={**ITEM, "version": 3})) == "state_changed"
    client.post(f"{url}/submit", headers=who("mk1"))
    published = client.post(f"{url}/decision", headers=who("dh13"), json={"decision": "approve"})
    assert published.json()["status"] == "published"
    assert reason(client.patch(url, headers=who("mk1"), json={**ITEM, "version": 6})) == "state_changed"


def test_the_author_who_is_a_head_never_publishes(client: TestClient, db: Database) -> None:
    from app.staff.models import StaffRoleGrant

    with db.session_factory() as s, s.begin():
        s.add(StaffRoleGrant(id="g-dh13-sm", staff_id="stf-dh13", role="sm", granted_by="test"))
    item = client.post(f"{OPS}/content-items", headers=who("dh13"), json=ITEM).json()
    client.post(f"{OPS}/content-items/{item['id']}/submit", headers=who("sm1"))
    own = client.post(f"{OPS}/content-items/{item['id']}/decision", headers=who("dh13"), json={"decision": "approve"})
    assert own.status_code == 409 and reason(own) == "separation_of_duties"


def test_the_public_read_targets_and_counts(client: TestClient, clock: Clock) -> None:
    clock.now = datetime.fromisoformat("2030-01-02T06:00:00+00:00")
    everyone = _published(client, title="For all", priority=10)
    local = _published(client, title="Vizag only", pincodes=["530017"], priority=90)
    _published(client, title="Plumbing", services=["plumbing"], priority=80)
    _published(client, title="Later", start_at="2030-01-05T00:00:00Z", priority=99)
    for i in range(3):
        _published(client, title=f"Filler {i}", priority=5)
    assert client.get(f"{PUB}/nowhere").status_code == 404
    plain = client.get(f"{PUB}/customer_home_hero").json()
    titles = [i["title"] for i in plain["items"]]  # max 3 for the hero slot; equal fillers tie-break by id
    assert len(titles) == 3 and titles[0] == "For all" and all(t.startswith("Filler") for t in titles[1:])
    vizag = client.get(f"{PUB}/customer_home_hero", params={"pincode": "530017", "service": "Plumbing"}).json()
    assert [i["title"] for i in vizag["items"]] == ["Vizag only", "Plumbing", "For all"]
    assert set(vizag["items"][0]) == {"id", "content_type", "title", "body", "image_url", "link_url", "end_at"}
    for kind in ("impression", "impression", "click"):
        assert client.post(f"{PUB}/{local['id']}/events", json={"type": kind}).status_code == 202
    assert client.post(f"{PUB}/{local['id']}/events", json={"type": "like"}).status_code == 422
    listed = {i["id"]: i for i in client.get(f"{OPS}/content-items", headers=who("au1")).json()["items"]}
    assert (listed[local["id"]]["impressions"], listed[local["id"]]["clicks"]) == (2, 1)
    down = client.post(f"{OPS}/content-items/{everyone['id']}/deactivate", headers=who("sm2"),
                       json={"reason_code": "campaign_over"})
    assert down.status_code == 200 and down.json()["status"] == "deactivated"
    assert "For all" not in [i["title"] for i in client.get(f"{PUB}/customer_home_hero").json()["items"]]
    gone = client.post(f"{PUB}/{everyone['id']}/events", json={"type": "click"})
    assert gone.status_code == 404 and reason(gone) == "content_not_found"
    clock.now = datetime.fromisoformat("2030-01-11T00:00:00+00:00")
    assert client.get(f"{PUB}/customer_home_hero").json()["items"] == []  # the window ended


def test_views_and_the_switch(client: TestClient, db: Database, tmp_path: Path, clock: Clock) -> None:
    for name in ("sm1", "mk1", "dh13", "dh8", "sa1", "au1"):
        assert client.get(f"{OPS}/content-items", headers=who(name)).status_code == 200, name
    assert client.get(f"{OPS}/content-items", headers=who("io1")).status_code == 403
    slots = client.get(f"{OPS}/content-slots", headers=who("sm1")).json()["items"]
    assert {s["code"] for s in slots} >= {"customer_home_hero", "partner_home_banner"}
    off = next(gates_app(db, tmp_path / "kyc2", now=clock))
    assert off.get(f"{OPS}/content-items", headers=who("sm1")).status_code == 404
    assert off.get(f"{PUB}/customer_home_hero").status_code == 404
    assert NOW + timedelta(0) == NOW
