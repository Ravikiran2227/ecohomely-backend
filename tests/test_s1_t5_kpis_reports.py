"""S1-T5 (FINAL_BUILD_PACK section 3.1; PROPOSED contract R1 section 6; E-160 to E-164, E-123 health, CR-B-F1-3, 9,
10): KPI definitions and snapshots, role scoping, the W4 report reads. SQLite with real transactions; Entra-shaped
staff tokens. Synthetic data only; no network."""

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.consent.models import ConsentRecord
from app.customers.models import Customer
from app.db.session import Database
from app.gates.pincodes import WorkerServicePincode
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.onboarding.models import WorkerApplication
from app.payments.models import Payment
from app.reconciliation import kpis
from app.reconciliation.models import KpiSnapshot
from app.scheduler.models import SchedulerHeartbeat
from app.service_area.status_models import ServiceAreaWaitlist
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from app.teams.service import phone_masked
from app.workers.models import Worker
from tests.conftest import make_settings
from tests.gates_support import API, NOW, SERVABLE, gates_app, reason, seed_staff, who
from tests.production_auth import TENANT

ON = {"kpi_reports_enabled": True}
T = NOW - timedelta(hours=1)  # 2030-01-01 05:00 UTC = 10:30 IST, inside the IST day 2030-01-01
SNAP_DAY = date(2030, 1, 2)  # periods ending 2030-01-02 00:00 IST
EXTRA_STAFF = (("pa1", "pa", None), ("sa1", "sa", None), ("cm1", "cm", None), ("dh1", "dh", "D1"),
               ("dh3", "dh", "D3"), ("bo1", "bo", None))


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> Any:
        return self.now


def _event(session: Any, job_id: str, kind: str, at: datetime, to_status: str | None = None) -> None:
    session.add(JobEvent(job_id=job_id, event_type=kind, to_status=to_status, actor_type="system", created_at=at))


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        for name, role, head in EXTRA_STAFF:
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name, active=True))
            s.flush()
            s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if head:
                s.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=head,
                                                is_head=True, granted_by="test"))
        s.add_all([Worker(id="w-k1", workforce_type="vendor_worker", name="Sita Devi Rao", phone="+919800000001",
                          service_category="Cleaning", active=True),
                   Worker(id="w-k2", workforce_type="vendor_worker", name="Gone Partner", phone="+919800000002",
                          service_category="Cleaning", active=False)])
        s.flush()
        for wid in ("w-k1", "w-k2"):
            s.add(WorkerServicePincode(worker_id=wid, pincode=SERVABLE, approved_by="stf-vo1", approved_at=T))
        for cid, name, phone in (("c-k1", "Meena Iyer", "+919800000011"), ("c-k2", "Arun B", "+919800000012"),
                                 ("c-k3", "Lata", "+919800000013")):
            s.add(Customer(id=cid, name=name, active=True, phone_e164=phone))
        s.flush()
        for cid in ("c-k1", "c-k2", "c-k3"):
            s.add(ServiceAreaWaitlist(pincode=SERVABLE, product="regular", customer_id=cid, consent_channel="sms",
                                      consent_purpose="service_availability", consent_text_version="v1",
                                      created_at=T - timedelta(days=3)))
        s.flush()
        s.add(ConsentRecord(subject_type="customer", subject_id="c-k3", channel="sms", purpose="service_availability",
                            opt_in=False, text_version="v1", source="app", recorded_by="customer:c-k3",
                            recorded_at=T - timedelta(days=1)))
        for jid in ("j-k1", "j-k2", "j-k3"):
            s.add(Job(id=jid, customer_id="c-k1", customer_name="Meena Iyer", service_category="Cleaning",
                      package_name="Bathroom", address="1 Test Street", area="MVP Colony", latitude=17.7,
                      longitude=83.3, scheduled_at=T, estimated_duration_minutes=60, priority="normal",
                      status="ready_for_dispatch", service_pincode=SERVABLE, created_at=T - timedelta(hours=1),
                      updated_at=T))
        s.flush()
        for jid in ("j-k1", "j-k2", "j-k3"):
            _event(s, jid, "dispatch_ready", T)
        _event(s, "j-k1", "accepted", T + timedelta(minutes=5))
        _event(s, "j-k2", "accepted", T + timedelta(minutes=20))
        _event(s, "j-k1", "quality_passed", T + timedelta(hours=2), to_status="completed")
        for oid, status in (("o-k1", "accepted"), ("o-k2", "rejected"), ("o-k3", "cancelled")):
            s.add(JobOffer(id=oid, job_id="j-k1", worker_id="w-k1", offered_at=T, expires_at=T + timedelta(minutes=5),
                           status=status, priority="normal",
                           response_at=None if status == "cancelled" else T + timedelta(minutes=1),
                           rejection_reason="busy" if status == "rejected" else None))
        s.add(Payment(id="pay-k1", job_id="j-k1", kind="advance", provider="mock", provider_order_id="order_k1",
                      receipt="rcpt_k1", amount_minor=50_000, currency="INR", status="captured",
                      provider_payment_id="pay_k1", captured_at=T, expires_at=T + timedelta(minutes=15),
                      created_at=T, updated_at=T))
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _snapshot(db: Database) -> int:
    with db.session_factory() as s, s.begin():
        return kpis.snapshot(s, make_settings(), SNAP_DAY, NOW + timedelta(days=1))


