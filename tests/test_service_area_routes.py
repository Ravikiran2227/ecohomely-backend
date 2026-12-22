"""T-M1a: the service-area routes (contract E-30 to E-35, the pincode_status part of E-120/E-121), the Pilot
cap and booking wiring (E-32/E-42), the overdue-suspension scheduler task and explicit rollback on refusal.

Staff are real Entra-shaped tokens verified by the real verifier on test keys; roles are explicit grants of the
P4 roles. Customers use the dev customer-account token of the dev app. Synthetic data, no network."""

import hashlib
import json
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

import app.db.models  # noqa: F401
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.core.errors import ApiError, ErrorCode
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.idempotency.models import IdempotencyRecord
from app.jobs.models import Job
from app.main import create_app
from app.scheduler import runner
from app.service_area import router as sa_router
from app.service_area import status as svc
from app.service_area.status_models import (
    ServiceAreaAuditEvent, ServiceAreaPincode, ServiceAreaStatusChange, ServiceAreaWaitlist,
)
from app.service_area.table import load_service_area_table, seed_service_area_table
from app.territories.models import ServiceTerritory
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRole, StaffRoleGrant
from tests.conftest import bearer, make_settings
from tests.production_auth import TENANT, entra_token, production_app, verifier

CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"
NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)  # 11:30 IST
API = "/api/v1"
OPS = f"{API}/operations"
PILOT, SERVED, UNSERVED, BLOCKED = "530002", "530016", "530057", "531173"  # pincodes of the owner list
STAFF = {"io1": ["io"], "bo1": ["bo"], "dh1": ["dh"], "dh2": ["dh"], "sa1": ["sa"], "oc1": ["oc"], "cs1": ["cs"],
         "fo1": ["fo"], "au1": ["au"], "legacy": ["operations"], "pm1": ["pm"], "inactive": ["dh"], "dh3": ["dh"],
         "dh4": ["dh"]}
# OPEN-T2-5/6 (production scoping is `enforced`): a DH acts only for a department they head. dh1 and dh2 head Instant
# Ops (D4), dh3 heads Booking & Service Operations (D3), dh4 heads nothing (so the DH role does not count).
HEADS = {"dh1": ["D4"], "dh2": ["D4"], "dh3": ["D3"]}
CUSTOMER = bearer("dev-customer-account:cust-1")
BODY: dict[str, Any] = {
    "service_id": "cleaning", "package_name": "Deep Home Cleaning", "scheduled_at": "2030-01-03T10:00:00+05:30",
    "estimated_duration_minutes": 240, "address": "SYNTHETIC TEST ADDRESS", "area": "Test Area",
    "latitude": 17.7, "longitude": 83.3,
}


def key(n: int | str) -> dict[str, str]:
    return {"Idempotency-Key": f"00000000-0000-4000-8000-{int(n):012d}"}


def who(name: str) -> dict[str, str]:
    return bearer(entra_token(f"oid-{name}"))


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'routes.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        seed_service_area_table(session, load_service_area_table(CSV), actor="seed-script", now=NOW)
        session.add(Customer(id="cust-1", name="Test Customer", active=True))
        session.add(Customer(id="cust-2", name="Other Customer", active=True))
        for pin in BOOKABLE_PINS:  # the territory each enabled test pincode needs (`app/service_area/check.py`)
            session.add(ServiceTerritory(id=f"terr-{pin}", name=f"Territory {pin}", code=f"T-{pin}", active=True))
        for name, roles in STAFF.items():
            session.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                                    display_name=name, active=name != "inactive"))
            session.flush()
            for role in roles:
                session.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role,
                                           granted_by="test"))
            for department in HEADS.get(name, []):
                session.add(StaffDepartmentAssignment(id=f"d-{name}-{department}", staff_id=f"stf-{name}",
                                                      department=department, is_head=True, granted_by="test"))
    yield db
    db.dispose()


@pytest.fixture
def clock() -> list[datetime]:
    return [NOW]


@pytest.fixture
def staff(database: Database, clock: list[datetime]) -> Iterator[TestClient]:
    with production_app(database, staff=verifier(), now=lambda: clock[0]) as client:
        yield client


# F1 (handover 10F): the per-pincode status check needs the boundary check. A SYNTHETIC test boundary file puts each pincode
# below in its own 0.1 degree box (never real geography); a booking names the pincode its pin is in.
BOOKABLE_PINS = [PILOT, UNSERVED, BLOCKED, "530001", SERVED]
PIN_AT = {pin: (17.7, 83.05 + 0.1 * i) for i, pin in enumerate(BOOKABLE_PINS)}  # (latitude, longitude) of each box centre
_BOUNDARY_DIR = tempfile.TemporaryDirectory()


def _boundary_config() -> str:
    from tests.service_area_fixtures import LABEL, entry, feature, square

    folder = Path(_BOUNDARY_DIR.name)
    path = folder / "service_area.json"
    if not path.exists():
        (folder / "boundaries").mkdir(exist_ok=True)
        shapes = {"type": "FeatureCollection", "features": [
            feature(pin, {"type": "Polygon", "coordinates": [square(83.0 + 0.1 * i, 17.65, 83.1 + 0.1 * i, 17.75)]})
            for i, pin in enumerate(BOOKABLE_PINS)]}
        data = json.dumps(shapes).encode()
        (folder / "boundaries" / "test.geojson").write_bytes(data)
        path.write_text(json.dumps({
            "schema_version": 1, "city": "TEST CITY (synthetic)", "approved_by": "TEST Owner", "approved_on": "2030-01-01",
            "boundaries": {"file": "boundaries/test.geojson", "sha256": hashlib.sha256(data).hexdigest(),
                           "source": LABEL, "licence": "test data, no licence"},
            "pincodes": [entry(pin, f"T-{pin}") for pin in BOOKABLE_PINS]}), encoding="utf-8")
    return str(path)


