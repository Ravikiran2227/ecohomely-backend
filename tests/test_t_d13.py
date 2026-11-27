"""Handover v1.32 10P item 3, department 13 (NEW / RECONSTRUCTED, CR-T80, CR-T81): content calendar (manual entries of
Postiz-approved posts) and leads (consent, masked phone, workspace claim, audited phone view, close with reason, convert
to the person's own customer account, phone erasure). Entra-shaped staff tokens, SQLite. Synthetic data only."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.customers.models import Customer
from app.db.session import Database
from app.marketing.d13 import run_lead_retention
from app.marketing.d13_models import MarketingLead
from app.scheduler import runner
from tests.conftest import make_settings
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who
from tests.test_t_mkt_agencies import _setup_extra_staff

OPS = f"{API}/operations"
ON = {"marketing_enabled": True}
POST = {"title": "Monsoon bathroom tips", "channels": ["instagram", "facebook"], "planned_at": "2030-01-05T05:30:00Z"}
LEAD = {"source": "instagram", "name": "Meera Iyer", "phone": "+919812345678", "consent_contact": True,
        "pincode": "530017", "service_interest": "bathroom cleaning"}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    _setup_extra_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        s.add(Customer(id="c-meera", name="Meera Iyer", active=True, phone_e164="+919812345678", created_at=NOW,
                       updated_at=NOW))
        s.add(Customer(id="c-other", name="Someone Else", active=True, phone_e164="+919800000000", created_at=NOW,
                       updated_at=NOW))
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def test_calendar_entries_by_sm_and_the_d13_head_seen_by_marketing(client: TestClient) -> None:
    made = client.post(f"{OPS}/social-calendar", headers=who("sm1"), json=POST)
    assert made.status_code == 201, made.text
    entry = made.json()
    assert entry["status"] == "planned" and entry["channels"] == ["facebook", "instagram"] and entry["version"] == 1
    for name in ("mk1", "cs1", "io1"):
        assert client.post(f"{OPS}/social-calendar", headers=who(name), json=POST).status_code == 403, name
    secret = client.post(f"{OPS}/social-calendar", headers=who("sm1"), json={**POST, "note": "password is hunter2"})
    assert secret.status_code == 422 and reason(secret) == "secret_not_allowed"
    assert reason(client.post(f"{OPS}/social-calendar", headers=who("sm1"),
                              json={**POST, "agency_id": "ag-nope"})) == "agency_unknown"
    for name in ("sm1", "dh13", "mk1", "dh8", "sa1", "au1"):
        listed = client.get(f"{OPS}/social-calendar", headers=who(name))
        assert listed.status_code == 200 and len(listed.json()["items"]) == 1, name
    assert client.get(f"{OPS}/social-calendar", headers=who("cs1")).status_code == 403
    url = f"{OPS}/social-calendar/{entry['id']}"
    published = client.patch(url, headers=who("dh13"), json={"version": 1, "status": "published",
                                                             "postiz_ref": "post-42"})
    assert published.status_code == 200 and published.json()["status"] == "published"
    assert reason(client.patch(url, headers=who("sm1"), json={"version": 1, "status": "cancelled"})) == "state_changed"
    assert client.patch(url, headers=who("sm1"), json={"version": 2, "status": "cancelled"}).status_code == 200
    assert reason(client.patch(url, headers=who("sm1"), json={"version": 3, "title": "x"})) == "state_changed"
    window = client.get(f"{OPS}/social-calendar", headers=who("sm1"),
                        params={"from": "2030-01-06T00:00:00Z", "to": "2030-01-07T00:00:00Z"})
    assert window.json()["items"] == []


def _capture(client: TestClient, by: str = "sm1", **change: object) -> dict:
    made = client.post(f"{OPS}/leads", headers=who(by), json={**LEAD, **change})
    assert made.status_code == 201, made.text
    return made.json()


def test_a_lead_needs_consent_and_its_phone_is_masked(client: TestClient) -> None:
    refused = client.post(f"{OPS}/leads", headers=who("sm1"), json={**LEAD, "consent_contact": False})
    assert refused.status_code == 422 and reason(refused) == "consent_required"
    assert client.post(f"{OPS}/leads", headers=who("sm1"), json={**LEAD, "phone": "98123"}).status_code == 422
    lead = _capture(client, by="cs1")  # Support captures a caller too
    assert lead["phone"] == "+91******5678" and lead["status"] == "new" and lead["assignee_id"] is None
    assert client.post(f"{OPS}/leads", headers=who("io1"), json=LEAD).status_code == 403
    assert client.get(f"{OPS}/leads", headers=who("cs1")).status_code == 403  # capture only, no browsing
    for name in ("sm1", "dh13", "sa1", "au1"):
        items = client.get(f"{OPS}/leads", headers=who(name)).json()["items"]
        assert [i["phone"] for i in items] == ["+91******5678"], name
    assert client.get(f"{OPS}/leads/{lead['id']}", headers=who("dh13")).json()["phone"] == "+91******5678"


def test_the_assignee_works_the_lead_through_the_workspace_claim(client: TestClient, db: Database) -> None:
    lead = _capture(client)
    queue = client.get(f"{OPS}/departments/D13/queue", headers=who("sm1"), params={"kind": "lead"}).json()
    assert [i["ref"] for i in queue["items"]] == [lead["id"]] and queue["items"][0]["sla_due_at"] is not None
    assert reason(client.post(f"{OPS}/leads/{lead['id']}/status", headers=who("sm2"),
                              json={"status": "contacted"})) == "department_scope"  # not the assignee
    claimed = client.post(f"{OPS}/work-items/lead/{lead['id']}/claim", headers=who("sm1"))
    assert claimed.status_code == 200, claimed.text
    assert client.post(f"{OPS}/work-items/lead/{lead['id']}/claim", headers=who("mk1")).status_code == 403
    full = client.get(f"{OPS}/leads/{lead['id']}", headers=who("sm1")).json()
    assert full["phone"] == "+919812345678" and full["assignee_id"] == "stf-sm1"
    assert client.get(f"{OPS}/leads/{lead['id']}", headers=who("sm2")).json()["phone"] == "+91******5678"
    assert [i["id"] for i in client.get(f"{OPS}/leads", headers=who("sm1"), params={"mine": True}).json()["items"]] \
        == [lead["id"]]
    assert client.get(f"{OPS}/leads", headers=who("sm2"), params={"mine": True}).json()["items"] == []
    with db.session_factory() as s:
        kinds = [e.kind for e in s.scalars(select(StaffAuditEvent).where(StaffAuditEvent.subject == lead["id"]))]
    assert kinds.count("d13.lead_phone_viewed") == 1
    contacted = client.post(f"{OPS}/leads/{lead['id']}/status", headers=who("sm1"), json={"status": "contacted"})
    assert contacted.status_code == 200 and contacted.json()["status"] == "contacted"
    assert reason(client.post(f"{OPS}/leads/{lead['id']}/status", headers=who("sm1"),
                              json={"status": "closed"})) == "reason_required"
    mismatch = client.post(f"{OPS}/leads/{lead['id']}/convert", headers=who("sm1"), json={"customer_id": "c-other"})
    assert mismatch.status_code == 409 and reason(mismatch) == "phone_mismatch"
    assert reason(client.post(f"{OPS}/leads/{lead['id']}/convert", headers=who("sm1"),
                              json={"customer_id": "c-none"})) == "customer_not_found"
    done = client.post(f"{OPS}/leads/{lead['id']}/convert", headers=who("sm1"), json={"customer_id": "c-meera"})
    assert done.status_code == 200 and done.json()["status"] == "converted" and done.json()["customer_id"] == "c-meera"
    assert client.get(f"{OPS}/leads/{lead['id']}", headers=who("sm1")).json()["phone"] == "+91******5678"  # finished
    assert reason(client.post(f"{OPS}/leads/{lead['id']}/status", headers=who("dh13"),
                              json={"status": "contacted"})) == "state_changed"
    queue = client.get(f"{OPS}/departments/D13/queue", headers=who("sm1"), params={"kind": "lead"}).json()
    assert queue["items"] == []


def test_the_head_closes_and_retention_erases_the_phone(client: TestClient, db: Database) -> None:
    lead = _capture(client)
    closed = client.post(f"{OPS}/leads/{lead['id']}/status", headers=who("dh13"),
                         json={"status": "closed", "reason_code": "not_interested"})
    assert closed.status_code == 200 and closed.json()["close_reason"] == "not_interested"
    settings = make_settings(**ON)
    assert run_lead_retention(db, settings, NOW + timedelta(days=89)) == {"erased": 0}
    assert run_lead_retention(db, settings, NOW + timedelta(days=91)) == {"erased": 1}
    assert run_lead_retention(db, settings, NOW + timedelta(days=92)) == {"erased": 0}
    with db.session_factory() as s:
        row = s.get(MarketingLead, lead["id"])
        assert row.phone_e164 is None and row.phone_erased_at is not None and row.name == "Meera Iyer"
    view = client.get(f"{OPS}/leads/{lead['id']}", headers=who("dh13")).json()
    assert view["phone"] is None and view["phone_erased"] is True
    tasks = {t.name: t for t in runner.TASKS}
    assert tasks["lead_retention"].enabled(settings) and not tasks["lead_retention"].enabled(make_settings())


def test_the_routes_are_absent_without_the_switch(db: Database, tmp_path: Path, clock: Clock) -> None:
    off = next(gates_app(db, tmp_path / "kyc2", now=clock))
    assert off.get(f"{OPS}/leads", headers=who("sm1")).status_code == 404
    assert off.get(f"{OPS}/social-calendar", headers=who("sm1")).status_code == 404