def _values(db: Database) -> dict[tuple[str, str | None], KpiSnapshot]:
    with db.session_factory() as s:
        return {(r.kpi_code, r.pincode): r for r in s.scalars(select(KpiSnapshot))}


def _items(client: TestClient, name: str, **params: Any) -> Any:
    return client.get(f"{API}/operations/kpis", headers=who(name), params=params)


# --- the snapshot task ------------------------------------------------------------------------------------------------


def test_the_snapshot_computes_the_05_kpis_and_marks_the_rest_not_available(db: Database) -> None:
    assert _snapshot(db) > len(kpis.KPIS) - 1
    assert _snapshot(db) == 0  # once per period end
    v = _values(db)
    tta = v[("d4.time_to_assign", None)]
    assert (tta.value, tta.denominator, tta.status, tta.unit) == (12.5, 2, "ok", "minutes")
    assert (v[("d4.assigned_within_target", None)].numerator, v[("d4.assigned_within_target", None)].denominator) == (1, 3)
    assert v[("d4.fill_rate", SERVABLE)].value == pytest.approx(0.6667)
    assert (v[("d2.offer_acceptance_instant", None)].numerator,
            v[("d2.offer_acceptance_instant", None)].denominator) == (1, 2)  # the system-withdrawn offer is excluded
    assert v[("d1.waitlist_size", SERVABLE)].value == 1  # c-k1 converted, c-k3 withdrawn
    assert v[("d2.verified_partners", SERVABLE)].value == 1  # the inactive partner is not counted
    assert (v[("d10.rework_rate", None)].value, v[("d10.rework_rate", None)].denominator) == (0.0, 1)
    assert v[("d7.payment_failure_instant", None)].value == 0.0
    assert v[("d7.payment_failure_tolet", None)].value is None  # no orders: no ratio, never an estimate
    for code, why in (("d3.on_time_rate", "read_model_missing"), ("d12.api_availability", "source_not_in_05"),
                      ("d9.first_response_time", "not_built")):
        row = v[(code, None)]
        assert (row.status, row.not_available_reason, row.value) == ("not_available", why, None)
    week = v[("d4.fill_rate", SERVABLE)]
    assert week.period_end - week.period_start == timedelta(days=7)