def customer_app(database: Database, clock: list[datetime], **settings: object) -> TestClient:
    if settings.get("service_area_status_enforcement_enabled"):
        settings = {"service_area_enforcement_enabled": True, "service_area_config_path": _boundary_config(),
                    **settings}
    app = create_app(make_settings(**settings), database=database, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: clock[0]
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def public(database: Database, clock: list[datetime]) -> Iterator[TestClient]:
    with customer_app(database, clock) as client:
        yield client


def staff_list_for(database: Database, clock: list[datetime]) -> list[dict[str, Any]]:
    """The staff pincode list (E-33) through a production app, for a test that runs a customer app."""
    with production_app(database, staff=verifier(), now=lambda: clock[0]) as client:
        return client.get(f"{OPS}/service-areas", headers=who("cs1")).json()["items"]


def reason(response: Any) -> str | None:
    details = response.json()["error"]["details"]
    return details.get("reason") if isinstance(details, dict) else None


def rows(database: Database, model: Any) -> list[Any]:
    with database.session_factory() as session:
        return list(session.scalars(select(model)))


# --- E-30 public pincode check ---------------------------------------------------------------------------------------


def test_e30_returns_status_zone_areas_and_bookable(public: TestClient) -> None:
    pilot = public.get(f"{API}/service-areas/pincodes/{PILOT}?model=instant")
    assert pilot.status_code == 200
    body = pilot.json()
    assert (body["status"], body["zone"], body["bookable"], body["model"]) == ("pilot", "Central", True, "instant")
    assert "Jagadamba Junction" in body["area_names"] and body["slots_available"] is True  # the public sees only whether a slot is left
    assert "pilot_slots_left_today" not in body and "pilot_daily_cap" not in body
    regular = public.get(f"{API}/service-areas/pincodes/{PILOT}?model=regular").json()
    assert (regular["status"], regular["bookable"], regular["slots_available"]) == ("live", True, None)
    unserved = public.get(f"{API}/service-areas/pincodes/{UNSERVED}").json()  # model defaults to instant
    assert (unserved["status"], unserved["bookable"]) == ("not_served", False)


def test_e30_unknown_pincode_is_not_served_and_a_malformed_one_is_422(public: TestClient) -> None:
    unknown = public.get(f"{API}/service-areas/pincodes/999999").json()
    assert (unknown["status"], unknown["zone"], unknown["area_names"], unknown["bookable"]) == (
        "not_served", None, [], False)
    for bad in ("53000", "0300021", "abcdef", "530 02"):
        response = public.get(f"{API}/service-areas/pincodes/{bad}")
        assert response.status_code == 422 and reason(response) == "pincode_invalid", bad
    assert public.get(f"{API}/service-areas/pincodes/{PILOT}?model=both").status_code == 422


def test_e30_is_rate_limited_per_client(database: Database, clock: list[datetime]) -> None:
    with customer_app(database, clock, service_area_public_rate_limit_per_minute=3) as client:
        for _ in range(3):
            assert client.get(f"{API}/service-areas/pincodes/{PILOT}").status_code == 200
        limited = client.get(f"{API}/service-areas/pincodes/{PILOT}")
        assert limited.status_code == 429 and limited.json()["error"]["code"] == "rate_limited"
        assert int(limited.headers["Retry-After"]) >= 1
        clock[0] = NOW + timedelta(minutes=1, seconds=1)  # a new window
        assert client.get(f"{API}/service-areas/pincodes/{PILOT}").status_code == 200


# --- E-31 waitlist ------------------------------------------------------------------------------------------------------


WAITLIST = {"pincode": UNSERVED, "model": "instant", "consent": {"channel": "sms", "purpose": "launch_notice",
                                                                  "text_version": "v1"}}


def test_e31_waitlist_join_replay_and_duplicates(database: Database, clock: list[datetime]) -> None:
    with customer_app(database, clock) as client:
        created = client.post(f"{API}/customer/waitlist", json=WAITLIST, headers={**CUSTOMER, **key(1)})
        assert created.status_code == 201 and created.json()["pincode"] == UNSERVED
        replay = client.post(f"{API}/customer/waitlist", json=WAITLIST, headers={**CUSTOMER, **key(1)})
        assert replay.status_code == 200 and replay.json() == created.json()
        other_body = {**WAITLIST, "model": "regular"}
        reused = client.post(f"{API}/customer/waitlist", json=other_body, headers={**CUSTOMER, **key(1)})
        assert reused.status_code == 409 and reason(reused) == "idempotency_key_reused"
        duplicate = client.post(f"{API}/customer/waitlist", json=WAITLIST, headers={**CUSTOMER, **key(2)})
        assert duplicate.status_code == 409 and reason(duplicate) == "already_waitlisted"
    entry = rows(database, ServiceAreaWaitlist)
    assert len(entry) == 1 and (entry[0].consent_channel, entry[0].consent_text_version) == ("sms", "v1")
    assert entry[0].customer_id == "cust-1" and entry[0].product == "instant"


def test_e31_refusals(database: Database, clock: list[datetime]) -> None:
    url = f"{API}/customer/waitlist"
    with customer_app(database, clock) as client:
        assert client.post(url, json=WAITLIST, headers=key(1)).status_code == 401  # no customer
        assert client.post(url, json=WAITLIST, headers=CUSTOMER).status_code == 422  # no Idempotency-Key
        no_consent = {k: v for k, v in WAITLIST.items() if k != "consent"}
        assert client.post(url, json=no_consent, headers={**CUSTOMER, **key(3)}).status_code == 422
        blank = {**WAITLIST, "consent": {**WAITLIST["consent"], "text_version": "  "}}
        assert client.post(url, json=blank, headers={**CUSTOMER, **key(4)}).status_code == 422
        served = client.post(url, json={**WAITLIST, "pincode": PILOT}, headers={**CUSTOMER, **key(5)})
        assert served.status_code == 409 and reason(served) == "pincode_already_served"
        bad = client.post(url, json={**WAITLIST, "pincode": "12"}, headers={**CUSTOMER, **key(7)})
        assert bad.status_code == 422 and reason(bad) == "pincode_invalid"
        extra = client.post(url, json={**WAITLIST, "note": "x"}, headers={**CUSTOMER, **key(8)})
        assert extra.status_code == 422
    assert rows(database, ServiceAreaWaitlist) == []  # every refusal left nothing behind


def test_cr_a7_an_unknown_valid_pincode_is_not_served_and_its_waitlist_entry_is_stored(
        database: Database, clock: list[datetime]) -> None:
    """CR-A7 (handover 10I): E-30 answers 200 `not_served` for an unknown pincode; E-31 stores the interest (201) as
    `not_served`: the pincode gets an `unlisted` row, not_served for both products, Instant promotion blocked until the
    owner confirms, audited as `seeded` by `system`; the public check then still says not_served."""
    from app.service_area.status_models import ServiceAreaAuditEvent, ServiceAreaPincode

    with customer_app(database, clock) as client:
        check = client.get(f"{API}/service-areas/pincodes/999999")
        assert check.status_code == 200 and check.json()["status"] == "not_served" and check.json()["bookable"] is False
        joined = client.post(f"{API}/customer/waitlist", json={**WAITLIST, "pincode": "999999"},
                             headers={**CUSTOMER, **key(1)})
        assert joined.status_code == 201, joined.text
        assert joined.json()["pincode"] == "999999"
        again = client.post(f"{API}/customer/waitlist", json={**WAITLIST, "pincode": "999999", "model": "regular"},
                            headers={**CUSTOMER, **key(2)})
        assert again.status_code == 201  # the row exists now; the other product joins too
        after = client.get(f"{API}/service-areas/pincodes/999999").json()
        assert after["status"] == "not_served" and after["zone"] == "unlisted" and after["bookable"] is False
    [row] = [r for r in rows(database, ServiceAreaPincode) if r.pincode == "999999"]
    assert (row.instant_status, row.regular_status, row.instant_promotion_blocked) == ("not_served", "not_served", True)
    assert len(rows(database, ServiceAreaWaitlist)) == 2
    audit = [(e.event_type, e.actor_id, e.reason) for e in rows(database, ServiceAreaAuditEvent) if e.pincode == "999999"]
    assert audit == [("seeded", "system", "waitlist_unlisted_pincode")]


def test_e31_the_same_person_may_join_the_other_product(database: Database, clock: list[datetime]) -> None:
    with customer_app(database, clock) as client:
        with database.session_factory() as session, session.begin():
            session.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == UNSERVED)
                            .values(regular_status="not_served"))
        a = client.post(f"{API}/customer/waitlist", json=WAITLIST, headers={**CUSTOMER, **key(1)})
        b = client.post(f"{API}/customer/waitlist", json={**WAITLIST, "model": "regular"},
                        headers={**CUSTOMER, **key(2)})
        c = client.post(f"{API}/customer/waitlist", json=WAITLIST,
                        headers={**bearer("dev-customer-account:cust-2"), **key(1)})  # another customer, same key
        assert (a.status_code, b.status_code, c.status_code) == (201, 201, 201)


