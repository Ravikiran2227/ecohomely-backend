"""S1-T6 (FINAL_BUILD_PACK section 3.1; PROPOSED contract R1 sections 7-8; CR-B-F1-1, 4, 7, 12, 13, 14, 15; CR-A11h):
scoped reveals, the two-person Instant re-block, the console staff tools and the Pilot cap on the visit day. SQLite with
real transactions; Entra-shaped staff tokens. Synthetic data only; no network."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.customers.models import Customer
from app.db.session import Database
from app.jobs.models import Job
from app.onboarding.models import WorkerApplication
from app.scheduler.models import SchedulerHeartbeat
from app.service_area.booking import bookings_today
from app.service_area.status_models import ServiceAreaPincode
from app.sos.models import ContactRevealGrant, SosAlert
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from tests.gates_support import API, NOT_SERVABLE, NOW, SERVABLE, gates_app, key, reason, seed_staff, who
from tests.production_auth import TENANT

EXTRA = (("pa1", "pa", None), ("sa1", "sa", None), ("cm1", "cm", None), ("dh1", "dh", "D1"), ("bo1", "bo", None),
         ("dh4b", "dh", "D4"))
REVEALS = f"{API}/operations/reveals"


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> Any:
        return self.now


def _job(s: Any, job_id: str, status: str, worker: str | None = "w-1001", customer: str = "c-r1",
         scheduled: Any = None, timing: str = "asap", pincode: str | None = None) -> None:
    s.add(Job(id=job_id, customer_id=customer, customer_name="Meena Iyer", service_category="Cleaning",
              package_name="Bathroom", address="1 Test Street", area="MVP Colony", latitude=17.7, longitude=83.3,
              scheduled_at=scheduled or NOW + timedelta(hours=2), estimated_duration_minutes=60, priority="normal",
              status=status, assigned_worker_id=worker, booking_timing=timing, service_pincode=pincode,
              created_at=NOW - timedelta(hours=1), updated_at=NOW))


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        for name, role, head in EXTRA:
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name.upper(), active=True))
            s.flush()
            s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if head:
                s.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=head,
                                                is_head=True, granted_by="test"))
        s.add(Customer(id="c-r1", name="Meena Iyer", active=True, phone_e164="+919800000031"))
        s.flush()
        _job(s, "j-r1", "accepted")
        _job(s, "j-r2", "completed")
        s.flush()
        s.add(SosAlert(job_id="j-r1", reporter_type="customer", reporter_id="c-r1", worker_id="w-1001",
                       status="open", created_at=NOW - timedelta(minutes=5)))
        s.add(WorkerApplication(id="app-r1", auth_subject="uid-r1", name="New Partner", phone="+919800000041",
                                service_categories=["Cleaning"], status="submitted", created_at=NOW, updated_at=NOW))
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock)


def _sos_ref(db: Database) -> str:
    with db.session_factory() as s:
        return f"sos-{s.scalar(select(SosAlert.id))}"


def _reveal(client: TestClient, name: str, party: str, subject: str, kind: str, ref: str,
            reason_code: str | None = "safety_check", **extra: Any) -> Any:
    body = {"party": party, "subject_id": subject, "context": {"kind": kind, "ref": ref}, **extra}
    if reason_code is not None:
        body["reason_code"] = reason_code
    return client.post(REVEALS, headers=who(name), json=body)


# --- E-165 / E-166 ----------------------------------------------------------------------------------------------------


def test_a_partner_job_reveal_is_scoped_reused_and_stops_with_the_job(client: TestClient, db: Database,
                                                                     clock: Clock) -> None:
    first = _reveal(client, "io1", "partner", "w-1001", "job", "j-r1", "contact_about_job")
    assert first.status_code == 200, first.text
    grant = first.json()
    assert grant["phone"] and grant["reused"] is False and grant["grant_id"].startswith("rg-")
    assert grant["expires_at"] == (NOW + timedelta(minutes=120)).isoformat()
    clock.now = NOW + timedelta(minutes=30)
    again = _reveal(client, "io1", "partner", "w-1001", "job", "j-r1", "contact_about_job").json()
    assert again["reused"] is True and again["grant_id"] == grant["grant_id"]
    assert again["expires_at"] == grant["expires_at"]  # never extended
    assert _reveal(client, "dh4", "partner", "w-1001", "job", "j-r1").status_code == 200
    for name in ("cs1", "pm1", "dh2", "fo1"):
        refused = _reveal(client, name, "partner", "w-1001", "job", "j-r1")
        assert refused.status_code == 403 and reason(refused) == "role_required", name
    done = _reveal(client, "io1", "partner", "w-1001", "job", "j-r2")
    assert done.status_code == 409 and reason(done) == "context_not_active"
    other = _reveal(client, "io1", "partner", "w-2002", "job", "j-r1")
    assert other.status_code == 404 and reason(other) == "subject_unknown"
    with db.session_factory() as s:
        events = list(s.scalars(select(StaffAuditEvent).where(StaffAuditEvent.kind == "contact.revealed")))
        assert len(events) == 3 and all("+91" not in str(e.after) for e in events)


def test_sos_reveals_for_both_parties_end_when_the_sos_closes(client: TestClient, db: Database) -> None:
    ref = _sos_ref(db)
    for name in ("cs1", "oc1", "io1", "dh2"):  # customer during an SOS: CS, IO, OC, any DH (as E-105)
        assert _reveal(client, name, "customer", "c-r1", "sos", ref).status_code == 200, name
    assert _reveal(client, "cs1", "partner", "w-1001", "sos", ref).status_code == 200
    assert _reveal(client, "dh2", "partner", "w-1001", "sos", ref).status_code == 403  # partner: DH(D4) only
    with db.session_factory() as s, s.begin():
        alert = s.scalar(select(SosAlert))
        alert.status, alert.closed_at, alert.closed_by, alert.close_reason = "closed", NOW, "stf-io1", "resolved"
    closed = _reveal(client, "cs1", "customer", "c-r1", "sos", ref)
    assert closed.status_code == 409 and reason(closed) == "context_not_active"  # even inside the grant window
    assert _reveal(client, "cs1", "customer", "c-r1", "sos", "sos-999").status_code == 404


def test_verification_and_unverifiable_contexts(client: TestClient) -> None:
    ok = _reveal(client, "vo1", "partner", "app-r1", "verification_case", "app-r1", "verification_call")
    assert ok.status_code == 200 and ok.json()["phone"] == "+919800000041"
    assert _reveal(client, "io1", "partner", "app-r1", "verification_case", "app-r1").status_code == 403
    for name, kind in (("bo1", "booking"), ("cm1", "deletion_case"), ("cm1", "verification_case")):
        refused = _reveal(client, name, "customer", "c-r1", kind, "x-1")
        assert refused.status_code == 409 and reason(refused) == "context_unverifiable", kind
    for body_reason, why in ((None, "reason_required"), ("because", "reason_invalid"), ("other", "note_required")):
        bad = _reveal(client, "io1", "partner", "w-1001", "job", "j-r1", body_reason)
        assert bad.status_code == 422 and reason(bad) == why
    assert reason(_reveal(client, "io1", "customer", "c-r1", "job", "j-r1")) == "context_invalid"


def test_the_grant_list_joins_e105_and_is_scoped(client: TestClient, db: Database) -> None:
    _reveal(client, "io1", "partner", "w-1001", "job", "j-r1")
    _reveal(client, "vo1", "partner", "app-r1", "verification_case", "app-r1", "verification_call")
    with db.session_factory() as s, s.begin():
        sos = s.scalar(select(SosAlert))
        s.add(ContactRevealGrant(job_id="j-r1", party="customer", actor="stf-cs1", reason_code="safety_check",
                                 sos_id=sos.id, granted_at=NOW, expires_at=NOW + timedelta(hours=2)))
    url = f"{API}/operations/reveal-grants"
    body = client.get(url, headers=who("au1")).json()
    assert body["total"] == 3 and {i["source"] for i in body["items"]} == {"reveal", "sos_e105"}
    assert all("phone" not in i for i in body["items"])
    e105 = [i for i in body["items"] if i["source"] == "sos_e105"][0]
    assert e105["subject_id"] == "c-r1" and e105["context"]["kind"] == "sos"
    assert client.get(url, headers=who("sa1"), params={"actor": "stf-io1"}).json()["total"] == 1
    assert client.get(url, headers=who("sa1"), params={"subject_id": "app-r1"}).json()["total"] == 1
    scoped = client.get(url, headers=who("dh4b")).json()["items"]  # D4 staff: io1 (role); not vo1 (D11), cs1 (D9)
    assert [i["actor"] for i in scoped] == ["stf-io1"]
    assert client.get(url, headers=who("io1")).status_code == 403


# --- E-167 re-block ---------------------------------------------------------------------------------------------------


def test_the_reblock_is_two_person_and_only_outside_pilot_and_live(client: TestClient, db: Database) -> None:
    url = f"{API}/operations/service-areas/{{}}/reblock-proposals"
    body = {"reason_code": "owner_withdrew_confirmation"}
    pilot = client.post(url.format(SERVABLE), headers={**who("io1"), **key(1)}, json=body)
    assert pilot.status_code == 409 and reason(pilot) == "status_change_required"
    with db.session_factory() as s:
        blocked = s.scalar(select(ServiceAreaPincode.pincode).where(ServiceAreaPincode.instant_promotion_blocked.is_(True)))
    again = client.post(url.format(blocked), headers={**who("io1"), **key(2)}, json=body)
    assert again.status_code == 409 and reason(again) == "already_blocked"
    assert client.post(url.format(NOT_SERVABLE), headers={**who("dh2"), **key(3)}, json=body).status_code == 403
    made = client.post(url.format(NOT_SERVABLE), headers={**who("io1"), **key(4)}, json=body)
    assert made.status_code == 201, made.text
    item = made.json()
    assert item["change_kind"] == "reblock_instant" and item["status"] == "pending"
    dup = client.post(url.format(NOT_SERVABLE), headers={**who("dh4"), **key(5)}, json=body)
    assert dup.status_code == 409 and reason(dup) == "change_already_open"
    decide = f"{API}/operations/approvals/{item['id']}/decision"
    approved = client.post(decide, headers=who("dh4"), json={"decision": "approve"})
    assert approved.status_code == 200, approved.text
    with db.session_factory() as s:
        assert s.get(ServiceAreaPincode, NOT_SERVABLE).instant_promotion_blocked is True


# --- CR-A11h Pilot cap on the visit day -------------------------------------------------------------------------------


def test_a_scheduled_booking_counts_on_its_visit_day(db: Database) -> None:
    tomorrow = NOW + timedelta(days=1)
    with db.session_factory() as s, s.begin():
        _job(s, "j-c1", "validated", worker=None, pincode=SERVABLE)
        _job(s, "j-c2", "validated", worker=None, pincode=SERVABLE, scheduled=tomorrow, timing="scheduled")
    with db.session_factory() as s:
        assert bookings_today(s, SERVABLE, NOW) == 1  # the ASAP job; the scheduled one is not today's
        assert bookings_today(s, SERVABLE, tomorrow) == 1  # the scheduled one, on its visit day


# --- staff tools ------------------------------------------------------------------------------------------------------


def test_saved_views(client: TestClient) -> None:
    url = f"{API}/operations/me/saved-views"
    made = client.post(url, headers=who("cs1"), json={"screen": "tickets", "name": "Mine", "filters": {"status": "open"}})
    assert made.status_code == 201
    for body, why in (({"screen": "tickets", "name": "mine", "filters": {"a": 1}}, "name_taken"),
                      ({"screen": "Tickets!", "name": "x", "filters": {"a": 1}}, "screen_invalid"),
                      ({"screen": "tickets", "name": " ", "filters": {"a": 1}}, "name_invalid"),
                      ({"screen": "tickets", "name": "x", "filters": {}}, "no_filters"),
                      ({"screen": "tickets", "name": "x", "filters": {"q": "9800000031"}}, "sensitive_filter"),
                      ({"screen": "tickets", "name": "y", "filters": {"q": ["a@b.co"]}}, "sensitive_filter")):
        answer = client.post(url, headers=who("cs1"), json=body)
        assert reason(answer) == why, why
    assert client.get(url, headers=who("io1")).json()["items"] == []  # own views only
    view_id = made.json()["id"]
    assert client.delete(f"{url}/{view_id}", headers=who("io1")).status_code == 404
    assert client.delete(f"{url}/{view_id}", headers=who("cs1")).status_code == 204
    for n in range(20):
        client.post(url, headers=who("cs1"), json={"screen": "jobs", "name": f"v{n}", "filters": {"n": n}})
    full = client.post(url, headers=who("cs1"), json={"screen": "jobs", "name": "v21", "filters": {"n": 1}})
    assert full.status_code == 409 and reason(full) == "views_limit"


def test_presence(client: TestClient, clock: Clock) -> None:
    url = f"{API}/operations/presence/job:j-r1"
    assert client.put(url, headers=who("cs1")).json()["others"] == []
    seen = client.put(url, headers=who("io1")).json()["others"]
    assert [o["staff_id"] for o in seen] == ["stf-cs1"] and set(seen[0]) == {"staff_id", "display_name", "since"}
    clock.now = NOW + timedelta(seconds=61)
    assert client.put(url, headers=who("io1")).json()["others"] == []  # cs1 went quiet
    assert client.delete(url, headers=who("io1")).status_code == 204
    assert client.put(f"{API}/operations/presence/bad resource", headers=who("io1")).status_code == 422


def test_incidents_and_acknowledge(client: TestClient, db: Database) -> None:
    with db.session_factory() as s, s.begin():
        s.add(SchedulerHeartbeat(task="kpi_snapshot", instance_id="i-1", last_started_at=NOW, last_status="error",
                                 consecutive_failures=2, updated_at=NOW))
    # Project-head decision 19 Nov 2026 (guard-list item 3): staff only; reads SA, PA, AU; acknowledge SA, PA; the
    # paths are /system-alerts (renamed from /system-incidents; the old paths no longer exist).
    assert client.get(f"{API}/operations/system-incidents", headers=who("sa1")).status_code == 404
    assert client.get(f"{API}/operations/system-alerts").status_code == 401
    for name in ("oc1", "io1", "dh1", "cs1"):
        assert client.get(f"{API}/operations/system-alerts", headers=who(name)).status_code == 403, name
    for name in ("sa1", "pa1"):
        assert client.get(f"{API}/operations/system-alerts", headers=who(name)).status_code == 200, name
    listed = client.get(f"{API}/operations/system-alerts", headers=who("au1")).json()["items"]
    assert [(i["incident_id"], i["acknowledged"]) for i in listed] == [("sched-kpi_snapshot", False)]
    url = f"{API}/operations/system-alerts/sched-kpi_snapshot/acknowledge"
    assert client.post(url).status_code == 401
    for name in ("io1", "au1", "oc1"):
        assert client.post(url, headers=who(name), json={"reason_code": "looking"}).status_code == 403, name
    done = client.post(url, headers=who("pa1"), json={"reason_code": "looking"})
    assert done.status_code == 200 and done.json()["acknowledged_by"] == "stf-pa1"
    assert reason(client.post(url, headers=who("pa1"), json={"reason_code": "looking"})) == "already_acknowledged"
    with db.session_factory() as s, s.begin():  # recovered, then failing again: a new, unacknowledged run
        s.get(SchedulerHeartbeat, "kpi_snapshot").consecutive_failures = 1
    assert client.get(f"{API}/operations/system-alerts", headers=who("pa1")).json()["items"][0]["acknowledged"] is False
    assert client.post(f"{API}/operations/system-alerts/sched-none/acknowledge", headers=who("pa1"),
                       json={"reason_code": "x"}).status_code == 404


def test_flags_are_switches_only(client: TestClient) -> None:
    body = client.get(f"{API}/operations/flags", headers=who("pa1")).json()
    assert body["editable"] is False and body["items"]
    assert all(isinstance(i["value"], bool) for i in body["items"])
    text = str(body).lower().replace("staff_password_only_enabled", "")  # a switch's name, not a value
    assert not any(w in text for w in ("secret", "password", "key_id", "url"))
    assert client.get(f"{API}/operations/flags", headers=who("cs1")).status_code == 403


def test_availability_exceptions(client: TestClient, db: Database) -> None:
    base = f"{API}/operations/partners/w-1001/availability"
    window = {"from": (NOW + timedelta(hours=1)).isoformat(), "to": (NOW + timedelta(hours=3)).isoformat()}
    impact = client.get(f"{base}/impact", headers=who("pm1"), params=window).json()
    assert "j-r1" in [j["job_id"] for j in impact["jobs"]]
    clash = client.post(f"{base}/exceptions", headers=who("pm1"), json={**window, "reason_code": "leave"})
    assert clash.status_code == 409 and reason(clash) == "schedule_conflict" and "j-r1" in clash.json()["error"]["details"]["job_ids"]
    free = {"from": (NOW + timedelta(days=3)).isoformat(), "to": (NOW + timedelta(days=4, hours=1)).isoformat(),
            "reason_code": "leave"}
    made = client.post(f"{base}/exceptions", headers=who("io1"), json=free)
    assert made.status_code == 201, made.text
    assert len(made.json()["dates"]) == 2
    assert len(client.get(base, headers=who("dh4")).json()["exceptions"]) == 2
    long = {**free, "to": (NOW + timedelta(days=40)).isoformat()}
    assert reason(client.post(f"{base}/exceptions", headers=who("pm1"), json=long)) == "window_too_long"
    assert reason(client.post(f"{base}/exceptions", headers=who("pm1"),
                              json={**free, "to": free["from"]})) == "window_invalid"
    assert client.get(base, headers=who("dh7")).status_code == 403
    assert client.get(f"{API}/operations/partners/w-none/availability", headers=who("pm1")).status_code == 404


def test_customer_account_block_restore_correct(client: TestClient, db: Database) -> None:
    base = f"{API}/operations/customers/c-r1"
    view = client.get(f"{base}/account", headers=who("cm1")).json()
    assert view["state"] == "active" and view["name_masked"] == "Meena I." and "9800000031" not in str(view)
    assert view["account_hold_active"] == "unknown"
    blocked = client.post(f"{base}/block", headers=who("dh1"), json={"reason_code": "fraud_check"})
    assert blocked.status_code == 200 and blocked.json()["state"] == "blocked"
    assert reason(client.post(f"{base}/block", headers=who("cm1"), json={"reason_code": "x"})) == "already_blocked"
    assert client.post(f"{base}/restore", headers=who("cm1"), json={"reason_code": "cleared"}).json()["state"] == "active"
    assert reason(client.post(f"{base}/restore", headers=who("cm1"), json={"reason_code": "x"})) == "not_blocked"
    assert reason(client.post(f"{base}/correct", headers=who("cm1"), json={"reason_code": "typo"})) == "nothing_to_correct"
    assert reason(client.post(f"{base}/correct", headers=who("cm1"),
                              json={"email": "a@b.co", "reason_code": "typo"})) == "email_not_in_05"
    fixed = client.post(f"{base}/correct", headers=who("cm1"), json={"name": "Meena R Iyer", "reason_code": "typo"})
    assert fixed.status_code == 200 and [h["kind"] for h in fixed.json()["history"]][:1] == ["customer.corrected"]
    for name in ("dh4", "cs1"):
        assert client.get(f"{base}/account", headers=who(name)).status_code == 403
    with db.session_factory() as s:
        assert s.get(Customer, "c-r1").name == "Meena R Iyer"
