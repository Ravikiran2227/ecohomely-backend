"""T2-M5: SOS (contract S14): E-100 / E-101 raise (repeat within 60 s, rate limit, job state), E-103 staff view and
actions, E-104 alert-board acknowledgement, the 2-minute escalation to on-call by mock SMS, E-105 contact reveal.
File-backed SQLite with the dev seed; Firebase emulator staff tokens; dev worker and dev customer-account tokens."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

import app.db.models  # noqa: F401
from app.audit.models import StaffAuditEvent
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.auth.firebase_customer_provider import EMULATOR_HOST_ENV_VAR
from app.core.clock import get_now
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.dev.seed import seed
from app.jobs.models import Job
from app.main import create_app
from app.notifications.models import Notification
from app.sos import ops
from app.sos.models import SosAlert
from app.staff.models import Department as D
from app.staff.models import StaffMember
from app.staff.models import StaffRole as R
from app.staff.service import assign_department, grant_role
from tests.conftest import VENDOR, EMPLOYEE, bearer as plain_bearer, make_settings, production_settings
from tests.test_t2_staff_realm import EMULATOR, PROJECT, TENANT, bearer, client_for, reason, staff_token

API = "/api/v1"
NOW = datetime(2030, 1, 8, 5, 0, tzinfo=UTC)
CUSTOMER = plain_bearer("dev-customer-account:cust-t2")
OTHER_CUSTOMER = plain_bearer("dev-customer-account:cust-other")
CUSTOMER_PHONE = "+919800003210"
OPS_LINE, ONCALL = "+919800000098", "+919800000099"
STAFF: dict[str, tuple[list[R], dict[D, bool]]] = {
    "io1": ([R.IO], {}), "oc1": ([R.OC], {}), "cs1": ([R.CS], {}), "dh-d4": ([R.DH], {D.D4: True}),
    "dh-d3": ([R.DH], {D.D3: True}), "fo1": ([R.FO], {}), "sa1": ([R.SA], {}),
    "ops1": ([R.OPERATIONS], {}),  # Session T's alert board (E-104) admits the `operations` role (CR-T2-13); it may
    # view the board but never acknowledge an SOS there (REVIEW_S1 H7)
}
SOS_SETTINGS = {"instant_sos_enabled": True, "sos_ops_line_phone": OPS_LINE, "sos_oncall_phones": ONCALL}


@pytest.fixture(autouse=True)
def _emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, EMULATOR)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'm5.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        seed(session, now=NOW - timedelta(days=1))
        session.add_all([Customer(id="cust-t2", name="C T2", active=True, phone_e164=CUSTOMER_PHONE),
                         Customer(id="cust-other", name="C other", active=True)])
        session.flush()
        for job_id, status in (("job-1001", "en_route"), ("job-1003", "in_progress")):  # w-1001's, under way
            job = session.get(Job, job_id)
            assert job is not None
            job.status, job.customer_id = status, "cust-t2"
        for uid, (roles, departments) in STAFF.items():
            member = StaffMember(id=f"stf-{uid}", entra_tenant_id=TENANT, entra_object_id=uid,
                                 display_name=f"Staff {uid}", active=True)
            session.add(member)
            session.flush()
            for role in roles:
                grant_role(session, member, role, "test")
            for department, head in departments.items():
                assign_department(session, member, department, head=head, granted_by="test")
    yield db
    db.dispose()


@pytest.fixture
def clock() -> list[datetime]:
    return [NOW]


def sos_app(database: Database, clock: list[datetime], **settings: object) -> Any:
    values: dict[str, object] = {"staff_auth_provider": "firebase", "staff_firebase_project_id": PROJECT,
                                 "firebase_auth_emulator_host": EMULATOR, "staff_department_scoping": "enforced",
                                 "instant_alert_acks_enabled": True, **SOS_SETTINGS, **settings}
    application = create_app(make_settings(**values), database=database, auth_provider=DevTokenAuthProvider(),
                             actor_provider=DevActorAuthProvider())
    application.dependency_overrides[get_now] = lambda: clock[0]
    return application


@pytest.fixture
def api(database: Database, clock: list[datetime]) -> Iterator[TestClient]:
    with client_for(sos_app(database, clock)) as test_client:
        yield test_client


def who(uid: str) -> dict[str, str]:
    return bearer(staff_token(uid))


def raise_sos(api: TestClient, job_id: str, headers: dict[str, str], side: str = "customer") -> Any:
    return api.post(f"{API}/{side}/jobs/{job_id}/sos", json={"latitude": 17.7, "longitude": 83.3, "note": "help"},
                    headers=headers)


def alerts(database: Database) -> list[SosAlert]:
    with database.session_factory() as session:
        return list(session.scalars(select(SosAlert).order_by(SosAlert.id)))


def audit(database: Database) -> list[StaffAuditEvent]:
    with database.session_factory() as session:
        return list(session.scalars(select(StaffAuditEvent).order_by(StaffAuditEvent.id)))


def sms(database: Database) -> list[Notification]:
    with database.session_factory() as session:
        return list(session.scalars(select(Notification).where(Notification.channel == "sms").order_by(
            Notification.created_at)))


def board_path(api: TestClient) -> str:
    paths = api.app.openapi()["paths"]  # type: ignore[attr-defined]
    return next(p for p in paths if p.endswith("/alert-board") and "/dev/" not in p)


# --- E-100 / E-101 -------------------------------------------------------------------------------------------------------

def test_a_customer_raises_an_sos_on_their_own_active_job(api: TestClient, database: Database,
                                                          clock: list[datetime]) -> None:
    first = raise_sos(api, "job-1001", CUSTOMER)
    assert first.status_code == 201, first.text
    assert first.json() == {"sos_id": "sos-1", "show_emergency_number": "112", "ops_line_notified": True}
    clock[0] = NOW + timedelta(seconds=59)
    again = raise_sos(api, "job-1001", CUSTOMER)
    assert again.status_code == 200 and again.json()["sos_id"] == "sos-1"
    assert len(alerts(database)) == 1
    found = alerts(database)[0]
    assert (found.reporter_type, found.reporter_id, found.worker_id, found.status) == ("customer", "cust-t2", "w-1001",
                                                                                    "open")
    texts = sms(database)
    assert [(n.recipient_type, n.category, n.recipient_last4) for n in texts] == [("staff", "sos_alert", "0098")]
    assert CUSTOMER_PHONE not in texts[0].body
    assert [e.kind for e in audit(database)] == ["sos.raised"]
    assert reason(raise_sos(api, "job-1001", OTHER_CUSTOMER)) == "job_unknown"  # not their job: 404


def test_the_assigned_partner_raises_an_sos_and_only_on_an_active_job(api: TestClient) -> None:
    assert raise_sos(api, "job-1003", VENDOR, "worker").status_code == 201
    assert reason(raise_sos(api, "job-1003", EMPLOYEE, "worker")) == "job_unknown"  # not assigned to w-2002
    assert reason(raise_sos(api, "job-1002", EMPLOYEE, "worker")) == "job_not_active"  # `assigned`: not yet accepted


def test_a_burst_is_recorded_and_answered_429(api: TestClient, database: Database, clock: list[datetime]) -> None:
    for minute in range(3):
        clock[0] = NOW + timedelta(minutes=2 * minute)
        assert raise_sos(api, "job-1001", CUSTOMER).status_code == 201
    clock[0] = NOW + timedelta(minutes=7)
    limited = raise_sos(api, "job-1001", CUSTOMER)
    assert limited.status_code == 429 and reason(limited) == "rate_limited"
    assert limited.json()["error"]["details"]["sos_id"] == "sos-4"
    assert [a.rate_limited for a in alerts(database)] == [False, False, False, True]  # still recorded
    clock[0] = NOW + timedelta(minutes=11)  # limited attempts count too: 3 in the last 10 minutes
    assert raise_sos(api, "job-1001", CUSTOMER).status_code == 429
    clock[0] = NOW + timedelta(minutes=19)
    assert raise_sos(api, "job-1001", CUSTOMER).status_code == 201  # the window moved on


# --- E-103 / E-104 and escalation -------------------------------------------------------------------------------------------

def test_staff_see_acknowledge_note_and_close(api: TestClient, database: Database, clock: list[datetime]) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    assert api.get(f"{API}/operations/sos", headers=who("cs1")).json()["total"] == 1  # CS may view
    status = f"{API}/operations/sos/sos-1/status"
    assert reason(api.post(status, json={"status": "acknowledged"}, headers=who("cs1"))) == "role_required"
    assert reason(api.post(status, json={"status": "acknowledged"}, headers=who("dh-d3"))) == "department_scope"
    assert reason(api.get(f"{API}/operations/sos", headers=who("fo1"))) == "role_required"
    clock[0] = NOW + timedelta(seconds=75)
    acked = api.post(status, json={"status": "acknowledged"}, headers=who("dh-d4"))
    assert acked.status_code == 200 and acked.json()["acknowledged_by"] == "stf-dh-d4"
    note = api.post(f"{API}/operations/sos/sos-1/notes", json={"body": "Called the customer."}, headers=who("io1"))
    assert note.status_code == 201 and note.json()["notes"][0]["body"] == "Called the customer."
    detail = api.get(f"{API}/operations/sos/sos-1", headers=who("io1")).json()  # CR-B27: locality, never the address
    assert detail["area"] and "pincode" in detail and "address" not in detail and len(detail["notes"]) == 1
    assert api.get(f"{API}/operations/sos", headers=who("io1")).json()["items"][0]["area"] == detail["area"]
    # REVIEW_S1 H7 (§10K): closing is for IO, SA and the D4 head only; OC (acknowledge only) and `operations` are refused
    for uid in ("oc1", "ops1"):
        assert reason(api.post(status, json={"status": "closed", "reason_code": "x"}, headers=who(uid))) == \
            "role_required", uid
    assert reason(api.post(status, json={"status": "closed"}, headers=who("sa1"))) == "reason_required"
    closed = api.post(status, json={"status": "closed", "reason_code": "resolved_safe"}, headers=who("sa1"))
    assert closed.json()["status"] == "closed" and closed.json()["closed_by"] == "stf-sa1"
    assert reason(api.post(status, json={"status": "closed", "reason_code": "x"}, headers=who("io1"))) == \
        "already_closed"
    events = audit(database)
    assert [e.kind for e in events] == ["sos.raised", "sos.acknowledged", "sos.note_added", "sos.closed"]
    assert events[1].after["seconds_to_ack"] == 75
    assert reason(api.get(f"{API}/operations/sos/sos-99", headers=who("io1"))) == "sos_unknown"


def test_the_alert_board_shows_an_open_sos_and_its_acknowledgement_acknowledges_it(
        api: TestClient, database: Database) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    path = board_path(api)
    board = api.get(path, headers=who("ops1"))
    assert board.status_code == 200, board.text
    item = next(i for i in board.json()["items"] if i["kind"] == "sos")
    assert (item["severity"], item["reference_id"], item["job_id"]) == ("high", "sos-1", "job-1001")
    refused = api.post(f"{path}/acknowledgements", json={"key": item["key"]}, headers=who("ops1"))  # H7: legacy role
    assert refused.status_code == 403 and reason(refused) == "sos_responder_required"
    assert alerts(database)[0].status == "open"  # the SOS and its board alert stay unacknowledged
    assert audit(database)[-1].kind == "sos.acknowledge_refused"
    acked = api.post(f"{path}/acknowledgements", json={"key": item["key"]}, headers=who("io1"))
    assert acked.status_code == 201 and acked.json()["acknowledged"] is True
    assert alerts(database)[0].status == "acknowledged"
    assert audit(database)[-1].after["via"] == "alert_board"
    assert not [i for i in api.get(path, headers=who("ops1")).json()["items"] if i["kind"] == "sos"]


def test_an_unacknowledged_sos_escalates_to_on_call_after_2_minutes_once(api: TestClient, database: Database) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    raise_sos(api, "job-1003", VENDOR, "worker")
    api.post(f"{API}/operations/sos/sos-2/status", json={"status": "acknowledged"}, headers=who("io1"))
    settings = make_settings(**SOS_SETTINGS)
    assert ops.run_escalate(database, settings, clock=lambda: NOW + timedelta(seconds=119))[1]["escalated"] == []
    assert ops.run_escalate(database, settings, clock=lambda: NOW + timedelta(minutes=2))[1]["escalated"] == ["sos-1"]
    assert ops.run_escalate(database, settings, clock=lambda: NOW + timedelta(minutes=5))[1]["escalated"] == []
    escalations = [n for n in sms(database) if n.category == "escalation"]
    assert [(n.recipient_last4, n.job_id) for n in escalations] == [("0099", "job-1001")]
    assert alerts(database)[0].escalated_at is not None and alerts(database)[1].escalated_at is None


# --- E-105 contact reveal --------------------------------------------------------------------------------------------------

def reveal(api: TestClient, uid: str, party: str, job_id: str = "job-1001", reason_code: str | None = "safety_call"
           ) -> Any:
    body: dict[str, Any] = {"party": party}
    if reason_code is not None:
        body["reason_code"] = reason_code
    return api.post(f"{API}/operations/jobs/{job_id}/contact-reveal", json=body, headers=who(uid))


def test_customer_contact_only_during_a_live_sos_and_every_attempt_is_audited(api: TestClient,
                                                                              database: Database) -> None:
    refused = reveal(api, "cs1", "customer")
    assert refused.status_code == 403 and reason(refused) == "reveal_not_allowed"
    assert [(e.kind, e.after["why"]) for e in audit(database)] == [("contact.reveal_refused", "no_live_sos")]
    raise_sos(api, "job-1001", CUSTOMER)
    for uid in ("cs1", "io1", "oc1", "dh-d4"):
        shown = reveal(api, uid, "customer")
        assert shown.status_code == 200 and shown.json()["phone"] == CUSTOMER_PHONE, (uid, shown.text)
        assert shown.json()["sos_id"] == "sos-1" and shown.json()["expires_at"].startswith("2030-01-08T07:00")
    assert reason(reveal(api, "dh-d3", "customer")) == "reveal_not_allowed"  # DH of another department
    assert reason(reveal(api, "fo1", "customer")) == "reveal_not_allowed"
    assert reason(reveal(api, "cs1", "customer", reason_code=None)) == "reason_required"
    api.post(f"{API}/operations/sos/sos-1/status", json={"status": "closed", "reason_code": "ok"}, headers=who("io1"))
    assert reason(reveal(api, "cs1", "customer")) == "reveal_not_allowed"  # the SOS is closed
    for event in audit(database):
        assert CUSTOMER_PHONE not in str(event.after) and CUSTOMER_PHONE not in str(event.reason_code)


def test_partner_contact_for_io_and_dh_on_an_active_job(api: TestClient) -> None:
    shown = reveal(api, "io1", "partner")
    assert shown.status_code == 200 and shown.json()["phone"] and shown.json()["sos_id"] is None  # the seeded phone
    assert reason(reveal(api, "cs1", "partner")) == "reveal_not_allowed"
    assert reveal(api, "io1", "partner", job_id="job-1002").status_code == 200  # `assigned`: under way
    assert reveal(api, "io1", "partner", job_id="job-unknown").status_code == 404


# --- configuration --------------------------------------------------------------------------------------------------------

def test_sos_configuration_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="SOS_ONCALL_PHONES"):
        make_settings(instant_sos_enabled=True)
    with pytest.raises(ValidationError, match="E.164"):
        make_settings(instant_sos_enabled=True, sos_oncall_phones="0099")
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR, raising=False)
    with pytest.raises(ValidationError, match="only the mock SMS"):
        production_settings(**SOS_SETTINGS)


def test_the_routes_exist_only_with_sos_enabled(database: Database, clock: list[datetime]) -> None:
    with client_for(sos_app(database, clock, instant_sos_enabled=False)) as off:
        assert raise_sos(off, "job-1001", CUSTOMER).status_code == 404
        assert off.get(f"{API}/operations/sos", headers=who("io1")).status_code == 404