# --- E-33 list and the role checks ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["cs1", "io1", "bo1", "dh1", "sa1", "oc1", "au1", "pm1", "legacy"])
def test_e33_view_roles_can_list(staff: TestClient, name: str) -> None:
    response = staff.get(f"{OPS}/service-areas", headers=who(name))
    assert response.status_code == 200 and response.json()["total"] == 35


@pytest.mark.parametrize("name", ["fo1"])
def test_e33_other_roles_are_refused(staff: TestClient, name: str) -> None:
    response = staff.get(f"{OPS}/service-areas", headers=who(name))
    assert response.status_code == 403 and reason(response) == "role_required"


def test_e33_needs_a_verified_active_staff_member(staff: TestClient) -> None:
    assert staff.get(f"{OPS}/service-areas").status_code == 401
    assert staff.get(f"{OPS}/service-areas", headers=who("inactive")).status_code == 403
    assert staff.get(f"{OPS}/service-areas", headers=who("nobody")).status_code == 403  # unknown staff
    assert staff.get(f"{OPS}/service-areas", headers=bearer("dev-operations:x")).status_code == 401  # no dev token


def test_e33_filters(staff: TestClient) -> None:
    def listed(query: str) -> list[dict[str, Any]]:
        return staff.get(f"{OPS}/service-areas{query}", headers=who("cs1")).json()["items"]

    assert {i["pincode"] for i in listed("?status=pilot&model=instant")} == {
        "530001", "530002", "530003", "530004", "530013", "530016", "530017", "530020", "530022"}
    assert len(listed("?status=not_served&model=instant")) == 26 and listed("?status=pilot&model=regular") == []
    assert {i["zone"] for i in listed("?zone=north-central")} == {"North-Central"}
    blocked = [i for i in listed("") if i["instant_promotion_blocked"]]
    assert {i["pincode"] for i in blocked} == {"531173", "530011", "531019"}
    assert staff.get(f"{OPS}/service-areas?status=open", headers=who("cs1")).status_code == 422


# --- E-34 proposals and E-120/E-121 decisions -------------------------------------------------------------------------


def propose(client: TestClient, name: str, n: int, pincode: str = UNSERVED, model: str = "instant",
            to: str = "pilot", **extra: Any) -> Any:
    body = {"model": model, "to_status": to, "reason_code": "demand", **extra}
    return client.post(f"{OPS}/service-areas/{pincode}/status-proposals", json=body, headers={**who(name), **key(n)})


def test_e34_roles_and_the_proposal_changes_nothing_until_approved(staff: TestClient, database: Database) -> None:
    for name in ("cs1", "sa1", "oc1", "fo1", "au1"):
        denied = propose(staff, name, 1)
        assert denied.status_code == 403 and reason(denied) == "role_required", name
    for n, name in enumerate(("io1", "bo1", "dh1"), start=10):
        pincode = {"io1": UNSERVED, "bo1": "530040", "dh1": "530041"}[name]
        created = propose(staff, name, n, pincode=pincode, daily_cap=7)
        assert created.status_code == 201, created.text
        item = created.json()
        assert (item["kind"], item["status"], item["proposed_by"], item["daily_cap"]) == (
            "pincode_status", "pending", f"stf-{name}", 7)
    with database.session_factory() as session:
        assert svc.status_of(session, UNSERVED, "instant").value == "not_served"


def test_e34_idempotency(staff: TestClient, database: Database) -> None:
    first = propose(staff, "io1", 1)
    assert first.status_code == 201
    replay = propose(staff, "io1", 1)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert len([c for c in rows(database, ServiceAreaStatusChange)]) == 1
    different = propose(staff, "io1", 1, to="live")
    assert different.status_code == 409 and reason(different) == "idempotency_key_reused"
    no_key = staff.post(f"{OPS}/service-areas/{UNSERVED}/status-proposals", headers=who("io1"),
                        json={"model": "instant", "to_status": "pilot", "reason_code": "x"})
    assert no_key.status_code == 422
    same_key_other_person = propose(staff, "bo1", 1, pincode="530040")  # keys are per actor
    assert same_key_other_person.status_code == 201