def test_the_daily_task_waits_for_the_hour(db: Database) -> None:
    settings = make_settings(kpi_reports_enabled=True)
    assert kpis.daily(db, settings, datetime(2030, 1, 1, 20, 0, tzinfo=NOW.tzinfo)) == {"skipped": "before_hour"}
    done = kpis.daily(db, settings, datetime(2030, 1, 1, 22, 0, tzinfo=NOW.tzinfo))  # 03:30 IST on 2 Jan
    assert done["period_end"] == "2030-01-02" and done["rows"] > 0
    assert kpis.daily(db, settings, datetime(2030, 1, 1, 23, 0, tzinfo=NOW.tzinfo))["rows"] == 0


# --- E-160 / E-161 ----------------------------------------------------------------------------------------------------


def test_the_routes_are_absent_while_off(db: Database, tmp_path: Path) -> None:
    for off in gates_app(db, tmp_path / "kyc"):
        for path in ("kpis/definitions", "kpis", "system-health", "reports/partner-coverage", "price-book",
                     "receipts", "service-areas/waitlist"):
            assert off.get(f"{API}/operations/{path}", headers=who("sa1")).status_code == 404, path
        centre = off.get(f"{API}/operations/command-center", headers=who("sa1")).json()
        assert not {"health", "kpis"} & set(centre["departments"]["D4"])  # the T-I shape, unchanged while off


def test_definitions_for_every_staff_role(client: TestClient) -> None:
    for name in ("cs1", "vo1", "fo1", "pa1"):
        answer = client.get(f"{API}/operations/kpis/definitions", headers=who(name))
        assert answer.status_code == 200
    body = answer.json()
    assert len(body["items"]) == len(kpis.KPIS) and body["definition_version"] == "p4-v0.14"
    assert {i["department"] for i in body["items"]} == {"D1", "D2", "D3", "D4", "D7", "D8", "D9", "D10", "D11",
                                                         "D12"}  # D8: contract 17.4 marketing KPIs
    assert client.get(f"{API}/operations/kpis/definitions").status_code == 401


def test_reads_are_scoped_to_the_callers_departments(client: TestClient, db: Database) -> None:
    _snapshot(db)

    def departments(name: str) -> set[str]:
        answer = _items(client, name, limit=500)
        assert answer.status_code == 200, answer.text
        return {i["department"] for i in answer.json()["items"]}

    assert departments("fo1") == {"D7", "D8"} and departments("dh7") == {"D7", "D8"}  # 17.4: finance sees marketing
    assert departments("io1") == {"D4"} and departments("dh4") == {"D4"}
    assert departments("cs1") == {"D9"} and departments("cm1") == {"D1"}
    assert "D7" not in departments("pa1") and len(departments("pa1")) == 8
    assert "D8" not in departments("pa1")  # 17.4: marketing KPIs are not PA's
    assert len(departments("au1")) == 10 and len(departments("sa1")) == 10
    for name, dept in (("cs1", "D7"), ("pa1", "D7"), ("io1", "D1"), ("dh4", "D7")):
        answer = _items(client, name, department=dept)
        assert answer.status_code == 403 and reason(answer) == "department_scope", name
    assert _items(client, "cs1", kpi_code="d7.reconciliation_gaps").status_code == 403
    item = _items(client, "io1", kpi_code="d4.fill_rate", pincode=SERVABLE).json()["items"]
    assert [(i["pincode"], i["label_note"]) for i in item] == [(SERVABLE, "baseline definition, to be tuned")]
    na = _items(client, "dh3", department="D3").json()["items"]
    assert na and all(i["status"] == "not_available" and i["not_available_reason"] == "read_model_missing" and
                      i["value"] is None for i in na)
    assert _items(client, "sa1", **{"from": "2030-01-03"}).json()["items"] == []
    assert len(_items(client, "sa1", **{"from": "2030-01-02", "to": "2030-01-02"}).json()["items"]) > 0


