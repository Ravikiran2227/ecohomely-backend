"""Console request (T-140, T-141): the audit trail of one record and the KPI time series. SQLite; Entra-shaped staff
tokens; synthetic data only; no network."""

from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.audit.service import record
from app.db.session import Database
from app.reconciliation import kpis
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from tests.conftest import make_settings
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who
from tests.production_auth import TENANT

ON = {"kpi_reports_enabled": True}


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        for name, role, head in (("dh10", "dh", "D10"), ("sa1", "sa", None), ("pa1", "pa", None)):
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name, active=True))
            s.flush()
            s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
            if head:
                s.add(StaffDepartmentAssignment(id=f"d-{name}", staff_id=f"stf-{name}", department=head,
                                                is_head=True, granted_by="test"))
        record(s, kind="review.hidden", actor="stf-qr1", subject="rt-1", now=NOW, roles=("qr",), department="D10",
               reason_code="abusive", before={"state": "visible"},
               after={"state": "hidden", "phone_e164": "+919000000001", "nested": [{"email": "a@b.c"}],
                      "note": "checked"})
        record(s, kind="review.hidden", actor="stf-qr1", subject="rt-2", now=NOW, roles=("qr",), department="D10")
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=lambda: NOW, **ON)


def test_the_audit_trail_of_one_record(client: TestClient) -> None:
    url = f"{API}/operations/audit"
    params = {"record_type": "review", "record_id": "rt-1"}
    body = client.get(url, headers=who("dh10"), params=params)
    assert body.status_code == 200, body.text
    [item] = body.json()["items"]
    assert (item["subject"], item["kind"], body.json()["record_type"]) == ("rt-1", "review.hidden", "review")
    assert item["after"] == {"state": "hidden", "phone_e164": "[redacted]", "nested": [{"email": "[redacted]"}],
                             "note": "checked"}
    assert "9000000001" not in body.text
    for name in ("au1", "sa1", "pa1"):
        assert client.get(url, headers=who(name), params=params).status_code == 200, name
    scoped = client.get(url, headers=who("dh4"), params=params)
    assert scoped.status_code == 403 and reason(scoped) == "department_scope"
    assert client.get(url, headers=who("qr1"), params=params).status_code == 403
    assert client.get(url, headers=who("au1"), params={"record_type": "nope", "record_id": "x"}).status_code == 422
    assert reason(client.get(url, headers=who("dh10"), params={"record_type": "staff", "record_id": "x"})) == \
        "department_scope"


def _snap(db: Database, day: date) -> None:
    with db.session_factory() as s, s.begin():
        kpis.snapshot(s, make_settings(), day, NOW)


def test_the_kpi_series(client: TestClient, db: Database) -> None:
    _snap(db, date(2030, 1, 1))
    _snap(db, date(2029, 12, 30))
    url = f"{API}/operations/kpis/d4.time_to_assign/series"
    body = client.get(url, headers=who("io1"))
    assert body.status_code == 200, body.text
    points = body.json()["points"]
    assert [p["date"] for p in points] == [(date(2029, 12, 26) + timedelta(days=n)).isoformat() for n in range(7)]
    by_day = {p["date"]: p for p in points}
    assert by_day["2030-01-01"]["status"] == "ok" and by_day["2029-12-30"]["status"] == "ok"
    assert by_day["2029-12-31"] == {"date": "2029-12-31", "value": None, "numerator": None, "denominator": None,
                                    "status": "missing", "not_available_reason": None}
    assert len(client.get(url, headers=who("io1"), params={"days": 30}).json()["points"]) == 30
    assert reason(client.get(url, headers=who("io1"), params={"days": 14})) == "days_invalid"
    na = client.get(f"{API}/operations/kpis/d12.api_availability/series", headers=who("sa1")).json()["points"][-1]
    assert (na["value"], na["status"], na["not_available_reason"]) == (None, "not_available", "source_not_in_05")
    assert reason(client.get(url, headers=who("dh7"))) == "department_scope"
    assert reason(client.get(f"{API}/operations/kpis/d4.nope/series", headers=who("io1"))) == "kpi_unknown"