def test_e34_rules(staff: TestClient) -> None:
    blocked = propose(staff, "io1", 1, pincode=BLOCKED)
    assert blocked.status_code == 409 and reason(blocked) == "blocked_pending_owner"
    for target in ("live", "waitlist"):
        assert reason(propose(staff, "io1", 2, pincode=BLOCKED, to=target)) == "blocked_pending_owner"
    assert propose(staff, "io1", 3, pincode=BLOCKED, model="regular", to="pilot").status_code == 201  # Regular is free
    assert reason(propose(staff, "io1", 4, to="live", daily_cap=5)) == "daily_cap_only_for_pilot"
    assert propose(staff, "io1", 5, to="live").status_code == 201
    assert reason(propose(staff, "bo1", 6, to="pilot")) == "change_already_open"
    assert reason(propose(staff, "io1", 7, pincode="12")) == "pincode_invalid"
    assert reason(propose(staff, "io1", 8, pincode=PILOT, to="pilot")) == "status_unchanged"
    assert propose(staff, "io1", 9, pincode="999999").status_code == 404
    assert staff.post(f"{OPS}/service-areas/{UNSERVED}/status-proposals", headers={**who("io1"), **key(10)},
                      json={"model": "instant", "to_status": "pilot", "reason_code": "x", "daily_cap": 0}
                      ).status_code == 422
    assert staff.post(f"{OPS}/service-areas/{UNSERVED}/status-proposals", headers={**who("io1"), **key(11)},
                      json={"model": "instant", "to_status": "pilot"}).status_code == 422  # reason_code required


def decide(client: TestClient, name: str, approval: str, decision: str = "approve", code: str | None = None) -> Any:
    body: dict[str, Any] = {"decision": decision}
    if code:
        body["reason_code"] = code
    return client.post(f"{OPS}/approvals/{approval}/decision", json=body, headers=who(name))


def test_e121_two_person_approval_applies_the_change_and_the_cap(staff: TestClient, database: Database) -> None:
    item = propose(staff, "dh1", 1, daily_cap=5).json()
    same = decide(staff, "dh1", item["id"])
    assert same.status_code == 409 and reason(same) == "separation_of_duties"
    assert decide(staff, "io1", item["id"]).status_code == 403  # IO may propose, never approve
    approved = decide(staff, "dh2", item["id"], code="ok")
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert approved.json()["decided_by"] == "stf-dh2"
    row = [i for i in staff.get(f"{OPS}/service-areas", headers=who("cs1")).json()["items"]
           if i["pincode"] == UNSERVED][0]
    assert (row["instant_status"], row["pilot_daily_cap"], row["pilot_slots_left_today"]) == ("pilot", 5, 5)
    again = decide(staff, "sa1", item["id"])
    assert again.status_code == 409 and reason(again) == "already_decided"
    trail = [e.event_type for e in rows(database, ServiceAreaAuditEvent) if e.pincode == UNSERVED]
    assert trail[-2:] == ["proposed", "approved"]


def test_e121_reject_needs_a_reason_and_a_different_person(staff: TestClient) -> None:
    item = propose(staff, "dh1", 1).json()
    assert reason(decide(staff, "dh2", item["id"], "reject")) == "note_required"
    assert reason(decide(staff, "dh1", item["id"], "reject", "no")) == "separation_of_duties"
    rejected = decide(staff, "sa1", item["id"], "reject", "not ready")
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert propose(staff, "io1", 2).status_code == 201  # the slot is free again


def test_e121_unknown_and_malformed_ids(staff: TestClient) -> None:
    assert decide(staff, "dh1", "ps-9999").status_code == 404
    assert decide(staff, "dh1", "ps-x").status_code == 404
    assert decide(staff, "dh1", "rf-1").status_code == 404
    assert decide(staff, "cs1", "ps-1").status_code == 403


def test_e120_lists_approvals_for_dh_and_sa_only(staff: TestClient) -> None:
    propose(staff, "io1", 1)
    propose(staff, "bo1", 2, pincode="530040")
    listed = staff.get(f"{OPS}/approvals?status=pending", headers=who("dh1")).json()
    assert listed["total"] == 2 and {i["kind"] for i in listed["items"]} == {"pincode_status"}
    assert staff.get(f"{OPS}/approvals?limit=1&offset=1", headers=who("sa1")).json()["has_more"] is False
    assert staff.get(f"{OPS}/approvals", headers=who("io1")).status_code == 403
    assert staff.get(f"{OPS}/approvals?kind=refund", headers=who("dh1")).status_code == 422
    assert staff.get(f"{OPS}/approvals?status=approved", headers=who("dh1")).json()["total"] == 0


# --- E-35 emergency suspension ----------------------------------------------------------------------------------------


def suspend(client: TestClient, name: str, n: int, pincode: str = PILOT, model: str = "instant") -> Any:
    return client.post(f"{OPS}/service-areas/{pincode}/suspend", json={"model": model, "reason_code": "safety",
                                                                        "note": "incident"},
                       headers={**who(name), **key(n)})


def test_e35_roles_one_person_suspends_at_once(staff: TestClient) -> None:
    for name in ("io1", "bo1", "cs1", "fo1", "au1"):
        assert suspend(staff, name, 1).status_code == 403, name
    created = suspend(staff, "oc1", 1)
    assert created.status_code == 201
    item = created.json()
    assert (item["change_kind"], item["status"], item["from_status"], item["to_status"]) == (
        "emergency_suspension", "unconfirmed", "pilot", "not_served")
    assert item["confirm_by"] == "2030-01-02T06:00:00+00:00" and item["reason_code"] == "safety: incident"
    row = [i for i in staff.get(f"{OPS}/service-areas", headers=who("cs1")).json()["items"]
           if i["pincode"] == PILOT][0]
    assert (row["instant_status"], row["regular_status"]) == ("not_served", "live")
    replay = suspend(staff, "oc1", 1)
    assert replay.status_code == 200 and replay.json() == item
    again = suspend(staff, "dh1", 2)
    assert again.status_code == 409 and reason(again) == "already_not_served"