def test_the_command_centre_health(client: TestClient, db: Database, clock: Clock) -> None:
    _snapshot(db)
    url = f"{API}/operations/command-center"
    body = client.get(url, headers=who("sa1")).json()
    departments = body["departments"]
    assert set(departments) == {"D4", "D9", "D11", "D7"}  # still an object keyed by department (CR-B-F1-5)
    assert departments["D4"]["health"] == "breach"  # three jobs waited past the 10-minute target
    assert departments["D9"]["health"] == "ok" and departments["D7"]["health"] == "ok"
    assert [k["kpi_code"] for k in departments["D4"]["kpis"]][:2] == ["d4.time_to_assign",
                                                                     "d4.assigned_within_target"]
    assert all(k["status"] == "ok" and "pincode" not in k for k in departments["D4"]["kpis"])
    with db.session_factory() as s, s.begin():  # a KYC application due in 20 minutes: warn (window 30 minutes)
        s.add(WorkerApplication(id="app-k1", auth_subject="uid-k1", name="New Partner", phone="+919800000021",
                                service_categories=["Cleaning"], status="submitted", created_at=NOW - timedelta(hours=47, minutes=40),
                                updated_at=NOW))
    assert client.get(url, headers=who("sa1")).json()["departments"]["D11"]["health"] == "warn"
    clock.now = NOW + timedelta(minutes=30)
    assert client.get(url, headers=who("sa1")).json()["departments"]["D11"]["health"] == "breach"
    assert "D7" not in client.get(url, headers=who("dh4")).json()["departments"]


# --- E-162 / E-163 / E-164 --------------------------------------------------------------------------------------------


def test_partner_coverage(client: TestClient) -> None:
    url = f"{API}/operations/reports/partner-coverage"
    for name in ("pm1", "io1", "dh2", "dh4"):
        assert client.get(url, headers=who(name)).status_code == 200, name
    body = client.get(url, headers=who("pm1")).json()
    mine = [i for i in body["items"] if i["pincode"] == SERVABLE]
    [label] = {i["area_label"] for i in mine}  # CR-B-S2-5: the first area name, else the zone
    assert isinstance(label, str) and label
    assert mine == [{"pincode": SERVABLE, "area_label": label, "service": "Cleaning", "verified_active_partners": 1,
                     "below_threshold": "NOT_EVALUATED"}]
    drill = client.get(url, headers=who("pm1"), params={"pincode": SERVABLE}).json()
    assert drill["partners"] == [{"worker_id": "w-k1", "name_masked": "Sita R.", "service": "Cleaning"}]
    assert client.get(url, headers=who("dh7")).status_code == 403
    assert client.get(url, headers=who("cs1")).status_code == 403


def test_instant_coverage(client: TestClient, clock: Clock) -> None:
    url = f"{API}/operations/reports/instant-coverage"
    row = [i for i in client.get(url, headers=who("io1"), params={"pincode": SERVABLE}).json()["items"]]
    assert len(row) == 1
    item = row[0]
    assert isinstance(item["area_label"], str) and item["area_label"]  # CR-B-S2-5
    assert (item["verified_partners"], item["released_7d"], item["jobs_7d"]) == (1, 3, 3)
    assert item["fill_rate_7d"] == pytest.approx(0.6667) and item["time_to_assign_minutes_median_7d"] == 12.5
    assert item["estimated_travel"] == "NOT_EVALUATED" and item["go_live_criteria"] == "NOT_EVALUATED"
    for name in ("sa1", "dh4"):
        assert client.get(url, headers=who(name)).status_code == 200
    for name in ("pm1", "dh2", "cs1"):
        assert client.get(url, headers=who(name)).status_code == 403