def test_e35_confirmation_by_a_second_person_and_no_rejection(staff: TestClient) -> None:
    item = suspend(staff, "dh1", 1).json()
    assert reason(decide(staff, "dh1", item["id"])) == "separation_of_duties"
    assert decide(staff, "oc1", item["id"]).status_code == 403  # OC may suspend but not decide
    rejected = decide(staff, "dh2", item["id"], "reject", "no")
    assert rejected.status_code == 422 and reason(rejected) == "suspension_cannot_be_rejected"
    confirmed = decide(staff, "sa1", item["id"])
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "confirmed"
    assert reason(decide(staff, "dh2", item["id"])) == "already_decided"


def test_e35_never_auto_restores_and_returning_needs_two_people(staff: TestClient, clock: list[datetime],
                                                                 database: Database) -> None:
    item = suspend(staff, "oc1", 1).json()
    clock[0] = NOW + timedelta(days=30)  # a month without confirmation
    row = [i for i in staff.get(f"{OPS}/service-areas", headers=who("cs1")).json()["items"]
           if i["pincode"] == PILOT][0]
    assert row["instant_status"] == "not_served"  # still suspended
    blocked = propose(staff, "io1", 2, pincode=PILOT, to="pilot")
    assert reason(blocked) == "change_already_open"  # confirm first, then two people return it
    late = decide(staff, "dh1", item["id"])  # a late confirmation is still a second person
    assert late.status_code == 200 and late.json()["status"] == "confirmed"
    back = propose(staff, "io1", 3, pincode=PILOT, to="pilot")
    assert back.status_code == 201
    assert decide(staff, "dh1", back.json()["id"]).status_code == 200  # dh1 is a different person from io1
    with database.session_factory() as session:
        assert svc.status_of(session, PILOT, "instant").value == "pilot"


def test_e35_suspension_supersedes_a_pending_proposal(staff: TestClient, database: Database) -> None:
    proposal = propose(staff, "io1", 1, pincode=PILOT, to="live").json()
    assert suspend(staff, "oc1", 2).status_code == 201
    states = {c.id: c.state for c in rows(database, ServiceAreaStatusChange)}
    assert states[int(proposal["id"].removeprefix("ps-"))] == "withdrawn"
    assert decide(staff, "dh1", proposal["id"]).status_code == 409


# --- department scoping of a department head (OPEN-T2-5) ------------------------------------------------------------


def test_a_dh_acts_only_for_the_department_they_head(staff: TestClient) -> None:
    wrong = propose(staff, "dh3", 1)  # dh3 heads D3 (Regular), the proposal is for Instant (D4)
    assert wrong.status_code == 403 and reason(wrong) == "department_scope"
    assert propose(staff, "dh1", 2, pincode=UNSERVED, model="regular", to="pilot").status_code == 403
    assert propose(staff, "dh3", 3, pincode=UNSERVED, model="regular", to="pilot").status_code == 201
    assert propose(staff, "dh1", 4).status_code == 201
    assert suspend(staff, "dh3", 5, model="instant").status_code == 403
    assert suspend(staff, "dh3", 6, pincode="530016", model="regular").status_code == 201


def test_a_dh_without_a_head_assignment_has_no_dh_role_under_enforced_scoping(staff: TestClient) -> None:
    denied = propose(staff, "dh4", 1)
    assert denied.status_code == 403 and reason(denied) == "role_required"
    assert staff.get(f"{OPS}/approvals", headers=who("dh4")).status_code == 403


def test_a_dh_decides_only_items_of_their_own_department(staff: TestClient) -> None:
    instant = propose(staff, "io1", 1).json()
    regular = propose(staff, "bo1", 2, pincode=UNSERVED, model="regular", to="pilot").json()
    assert reason(decide(staff, "dh3", instant["id"])) == "department_scope"  # a D3 head, an Instant item
    assert reason(decide(staff, "dh1", regular["id"])) == "department_scope"  # a D4 head, a Regular item
    assert decide(staff, "dh3", regular["id"]).status_code == 200
    assert decide(staff, "sa1", instant["id"]).status_code == 200  # SA is cross-department
    seen = staff.get(f"{OPS}/approvals", headers=who("dh3")).json()
    assert {i["model"] for i in seen["items"]} == {"regular"}  # a DH lists the items of the department they head
    assert {i["model"] for i in staff.get(f"{OPS}/approvals", headers=who("sa1")).json()["items"]} == {
        "regular", "instant"}


# --- CR-T1: lifting the Instant promotion block ---------------------------------------------------------------------------


def unblock(client: TestClient, name: str, n: int, pincode: str = BLOCKED, ref: str | None = "owner msg 2026-11-20",
            **extra: Any) -> Any:
    body: dict[str, Any] = {"reason_code": "owner_confirmed", **extra}
    if ref is not None:
        body["owner_confirmation_ref"] = ref
    return client.post(f"{OPS}/service-areas/{pincode}/unblock-proposals", json=body, headers={**who(name), **key(n)})


def test_unblock_needs_the_owner_confirmation_and_a_second_person(staff: TestClient, database: Database) -> None:
    created = unblock(staff, "io1", 1)
    assert created.status_code == 201, created.text
    item = created.json()
    assert (item["change_kind"], item["status"], item["owner_confirmation_ref"]) == (
        "unblock_instant", "pending", "owner msg 2026-11-20")
    assert unblock(staff, "io1", 1).json() == item  # an idempotent replay
    assert decide(staff, "io1", item["id"]).status_code == 403  # IO may propose, never approve
    own = unblock(staff, "dh1", 2, pincode="530011").json()
    same = decide(staff, "dh1", own["id"])
    assert same.status_code == 409 and reason(same) == "separation_of_duties"  # a proposer never approves their own
    approved = decide(staff, "dh2", item["id"])
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    row = [i for i in staff.get(f"{OPS}/service-areas", headers=who("cs1")).json()["items"]
           if i["pincode"] == BLOCKED][0]
    assert row["instant_promotion_blocked"] is False and row["instant_status"] == "not_served"
    promotion = propose(staff, "io1", 3, pincode=BLOCKED)  # promoting is its own two-person change
    assert promotion.status_code == 201
    audit = [e.reason for e in rows(database, ServiceAreaAuditEvent) if e.pincode == BLOCKED]
    assert any("owner msg 2026-11-20" in (a or "") for a in audit)


def test_unblock_refusals(staff: TestClient) -> None:
    assert unblock(staff, "io1", 1, ref=None).status_code == 422  # the recorded owner confirmation is required
    assert unblock(staff, "io1", 2, ref="   ").status_code == 422
    not_blocked = unblock(staff, "io1", 3, pincode=UNSERVED)
    assert not_blocked.status_code == 409 and reason(not_blocked) == "not_blocked"
    for name in ("cs1", "sa1", "oc1", "fo1"):
        assert unblock(staff, name, 10, ref="x").status_code == 403, name  # propose roles: IO, BO, DH (row 18)
    assert reason(unblock(staff, "dh3", 4)) == "department_scope"  # a D3 head cannot act for Instant
    assert unblock(staff, "io1", 5, pincode="12").status_code == 422
    assert unblock(staff, "io1", 6, pincode="999999").status_code == 404
    assert unblock(staff, "io1", 7, extra_field="x").status_code == 422
    assert unblock(staff, "io1", 8).status_code == 201
    second = unblock(staff, "bo1", 9)
    assert second.status_code == 409 and reason(second) == "change_already_open"


def test_a_rejected_unblock_keeps_the_block(staff: TestClient) -> None:
    item = unblock(staff, "io1", 1).json()
    rejected = decide(staff, "dh2", item["id"], "reject", "not confirmed after all")
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert reason(propose(staff, "io1", 2, pincode=BLOCKED)) == "blocked_pending_owner"

# --- scheduler task: the overdue-suspension alert ---------------------------------------------------------------------


def test_the_alert_task_is_off_without_a_recipient_and_on_with_one() -> None:
    task = next(t for t in runner.TASKS if t.name == "service_area_alert")
    assert task.enabled(make_settings()) is False
    assert task.enabled(make_settings(service_area_alert_recipient="  ")) is False
    assert task.enabled(make_settings(service_area_alert_recipient="owner@example.invalid")) is True


def test_the_alert_task_alerts_once_per_overdue_suspension_and_keeps_it_suspended(database: Database) -> None:
    with database.session_factory() as session, session.begin():
        svc.emergency_suspend(session, PILOT, "instant", reason="safety", actor="stf-oc1", now=NOW)
        svc.emergency_suspend(session, SERVED, "regular", reason="safety", actor="stf-oc1", now=NOW)
    settings = make_settings(service_area_alert_recipient="owner@example.invalid")
    clock = [NOW + timedelta(hours=23)]
    code, report = runner._service_area_alert(database, settings, lambda: clock[0])
    assert code == 0 and report["escalated_change_ids"] == [] and report["real"] is False
    clock[0] = NOW + timedelta(hours=25)
    code, report = runner._service_area_alert(database, settings, lambda: clock[0])
    assert code == 0 and len(report["escalated_change_ids"]) == 2 and report["channel"] == "mock"
    code, report = runner._service_area_alert(database, settings, lambda: clock[0])
    assert report["escalated_change_ids"] == []  # once only
    with database.session_factory() as session:
        assert svc.status_of(session, PILOT, "instant").value == "not_served"  # never restored
        assert all(c.state == "unconfirmed" and c.escalated_at is not None for c in session.scalars(
            select(ServiceAreaStatusChange)))
        assert [e.event_type for e in svc.audit_trail(session, PILOT)][-1] == "suspension_escalated"


def test_the_alert_recipient_is_refused_in_production() -> None:
    from pydantic import ValidationError

    from tests.conftest import production_settings

    with pytest.raises(ValidationError, match="SERVICE_AREA_ALERT_RECIPIENT is not available"):
        production_settings(service_area_alert_recipient="owner@example.invalid")


# --- booking wiring and the Pilot cap (E-32 / E-42) -----------------------------------------------------------------------


def book(client: TestClient, n: int, pincode: str | None = PILOT, **extra: Any) -> Any:
    where = {"latitude": PIN_AT[pincode][0], "longitude": PIN_AT[pincode][1]} if pincode in PIN_AT else {}
    body = {**BODY, **where, **({"pincode": pincode} if pincode is not None else {}), **extra}
    return client.post(f"{API}/customer/jobs", json=body, headers={**CUSTOMER, **key(n)})


def test_booking_is_unchanged_while_the_status_check_is_off(database: Database, clock: list[datetime]) -> None:
    with customer_app(database, clock) as client:
        assert book(client, 1, pincode=None).status_code == 201
        assert book(client, 2, pincode=UNSERVED).status_code == 201  # `pincode` is ignored, nothing recorded
    assert {j.service_pincode for j in rows(database, Job)} == {None}


def test_booking_needs_a_bookable_pincode_when_the_check_is_on(database: Database, clock: list[datetime]) -> None:
    with customer_app(database, clock, service_area_status_enforcement_enabled=True) as client:
        missing = book(client, 1, pincode=None)
        assert missing.status_code == 422 and reason(missing) == "pincode_required"
        not_served = book(client, 2, pincode=UNSERVED)
        assert not_served.status_code == 422 and reason(not_served) == "pincode_not_bookable"
        blocked = book(client, 3, pincode=BLOCKED)
        assert blocked.status_code == 422 and reason(blocked) == "pincode_not_bookable"
        unknown = book(client, 4, pincode="999999")  # the pin is in the PILOT box, the named pincode is not
        assert unknown.status_code == 422 and reason(unknown) == "pincode_mismatch"
        assert client.post(f"{API}/customer/jobs", json={**BODY, "pincode": "12"},
                           headers={**CUSTOMER, **key(5)}).status_code == 422
        ok = book(client, 6)
        assert ok.status_code == 201
    jobs = rows(database, Job)
    assert [j.service_pincode for j in jobs] == [PILOT]  # the refusals created no job


def test_a_waitlist_or_suspended_pincode_is_not_bookable(database: Database, clock: list[datetime]) -> None:
    with customer_app(database, clock, service_area_status_enforcement_enabled=True) as client:
        with database.session_factory() as session, session.begin():
            svc.emergency_suspend(session, PILOT, "instant", reason="safety", actor="stf-oc1", now=NOW)
            session.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == "530001")
                            .values(instant_status="waitlist"))
        assert reason(book(client, 1, pincode=PILOT)) == "pincode_not_bookable"
        assert reason(book(client, 2, pincode="530001")) == "pincode_not_bookable"