def test_system_health(client: TestClient, db: Database) -> None:
    url = f"{API}/operations/system-health"
    ok = client.get(url, headers=who("pa1")).json()
    assert ok["health"] == "ok" and ok["error_tracker"] == "not_configured" and ok["ready"] is True
    with db.session_factory() as s, s.begin():
        s.add(SchedulerHeartbeat(task="kpi_snapshot", instance_id="i-1", last_started_at=T, last_finished_at=T,
                                 last_status="error", consecutive_failures=2, next_run_at=NOW - timedelta(minutes=5),
                                 updated_at=T))
    bad = client.get(url, headers=who("oc1")).json()
    assert bad["health"] == "degraded" and bad["open_alerts_by_kind"]["scheduler_task_failing"] == 1
    assert bad["scheduler_tasks"][0]["lag_seconds"] == 300
    for name in ("io1", "dh2", "sa1"):
        assert client.get(url, headers=who(name)).status_code == 200
    assert client.get(url, headers=who("cs1")).status_code == 403


# --- CR-B-F1-3 / 9 / 10 -----------------------------------------------------------------------------------------------


def test_the_waitlist_read_is_masked(client: TestClient) -> None:
    url = f"{API}/operations/service-areas/waitlist"
    counts = client.get(url, headers=who("cm1")).json()["counts"]
    assert {"pincode": SERVABLE, "active": 1, "withdrawn": 1, "converted": 1} in counts
    page = client.get(url, headers=who("dh1"), params={"pincode": SERVABLE}).json()
    assert {(i["status"], i["phone_masked"]) for i in page["items"]} == {
        ("converted", phone_masked("+919800000011")), ("active", phone_masked("+919800000012")),
        ("withdrawn", phone_masked("+919800000013"))}
    assert all(i["phone_masked"].startswith("+91*") for i in page["items"])
    assert "9800000012" not in str(page)
    for name in ("dh4", "dh3"):
        assert client.get(url, headers=who(name)).status_code == 200
    for name in ("dh7", "cs1", "io1"):
        assert client.get(url, headers=who(name)).status_code == 403


def test_the_price_book_read_and_text_only_proposals(client: TestClient, db: Database) -> None:
    book = client.get(f"{API}/operations/price-book", headers=who("bo1"))
    assert book.status_code == 200
    body = book.json()
    assert body["version"] == "instant-v1" and body["all_final"] is False
    assert {i["price_status"] for i in body["items"]} == {"provisional"}
    assert client.get(f"{API}/operations/price-book", headers=who("cs1")).status_code == 403
    url = f"{API}/operations/price-book/proposals"
    for text in ("Make the basic package 450", "Lower it by Rs 50", "₹ less for students"):
        refused = client.post(url, headers=who("dh3"), json={"text": text})
        assert refused.status_code == 422 and reason(refused) == "amount_not_allowed", text
    done = client.post(url, headers=who("dh3"), json={"text": "Offer a weekend package for 2 bathrooms."})
    assert done.status_code == 201 and done.json()["effect"] == "none"
    for name in ("dh4", "fo1", "sa1"):
        assert client.post(url, headers=who(name), json={"text": "x"}).status_code == 403
    from app.audit.models import StaffAuditEvent

    with db.session_factory() as s:
        assert s.scalar(select(func.count()).select_from(StaffAuditEvent).where(
            StaffAuditEvent.kind == "price_book.proposal")) == 1


def test_receipts(client: TestClient) -> None:
    url = f"{API}/operations/receipts"
    body = client.get(url, headers=who("fa1")).json()
    mine = [i for i in body["items"] if i["payment_id"] == "pay-k1"]
    assert mine and mine[0]["customer_label"] == "Meena I." and mine[0]["receipt"] == "rcpt_k1"
    assert mine[0]["invoice_number"] is None and body["invoice_status"] == "not_built_gst_open"
    assert client.get(url, headers=who("fo1"), params={"from": "2030-01-02"}).json()["items"] == []
    assert client.get(url, headers=who("au1"), params={"to": "2030-01-01"}).status_code == 200
    for name in ("cs1", "dh7", "sa1"):
        assert client.get(url, headers=who(name)).status_code == 403