def test_the_pilot_cap_is_per_pincode_and_per_ist_day(database: Database, clock: list[datetime]) -> None:
    with database.session_factory() as session, session.begin():
        session.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == PILOT)
                        .values(pilot_daily_cap=2))
    with customer_app(database, clock, service_area_status_enforcement_enabled=True) as client:
        assert book(client, 1).status_code == 201 and book(client, 2).status_code == 201
        capped = book(client, 3)
        assert capped.status_code == 422 and reason(capped) == "pilot_cap_reached"
        assert client.get(f"{API}/service-areas/pincodes/{PILOT}").json()["slots_available"] is False
        listed = [i for i in staff_list_for(database, clock) if i["pincode"] == PILOT][0]  # staff keep the count
        assert listed["pilot_slots_left_today"] == 0
        assert client.get(f"{API}/service-areas/pincodes/{PILOT}").json()["bookable"] is False
        replay = book(client, 1)  # a replay is answered before any check
        assert replay.status_code == 200
        assert book(client, 4, pincode="530001").status_code == 201  # another Pilot pincode has its own cap
        clock[0] = datetime(2030, 1, 1, 18, 29, tzinfo=UTC)  # 23:59 IST: still the same IST day
        assert reason(book(client, 5)) == "pilot_cap_reached"
        clock[0] = datetime(2030, 1, 1, 18, 31, tzinfo=UTC)  # 00:01 IST next day: a new day
        assert book(client, 6).status_code == 201


def test_the_default_cap_applies_when_a_pincode_has_none(database: Database, clock: list[datetime]) -> None:
    with customer_app(database, clock, service_area_status_enforcement_enabled=True,
                      service_area_pilot_daily_cap_default=1) as client:
        assert book(client, 1).status_code == 201
        assert reason(book(client, 2)) == "pilot_cap_reached"


def test_the_test_default_cap_is_20(database: Database) -> None:
    assert make_settings().service_area_pilot_daily_cap_default == 20


def test_an_unpaid_expired_booking_does_not_use_a_slot(database: Database, clock: list[datetime]) -> None:
    with customer_app(database, clock, service_area_status_enforcement_enabled=True,
                      service_area_pilot_daily_cap_default=1) as client:
        assert book(client, 1).status_code == 201
        with database.session_factory() as session, session.begin():
            session.execute(update(Job).values(status="cancelled", cancellation_reason="payment_expired",
                                               cancelled_at=NOW, cancelled_by_type="system"))
        assert book(client, 2).status_code == 201  # the slot came back


def test_live_pincodes_have_no_cap(database: Database, clock: list[datetime]) -> None:
    with database.session_factory() as session, session.begin():
        session.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == SERVED)
                        .values(instant_status="live"))
    with customer_app(database, clock, service_area_status_enforcement_enabled=True,
                      service_area_pilot_daily_cap_default=1) as client:
        assert all(book(client, n, pincode=SERVED).status_code == 201 for n in range(1, 4))
        assert client.get(f"{API}/service-areas/pincodes/{SERVED}").json()["slots_available"] is None


def test_a_booking_without_a_pincode_keeps_its_old_fingerprint(database: Database, clock: list[datetime],
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    from app.customers import service

    seen: list[dict[str, Any]] = []
    real = service.fingerprint
    monkeypatch.setattr(service, "fingerprint", lambda request: (seen.append(dict(request)), real(request))[1])
    with customer_app(database, clock) as client:
        assert book(client, 1, pincode=None).status_code == 201
        assert book(client, 2, pincode=PILOT).status_code == 201
    assert "pincode" not in seen[0] and seen[1]["pincode"] == PILOT  # absent when not given: old fingerprints stay valid

def test_a_replay_with_a_different_pincode_is_a_key_reuse(database: Database, clock: list[datetime]) -> None:
    with customer_app(database, clock, service_area_status_enforcement_enabled=True) as client:
        assert book(client, 1, pincode=PILOT).status_code == 201
        assert book(client, 1, pincode="530001").status_code == 409


# --- F1: the named pincode must be where the customer is (handover 10F) ----------------------------------------------------


def test_status_enforcement_without_the_boundary_check_is_refused_at_startup() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="requires SERVICE_AREA_ENFORCEMENT_ENABLED=true"):
        make_settings(service_area_status_enforcement_enabled=True)
    ok = make_settings(service_area_status_enforcement_enabled=True, service_area_enforcement_enabled=True,
                       service_area_config_path=_boundary_config())
    assert ok.service_area_status_enforcement_enabled and ok.service_area_enforcement_enabled


def test_a_customer_cannot_name_another_pincode_than_the_one_they_are_in(database: Database,
                                                                         clock: list[datetime]) -> None:
    with customer_app(database, clock, service_area_status_enforcement_enabled=True) as client:
        lat, lng = PIN_AT[SERVED]  # the pin is in the SERVED box, the customer names the Pilot pincode
        mismatch = book(client, 1, pincode=PILOT, latitude=lat, longitude=lng)
        assert mismatch.status_code == 422 and reason(mismatch) == "pincode_mismatch"
        assert book(client, 2, pincode=SERVED).status_code == 201  # naming the pincode they are in works
    assert [j.service_pincode for j in rows(database, Job)] == [SERVED]


def test_the_finding_f1_scenario_a_suspended_area_cannot_borrow_a_live_pincode(database: Database,
                                                                              clock: list[datetime]) -> None:
    with database.session_factory() as session, session.begin():
        svc.emergency_suspend(session, PILOT, "instant", reason="safety", actor="stf-oc1", now=NOW)
        session.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == SERVED)
                        .values(instant_status="live"))
    with customer_app(database, clock, service_area_status_enforcement_enabled=True) as client:
        lat, lng = PIN_AT[PILOT]  # the customer stands in the suspended area...
        borrowed = book(client, 1, pincode=SERVED, latitude=lat, longitude=lng)  # ...and names a Live pincode
        assert borrowed.status_code == 422 and reason(borrowed) == "pincode_mismatch"
        honest = book(client, 2, pincode=PILOT)
        assert honest.status_code == 422 and reason(honest) == "pincode_not_bookable"


def test_a_full_pilot_area_cannot_borrow_an_uncapped_pincode(database: Database, clock: list[datetime]) -> None:
    with database.session_factory() as session, session.begin():
        session.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == PILOT)
                        .values(pilot_daily_cap=1))
        session.execute(update(ServiceAreaPincode).where(ServiceAreaPincode.pincode == SERVED)
                        .values(instant_status="live"))
    with customer_app(database, clock, service_area_status_enforcement_enabled=True) as client:
        assert book(client, 1, pincode=PILOT).status_code == 201  # the one Pilot slot
        lat, lng = PIN_AT[PILOT]
        assert reason(book(client, 2, pincode=SERVED, latitude=lat, longitude=lng)) == "pincode_mismatch"
        assert reason(book(client, 3, pincode=PILOT)) == "pilot_cap_reached"


def test_the_check_fails_closed_without_boundary_data_or_a_resolving_pin(database: Database) -> None:
    from app.customers import service as customer_service
    from app.service_area.config import load_service_area

    extras = customer_service.BookingExtras(pilot_default_cap=20)
    request = {"pincode": PILOT, "latitude": PIN_AT[PILOT][0], "longitude": PIN_AT[PILOT][1]}
    with database.session_factory() as session:
        with pytest.raises(ApiError) as error:
            customer_service._check_pincode_status(session, None, request, extras, NOW)
        assert error.value.details["reason"] == "boundary_check_unavailable"
        config = load_service_area(_boundary_config())
        with pytest.raises(ApiError) as error:
            customer_service._check_pincode_status(session, config, {**request, "latitude": 0.0, "longitude": 0.0},
                                                   extras, NOW)
        assert error.value.details["reason"] == "location_outside_service_area"
        assert customer_service._check_pincode_status(session, config, request, extras, NOW) == PILOT
        with pytest.raises(ApiError) as error:
            customer_service._check_pincode_status(session, config, {**request, "pincode": None}, extras, NOW)
        assert error.value.details["reason"] == "pincode_required"


def test_a_synthetic_boundary_file_is_refused_in_production() -> None:
    from app.service_area.config import ServiceAreaConfigError, load_service_area

    path = _boundary_config()
    assert load_service_area(path).boundary_source.startswith("SYNTHETIC")
    with pytest.raises(ServiceAreaConfigError, match="SYNTHETIC test data"):
        load_service_area(path, production=True)

# --- explicit rollback on refusal ---------------------------------------------------------------------------------------


def test_a_refusal_rolls_back_explicitly_everything_written_so_far(database: Database) -> None:
    with database.session_factory() as session:
        before = session.scalar(select(func.count()).select_from(ServiceAreaAuditEvent))
        with pytest.raises(ApiError):
            with sa_router._refusals_roll_back(session):
                svc.emergency_suspend(session, PILOT, "instant", reason="safety", actor="stf-oc1", now=NOW)
                session.add(IdempotencyRecord(scope="s", actor="a", key="k", fingerprint="f", status_code=201,
                                              response={}, created_at=NOW))
                session.flush()
                raise ApiError(ErrorCode.CONFLICT, "later check refuses", details={"reason": "x"})
        # No commit and no new session: the explicit rollback itself already undid the flushed writes.
        assert session.scalar(select(func.count()).select_from(ServiceAreaAuditEvent)) == before
        assert session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 0
        assert svc.status_of(session, PILOT, "instant").value == "pilot"


def test_a_request_refused_after_writing_leaves_nothing_behind(staff: TestClient, database: Database,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    real = svc.emergency_suspend

    def writes_then_refuses(db: Any, *args: Any, **kwargs: Any) -> Any:
        real(db, *args, **kwargs)  # the suspension, its audit row and the status change are flushed...
        raise ApiError(ErrorCode.CONFLICT, "refused after writing", details={"reason": "late_refusal"})

    monkeypatch.setattr(svc, "emergency_suspend", writes_then_refuses)
    response = suspend(staff, "oc1", 1)
    assert response.status_code == 409 and reason(response) == "late_refusal"
    with database.session_factory() as session:
        assert svc.status_of(session, PILOT, "instant").value == "pilot"
    assert rows(database, ServiceAreaStatusChange) == [] and rows(database, IdempotencyRecord) == []
    assert [e.event_type for e in rows(database, ServiceAreaAuditEvent) if e.event_type == "suspended"] == []
    monkeypatch.undo()
    assert suspend(staff, "oc1", 1).status_code == 201  # the same key runs again: nothing was stored


def test_an_unexpected_error_also_leaves_nothing_behind(staff: TestClient, database: Database,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    real = svc.emergency_suspend

    def writes_then_crashes(db: Any, *args: Any, **kwargs: Any) -> Any:
        real(db, *args, **kwargs)
        raise RuntimeError("boom")

    monkeypatch.setattr(svc, "emergency_suspend", writes_then_crashes)
    assert suspend(staff, "oc1", 1).status_code == 500
    assert rows(database, ServiceAreaStatusChange) == []


def test_staff_role_enum_has_the_p4_roles() -> None:
    assert {r.value for r in StaffRole} >= {"operations", "quality_reviewer", "cs", "cm", "pm", "bo", "io", "qr", "vo",
                                             "tr", "fo", "fa", "dh", "pa", "sa", "au", "oc"}


def test_staff_add_a_pincode_not_served_then_two_people_make_it_live(staff: TestClient, database: Database) -> None:
    body = {"pincode": "530099", "area_name": "Test Area", "zone": "Central", "reason_code": "demand"}

    def add(name: str, n: int, **change: Any) -> Any:
        return staff.post(f"{OPS}/service-areas", json={**body, **change}, headers={**who(name), **key(n)})

    assert add("cs1", 1).status_code == 403
    assert add("io1", 2, pincode="560001").status_code == 422  # Visakhapatnam only
    created = add("io1", 3)
    assert created.status_code == 201, created.text
    assert created.json()["instant_status"] == "not_served"
    assert reason(add("io1", 4)) == "pincode_exists"
    with database.session_factory() as session:
        assert not svc.is_bookable(session, "530099", "instant")
    item = propose(staff, "io1", 5, pincode="530099", to="live").json()
    assert decide(staff, "dh1", item["id"]).status_code == 200
    with database.session_factory() as session:
        assert svc.is_bookable(session, "530099", "instant")
