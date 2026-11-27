"""T2-M3: production staff sign-in rules (Firebase + TOTP + revocation + production project, Entra kept for Instant
Ops, no test-only fallback in production, fail-closed config_check), findings F4 (loopback Host on the local login;
`local_seed` refuses a non-loopback database) and F5 (config_check, in `test_local_staff_login.py`), the two-person
department-head API, and the audit log read API E-126.

Firebase tokens are emulator-style (unsigned; the REAL Admin SDK in emulator mode); Entra tokens are signed with the
test key of `tests/production_auth.py`. No network, no credentials; synthetic data only."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth
from pydantic import ValidationError
from sqlalchemy import func, select

import app.db.models  # noqa: F401
from app.audit.models import StaffAuditEvent
from app.audit.service import record
from app.auth import firebase_staff
from app.auth.entra import StaffCredentialsInvalid, StaffIdentity
from app.auth.firebase_customer_provider import EMULATOR_HOST_ENV_VAR, _VerificationOnlyCredential
from app.auth.firebase_staff import FirebaseAndEntraStaffVerifier, FirebaseStaffVerifier
from app.core.clock import get_now
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.dev import local_seed
from app.main import create_app
from app.service_area.status_models import ServiceAreaAuditEvent
from app.staff import cli
from app.staff.models import (
    Department, DepartmentHeadProposal, StaffDepartmentAssignment, StaffMember, StaffRole,
)
from app.staff.service import assign_department, grant_role, upsert_staff_member
from tests.conftest import FakeCustomerIdentityProvider, make_settings, production_settings
from tests.evidence_fakes import InMemoryEvidenceStorage
from tests.production_auth import TENANT as ENTRA_TENANT
from tests.production_auth import FakeWorkerIdentityProvider, entra_token
from tests.production_auth import verifier as entra_verifier
from tests.test_m9b_firebase_project import PROD_PROJECT, _check, _configure
from tests.test_r1_sensitive_routes import _api_routes
from tests.test_t2_staff_realm import EMULATOR, PROJECT, TENANT, bearer, client_for, reason, staff_token

API = "/api/v1"
ME = f"{API}/staff/me"
AUDIT = f"{API}/operations/audit-events"
PROPOSALS = f"{API}/operations/staff/department-head-proposals"
NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
R, D = StaffRole, Department
FIREBASE_PROD = {"staff_auth_provider": "firebase", "staff_firebase_project_id": PROD_PROJECT,
                 "staff_firebase_production_enabled": True, "staff_firebase_check_revoked": True}


@pytest.fixture(autouse=True)
def _emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, EMULATOR)


@pytest.fixture
def no_emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR, raising=False)


def propose_url(staff_id: str) -> str:
    return f"{API}/operations/staff/{staff_id}/department-head-proposals"


# Firebase staff key -> (roles, {department: is_head}, active)
STAFF: dict[str, tuple[list[StaffRole], dict[Department, bool], bool]] = {
    "sa1": ([R.SA], {}, True), "sa2": ([R.SA], {}, True), "sa3": ([R.SA, R.DH], {}, True),
    "dh-new": ([R.DH], {}, True), "dh-d4": ([R.DH], {D.D4: True}, True), "dh-d3": ([R.DH], {D.D3: True}, True),
    "io1": ([R.IO], {}, True), "au1": ([R.AU], {}, True), "pa1": ([R.PA], {}, True), "cs1": ([R.CS], {}, True),
    "off": ([R.DH], {}, False),
}


def staff_id(uid: str) -> str:
    return f"stf-{uid}"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'm3.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        for uid, (roles, departments, active) in STAFF.items():
            member = StaffMember(id=staff_id(uid), entra_tenant_id=TENANT, entra_object_id=uid,
                                 display_name=f"Staff {uid}", active=active)
            session.add(member)
            session.flush()
            for role in roles:
                grant_role(session, member, role, "test")
            for department, head in departments.items():
                assign_department(session, member, department, head=head, granted_by="test")
    yield db
    db.dispose()


def firebase_app(database: Database, clock: list[datetime] | None = None, **settings: object) -> Any:
    values: dict[str, object] = {"staff_auth_provider": "firebase", "staff_firebase_project_id": PROJECT,
                                 "firebase_auth_emulator_host": EMULATOR, "staff_department_scoping": "enforced",
                                 **settings}
    application = create_app(make_settings(**values), database=database)
    if clock is not None:
        application.dependency_overrides[get_now] = lambda: clock[0]
    return application


@pytest.fixture
def clock() -> list[datetime]:
    return [NOW]


@pytest.fixture
def api(database: Database, clock: list[datetime]) -> Iterator[TestClient]:
    with client_for(firebase_app(database, clock)) as test_client:
        yield test_client


def who(uid: str) -> dict[str, str]:
    return bearer(staff_token(uid))


def events(database: Database, kind: str | None = None) -> list[StaffAuditEvent]:
    with database.session_factory() as session:
        query = select(StaffAuditEvent).order_by(StaffAuditEvent.id)
        if kind is not None:
            query = query.where(StaffAuditEvent.kind == kind)
        return list(session.scalars(query))


def is_head(database: Database, uid: str, department: str) -> bool:
    with database.session_factory() as session:
        return bool(session.scalar(select(StaffDepartmentAssignment.is_head).where(
            StaffDepartmentAssignment.staff_id == staff_id(uid), StaffDepartmentAssignment.department == department)))


# --- (1) production staff sign-in: Settings ---------------------------------------------------------------------------


@pytest.mark.usefixtures("no_emulator")
def test_production_accepts_firebase_staff_only_with_every_condition() -> None:
    settings = production_settings(**FIREBASE_PROD)
    assert (settings.staff_auth_provider, settings.staff_firebase_check_revoked) == ("firebase", True)
    assert settings.staff_department_scoping == "enforced" and not settings.staff_totp_fallback_enabled


@pytest.mark.usefixtures("no_emulator")
@pytest.mark.parametrize(("overrides", "message"), [
    ({"staff_firebase_production_enabled": False}, "STAFF_FIREBASE_PRODUCTION_ENABLED=true"),
    ({"staff_firebase_check_revoked": False}, "STAFF_FIREBASE_CHECK_REVOKED must be true"),
    ({"staff_firebase_project_id": "ecohomely-dev-4e198"}, "must be the production Firebase project"),
    ({"staff_firebase_project_id": "demo-ecohomely"}, "must be the production Firebase project"),
    ({"entra_tenant_id": None}, "ENTRA_TENANT_ID required with Firebase staff sign-in"),
    ({"entra_required_scope": ""}, "ENTRA_REQUIRED_SCOPE required with Firebase staff sign-in"),
    ({"staff_totp_fallback_enabled": True}, "STAFF_TOTP_FALLBACK_ENABLED is refused when APP_ENV=production"),
    ({"staff_department_scoping": "interim"}, "STAFF_DEPARTMENT_SCOPING=interim"),
])
def test_production_refuses_firebase_staff_without_a_condition(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        production_settings(**{**FIREBASE_PROD, **overrides})


@pytest.mark.usefixtures("no_emulator")
def test_g1_revocation_checking_is_on_in_production_without_the_flag(database: Database) -> None:
    """G1 (handover 10I): STAFF_FIREBASE_CHECK_REVOKED unset in production -> on; the app's verifier checks it."""
    unset = {k: v for k, v in FIREBASE_PROD.items() if k != "staff_firebase_check_revoked"}
    settings = production_settings(**unset)
    assert settings.staff_firebase_check_revoked is True
    application = create_app(settings, database=database,
                             customer_identity_provider=FakeCustomerIdentityProvider({}),
                             worker_identity_provider=FakeWorkerIdentityProvider({}),
                             evidence_storage=InMemoryEvidenceStorage(is_real=True))
    assert application.state.staff_verifier.checks_revocation
    assert make_settings(staff_auth_provider="firebase", staff_firebase_project_id=PROJECT,
                         firebase_auth_emulator_host=EMULATOR).staff_firebase_check_revoked is False  # dev: emulator


def test_the_production_flags_need_the_firebase_provider() -> None:
    for flag in ("staff_firebase_production_enabled", "staff_firebase_check_revoked"):
        with pytest.raises(ValidationError, match="need STAFF_AUTH_PROVIDER=firebase"):
            make_settings(**{flag: True})


# --- (1) production staff sign-in: the verifier and the app -----------------------------------------------------------


def test_production_verifier_refuses_to_run_without_revocation_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR)
    with pytest.raises(ValueError, match="requires revocation checks"):
        FirebaseStaffVerifier(PROD_PROJECT, allow_emulator=False)
    verifier = FirebaseStaffVerifier(PROD_PROJECT, allow_emulator=False,
                                     revocation_credential=_VerificationOnlyCredential())
    assert verifier.checks_revocation and verifier.requires_second_factor


def test_every_staff_token_is_checked_for_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR)
    verifier = FirebaseStaffVerifier(PROD_PROJECT, allow_emulator=False,
                                     revocation_credential=_VerificationOnlyCredential())
    calls: list[dict[str, Any]] = []
    outcome: list[Any] = [{"uid": "u1", "eh_role": "staff",
                           "firebase": {"sign_in_provider": "password", "sign_in_second_factor": "totp"}}]

    def fake_verify(token: str, app: Any = None, check_revoked: bool = False, **_: Any) -> dict[str, Any]:
        calls.append({"app": app, "check_revoked": check_revoked})
        if isinstance(outcome[0], Exception):
            raise outcome[0]
        return outcome[0]

    monkeypatch.setattr(firebase_staff.firebase_auth, "verify_id_token", fake_verify)
    assert verifier.verify("a-token") == StaffIdentity(tenant_id=f"firebase:{PROD_PROJECT}", object_id="u1")
    assert calls[-1]["check_revoked"] is True and calls[-1]["app"] is verifier._revocation_app
    for refused in (firebase_auth.RevokedIdTokenError("revoked"), firebase_auth.UserDisabledError("disabled"),
                    firebase_auth.UserNotFoundError("gone")):
        outcome[0] = refused
        with pytest.raises(StaffCredentialsInvalid):
            verifier.verify("a-token")


@pytest.mark.usefixtures("no_emulator")
def test_a_production_app_with_firebase_staff_keeps_entra_and_has_no_totp_fallback(database: Database) -> None:
    application = create_app(production_settings(**FIREBASE_PROD), database=database,
                             customer_identity_provider=FakeCustomerIdentityProvider({}),
                             worker_identity_provider=FakeWorkerIdentityProvider({}),
                             evidence_storage=InMemoryEvidenceStorage(is_real=True))
    verifier = application.state.staff_verifier
    assert isinstance(verifier, FirebaseAndEntraStaffVerifier) and verifier.checks_revocation
    assert verifier.totp_fallback is None and verifier.entra_limited_to_instant_ops
    paths = {route.path for route in _api_routes(application.routes)}  # as declared (without /api/v1)
    assert len(paths) > 50 and not any("totp-session" in p or p.startswith("/dev/") for p in paths)
    assert {"/staff/me", "/operations/audit-events", "/operations/staff/department-head-proposals"} <= paths


@pytest.mark.usefixtures("no_emulator")
def test_a_production_app_refuses_an_injected_totp_fallback(database: Database) -> None:
    from app.staff.totp_fallback import TotpFallback

    class Injected:  # a verifier double carrying a fallback: never mounted in production
        totp_fallback = TotpFallback()

        def verify(self, token: str) -> StaffIdentity:
            raise StaffCredentialsInvalid

    with pytest.raises(RuntimeError, match="test-only staff TOTP fallback"):
        create_app(production_settings(), database=database, staff_verifier=Injected(),
                   customer_identity_provider=FakeCustomerIdentityProvider({}),
                   worker_identity_provider=FakeWorkerIdentityProvider({}),
                   evidence_storage=InMemoryEvidenceStorage(is_real=True))


def _entra_member(database: Database, oid: str, roles: list[StaffRole]) -> None:
    with database.session_factory() as session, session.begin():
        member = upsert_staff_member(session, ENTRA_TENANT, oid, f"Entra {oid}")
        for role in roles:
            grant_role(session, member, role, "test")


def test_entra_beside_firebase_counts_only_for_instant_ops(database: Database) -> None:
    _entra_member(database, "oid-ops-sa", [R.OPERATIONS, R.SA])
    composite = FirebaseAndEntraStaffVerifier(FirebaseStaffVerifier(PROJECT, allow_emulator=True), entra_verifier())
    application = create_app(make_settings(staff_auth_provider="firebase", staff_firebase_project_id=PROJECT,
                                           firebase_auth_emulator_host=EMULATOR,
                                           staff_department_scoping="enforced"),
                             database=database, staff_verifier=composite)
    with client_for(application) as api:
        entra_me = api.get(ME, headers=bearer(entra_token("oid-ops-sa")))
        assert entra_me.status_code == 200, entra_me.text
        assert entra_me.json()["roles"] == ["operations"]  # SA does not count through Entra
        assert api.get(PROPOSALS, headers=bearer(entra_token("oid-ops-sa"))).status_code == 403
        assert api.get(ME, headers=who("sa1")).json()["roles"] == ["sa"]  # Firebase: every grant
        assert api.get(ME, headers=who("sa1")).status_code == 200
        for bad in ("not-a-token", "a.b.c", staff_token("sa1", project="demo-other")):
            assert api.get(ME, headers=bearer(bad)).status_code == 401
        assert api.get(ME, headers=bearer(staff_token("sa1", second_factor=None))).status_code == 401


def test_the_issuer_only_chooses_the_verifier() -> None:
    composite = FirebaseAndEntraStaffVerifier(FirebaseStaffVerifier(PROJECT, allow_emulator=True), entra_verifier())
    assert composite.verify(entra_token("oid-x")).tenant_id == ENTRA_TENANT
    assert composite.verify(staff_token("u1")).tenant_id == TENANT
    forged = entra_token("oid-x", iss=f"https://securetoken.google.com/{PROJECT}")  # Entra-signed, Firebase issuer
    for token in (forged, entra_token("oid-x", iss="https://evil.example/")):
        with pytest.raises(StaffCredentialsInvalid):
            composite.verify(token)


# --- (1) config_check (fail closed) -----------------------------------------------------------------------------------


def _staff_env(monkeypatch: pytest.MonkeyPatch, values: dict[str, object]) -> None:
    for key in ("STAFF_FIREBASE_PROJECT_ID", "STAFF_FIREBASE_PRODUCTION_ENABLED", "STAFF_FIREBASE_CHECK_REVOKED",
                "STAFF_TOTP_FALLBACK_ENABLED", "STAFF_DEPARTMENT_SCOPING", "STAFF_AUTH_PROVIDER",
                "FIREBASE_AUTH_EMULATOR_HOST"):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key.upper(), str(value).lower() if isinstance(value, bool) else str(value))


def test_config_check_accepts_production_firebase_staff_with_every_condition(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "production", "production", PROD_PROJECT)
    _staff_env(monkeypatch, FIREBASE_PROD)
    report = _check()
    assert report.ok, report.errors
    assert any("second factor TOTP: required; revocation check: on; test-only TOTP fallback: off" in line
               for line in report.lines)


@pytest.mark.parametrize(("deployment", "overrides", "expected"), [
    ("staging", {}, "Firebase staff sign-in: no staging Firebase project"),
    ("production", {"staff_firebase_project_id": "ecohomely-dev-4e198"}, "STAFF_FIREBASE_PROJECT_ID"),
    ("production", {"staff_firebase_check_revoked": False}, "STAFF_FIREBASE_CHECK_REVOKED"),
    ("production", {"staff_firebase_production_enabled": False}, "STAFF_FIREBASE_PRODUCTION_ENABLED"),
])
def test_config_check_refuses_production_firebase_staff_without_a_condition(
        monkeypatch: pytest.MonkeyPatch, deployment: str, overrides: dict[str, object], expected: str) -> None:
    _configure(monkeypatch, "production", deployment, PROD_PROJECT)
    _staff_env(monkeypatch, {**FIREBASE_PROD, **overrides})
    report = _check()
    assert not report.ok and any(expected in e for e in report.errors), report.errors


def test_config_check_refuses_a_foreign_staff_project_in_development(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "development", "development", "ecohomely-dev-4e198")
    _staff_env(monkeypatch, {"staff_auth_provider": "firebase", "staff_firebase_project_id": "some-other-project"})
    report = _check()
    assert any("STAFF_FIREBASE_PROJECT_ID must be ecohomely-dev-4e198 or a demo-*" in e for e in report.errors)
    _staff_env(monkeypatch, {"staff_auth_provider": "firebase", "staff_firebase_project_id": PROJECT})
    assert _check().ok, _check().errors


def test_config_check_refuses_when_the_second_factor_would_not_be_required(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "production", "production", PROD_PROJECT)
    _staff_env(monkeypatch, FIREBASE_PROD)
    monkeypatch.setattr(FirebaseStaffVerifier, "requires_second_factor", False)
    assert "Firebase staff sign-in must require the TOTP second factor" in _check().errors


# --- (2) F4: loopback Host header and the local seed ------------------------------------------------------------------


@pytest.fixture
def local_db(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'local.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        local_seed.seed_local(session, area_csv=None, now=NOW)
    yield db
    db.dispose()


@pytest.mark.parametrize(("base_url", "status"), [
    ("http://127.0.0.1:8000", 200), ("http://localhost:8000", 200), ("http://[::1]:8000", 200),
    ("http://localhost", 200), ("http://rebind.example:8000", 403), ("http://127.0.0.1.nip.example:8000", 403),
    ("http://testserver", 403),
])
def test_local_login_needs_a_loopback_host_header(local_db: Database, base_url: str, status: int) -> None:
    application = create_app(make_settings(staff_auth_provider="local"), database=local_db)
    with TestClient(application, client=("127.0.0.1", 50000), base_url=base_url,
                    raise_server_exceptions=False) as api:
        response = api.post(f"{API}/dev/staff/login", json={"staff": "dh1"})
        assert response.status_code == status, response.text
        if status == 403:
            assert reason(response) == "host_not_allowed"


def test_the_totp_exchange_needs_a_loopback_host_header(database: Database) -> None:
    application = firebase_app(database, staff_totp_fallback_enabled=True)
    with TestClient(application, client=("127.0.0.1", 50000), base_url="http://rebind.example:8000",
                    raise_server_exceptions=False) as api:
        response = api.post(f"{API}/dev/staff/totp-session", json={"code": "123456"},
                            headers=bearer(staff_token("sa1", second_factor=None)))
        assert response.status_code == 403 and reason(response) == "host_not_allowed"


@pytest.mark.parametrize(("url", "loopback"), [
    ("postgresql+psycopg://u:p@127.0.0.1:55433/ecohomely_dev", True), ("postgresql+psycopg://u:p@localhost/x", True),
    ("postgresql+psycopg://u:p@[::1]:5432/x", True), ("sqlite:///C:/tmp/x.db", True),
    ("postgresql+psycopg://u:p@db.example.test:5432/x", False), ("postgresql+psycopg://u:p@10.0.0.5/x", False),
    ("postgresql+psycopg:///x", False), ("not a url", False),
])
def test_database_is_loopback(url: str, loopback: bool) -> None:
    assert local_seed.database_is_loopback(url) is loopback


def test_local_seed_refuses_a_non_loopback_database(monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    remote = make_settings(staff_auth_provider="local",
                           database_url="postgresql+psycopg://u:not-a-real-password@db.example.test:5432/x")
    monkeypatch.setattr(local_seed, "get_settings", lambda: remote)
    opened: list[str] = []
    monkeypatch.setattr(local_seed, "Database", lambda url: opened.append(url))  # must never be reached
    assert local_seed.main([]) == 2
    assert opened == [] and "loopback database" in capsys.readouterr().err


# --- (3) department-head assignment: two SAs, audited -----------------------------------------------------------------


def propose(api: TestClient, uid: str, by: str = "sa1", *, department: str = "D3", action: str = "assign",
            reason_code: str = "new head of booking operations") -> Any:
    return api.post(propose_url(staff_id(uid)), headers=who(by),
                    json={"department": department, "action": action, "reason_code": reason_code})


def decide(api: TestClient, item: str, by: str, decision: str = "approve", reason_code: str | None = None) -> Any:
    body: dict[str, Any] = {"decision": decision}
    if reason_code is not None:
        body["reason_code"] = reason_code
    return api.post(f"{PROPOSALS}/{item}/decision", headers=who(by), json=body)


def test_a_head_is_assigned_only_after_a_second_super_admin_approves(api: TestClient, database: Database) -> None:
    proposed = propose(api, "dh-new")
    assert proposed.status_code == 201, proposed.text
    item = proposed.json()
    assert (item["kind"], item["status"], item["department"], item["proposed_by"]) == (
        "staff_role", "pending", "D3", staff_id("sa1"))
    assert not is_head(database, "dh-new", "D3")
    listed = api.get(f"{PROPOSALS}?status=pending", headers=who("sa2")).json()
    assert [i["id"] for i in listed["items"]] == [item["id"]]
    approved = decide(api, item["id"], "sa2")
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert approved.json()["decided_by"] == staff_id("sa2")
    assert is_head(database, "dh-new", "D3")
    kinds = [e.kind for e in events(database) if e.kind != "staff.signed_in"]
    assert kinds == ["department_head.proposed", "approval.decided", "department_head.assigned"]
    assigned = events(database, "department_head.assigned")[0]
    assert (assigned.actor, assigned.subject, assigned.department) == (
        staff_id("sa2"), f"staff:{staff_id('dh-new')}", "D3")
    assert assigned.before == {"is_head": False} and assigned.after["is_head"] is True
    # and now the person acts as DH for D3 under the enforced scoping
    assert api.get(ME, headers=who("dh-new")).json()["head_of"] == ["D3"]


def test_removal_is_two_person_too(api: TestClient, database: Database) -> None:
    item = propose(api, "dh-d4", department="D4", action="remove", reason_code="moved to D3").json()
    assert is_head(database, "dh-d4", "D4")
    assert decide(api, item["id"], "sa2").status_code == 200
    assert not is_head(database, "dh-d4", "D4")
    assert api.get(ME, headers=who("dh-d4")).json()["roles"] == []  # a DH heading nothing counts for nothing


@pytest.mark.parametrize(("proposer", "approver"), [("sa1", "sa1")])
def test_the_proposer_cannot_approve(api: TestClient, database: Database, proposer: str, approver: str) -> None:
    item = propose(api, "dh-new", by=proposer).json()
    refused = decide(api, item["id"], approver)
    assert refused.status_code == 409 and reason(refused) == "separation_of_duties"
    assert not is_head(database, "dh-new", "D3") and events(database, "approval.decided") == []


def test_nobody_proposes_or_approves_their_own_headship(api: TestClient, database: Database) -> None:
    own = propose(api, "sa3", by="sa3")
    assert own.status_code == 409 and reason(own) == "separation_of_duties"
    item = propose(api, "sa3", by="sa1").json()  # sa3 holds DH and SA
    refused = decide(api, item["id"], "sa3")
    assert refused.status_code == 409 and reason(refused) == "separation_of_duties"
    assert decide(api, item["id"], "sa2").status_code == 200 and is_head(database, "sa3", "D3")


@pytest.mark.parametrize(("uid", "department", "action", "status", "expected"), [
    ("io1", "D3", "assign", 409, "dh_role_required"),
    ("dh-d4", "D4", "assign", 409, "no_change"),
    ("dh-new", "D3", "remove", 409, "no_change"),
    ("off", "D3", "assign", 409, "staff_inactive"),
    ("ghost", "D3", "assign", 404, "staff_unknown"),
])
def test_proposals_that_would_not_make_sense_are_refused(api: TestClient, database: Database, uid: str,
                                                         department: str, action: str, status: int,
                                                         expected: str) -> None:
    response = propose(api, uid, department=department, action=action)
    assert response.status_code == status and reason(response) == expected
    with database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(DepartmentHeadProposal)) == 0
    assert events(database, "department_head.proposed") == []


def test_one_open_proposal_per_person_and_department(api: TestClient) -> None:
    assert propose(api, "dh-new").status_code == 201
    again = propose(api, "dh-new", by="sa2")
    assert again.status_code == 409 and reason(again) == "proposal_pending"
    assert propose(api, "dh-new", department="D4").status_code == 201


def test_reject_needs_a_reason_and_decides_once(api: TestClient, database: Database) -> None:
    item = propose(api, "dh-new").json()
    no_reason = decide(api, item["id"], "sa2", "reject")
    assert no_reason.status_code == 422 and reason(no_reason) == "note_required"
    rejected = decide(api, item["id"], "sa2", "reject", "not approved by the owner")
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    again = decide(api, item["id"], "sa3", "approve")
    assert again.status_code == 409 and reason(again) == "already_decided"
    assert not is_head(database, "dh-new", "D3")
    assert propose(api, "dh-new").status_code == 201  # a new proposal after the decision


def test_approval_rechecks_the_change(api: TestClient, database: Database) -> None:
    item = propose(api, "dh-new").json()
    assert cli.main(["deactivate", "--tenant", TENANT, "--object-id", "dh-new", "--by", "admin"],
                    database=database) == 0
    stale = decide(api, item["id"], "sa2")
    assert stale.status_code == 409 and reason(stale) == "state_changed"
    assert api.get(f"{PROPOSALS}?status=pending", headers=who("sa1")).json()["total"] == 1


@pytest.mark.parametrize("uid", ["dh-d4", "io1", "au1", "pa1", "cs1"])
def test_only_super_admins_propose_and_decide(api: TestClient, uid: str) -> None:
    response = propose(api, "dh-new", by=uid)
    assert response.status_code == 403 and reason(response) == "role_required"
    assert decide(api, "sr-1", uid).status_code == 403


def test_the_auditor_can_list_but_not_decide(api: TestClient) -> None:
    item = propose(api, "dh-new").json()
    assert api.get(PROPOSALS, headers=who("au1")).json()["items"][0]["id"] == item["id"]
    assert decide(api, item["id"], "au1").status_code == 403


@pytest.mark.parametrize("item", ["sr-999", "ps-1", "sr-", "sr-1x", "x"])
def test_unknown_items_are_404(api: TestClient, item: str) -> None:
    response = decide(api, item, "sa2")
    assert response.status_code == 404 and reason(response) == "approval_unknown"


def test_bodies_are_validated(api: TestClient) -> None:
    url = propose_url(staff_id("dh-new"))
    # "D5" stood for "not a department" until 23 Nov 2026, when migration 0063 made D5 and D6 real
    # (risk R-G). D99 is not a department and is not going to become one.
    for body in ({"department": "D99", "action": "assign", "reason_code": "x"},
                 {"department": "D3", "action": "promote", "reason_code": "x"},
                 {"department": "D3", "action": "assign", "reason_code": "  "},
                 {"department": "D3", "action": "assign", "reason_code": "x", "extra": 1}):
        assert api.post(url, headers=who("sa1"), json=body).status_code == 422


# --- (4) the audit log read API (E-126) -------------------------------------------------------------------------------


def _seed_events(database: Database) -> None:
    with database.session_factory() as session, session.begin():
        record(session, kind="department_head.assigned", actor="stf-sa2", roles=["sa"], subject="staff:stf-x",
               department="D3", reason_code="r", now=NOW - timedelta(hours=3), after={"is_head": True})
        record(session, kind="department_head.assigned", actor="stf-sa2", roles=["sa"], subject="staff:stf-y",
               department="D4", now=NOW - timedelta(hours=2))
        record(session, kind="staff.role_granted", actor="cli:admin", subject="staff:stf-y", now=NOW - timedelta(hours=1))
        session.add(ServiceAreaAuditEvent(event_type="proposed", pincode="530002", product="instant",
                                          from_status="live", to_status="pilot", change_id=7, actor_id="stf-io1",
                                          reason="pilot start", created_at=NOW - timedelta(minutes=90)))
        session.add(ServiceAreaAuditEvent(event_type="approved", pincode="530016", product="regular",
                                          from_status="pilot", to_status="live", change_id=8, actor_id="stf-dh-d3",
                                          reason=None, created_at=NOW - timedelta(minutes=30)))


def test_e126_lists_every_source_newest_first_for_sa_pa_au(api: TestClient, database: Database) -> None:
    _seed_events(database)
    for uid in ("sa1", "pa1", "au1"):
        body = api.get(AUDIT, headers=who(uid)).json()
        listed = [(e["source"], e["kind"]) for e in body["items"] if e["kind"] != "staff.signed_in"]
        assert listed == [("service_area", "service_area.approved"), ("staff", "staff.role_granted"),
                          ("service_area", "service_area.proposed"), ("staff", "department_head.assigned"),
                          ("staff", "department_head.assigned")], uid
    first = api.get(f"{AUDIT}?kind=service_area.proposed", headers=who("sa1")).json()["items"][0]
    assert (first["subject"], first["department"], first["actor"], first["before"], first["after"]) == (
        "pincode:530002", "D4", "stf-io1", {"status": "live"}, {"status": "pilot", "change_id": "ps-7"})


def test_e126_filters(api: TestClient, database: Database) -> None:
    _seed_events(database)

    def kinds(query: str) -> list[str]:
        response = api.get(f"{AUDIT}?{query}", headers=who("au1"))
        assert response.status_code == 200, response.text
        return [e["kind"] for e in response.json()["items"]]

    assert kinds("actor=stf-sa2") == ["department_head.assigned", "department_head.assigned"]
    assert kinds("subject=staff:stf-y") == ["staff.role_granted", "department_head.assigned"]
    assert kinds("subject=pincode:530016") == ["service_area.approved"]
    assert kinds("kind=staff.role_granted") == ["staff.role_granted"]
    since = (NOW - timedelta(minutes=100)).isoformat().replace("+00:00", "Z")
    until = (NOW - timedelta(minutes=45)).isoformat().replace("+00:00", "Z")
    assert kinds(f"from={since}&to={until}") == ["staff.role_granted", "service_area.proposed"]
    page = api.get(f"{AUDIT}?actor=stf-sa2&limit=1&offset=1", headers=who("au1")).json()
    assert (len(page["items"]), page["total"], page["has_more"]) == (1, 2, False)
    bad = api.get(f"{AUDIT}?from={until}&to={since}", headers=who("au1"))
    assert bad.status_code == 422 and reason(bad) == "range_invalid"
    assert api.get(f"{AUDIT}?limit=101", headers=who("au1")).status_code == 422


def test_e126_a_department_head_sees_only_their_departments(api: TestClient, database: Database) -> None:
    _seed_events(database)
    d4 = [(e["kind"], e["department"]) for e in api.get(AUDIT, headers=who("dh-d4")).json()["items"]]
    assert d4 == [("service_area.proposed", "D4"), ("department_head.assigned", "D4")]
    d3 = [e["subject"] for e in api.get(AUDIT, headers=who("dh-d3")).json()["items"]]
    assert d3 == ["pincode:530016", "staff:stf-x"]


@pytest.mark.parametrize("uid", ["io1", "cs1", "dh-new"])  # dh-new heads nothing: DH does not count (enforced)
def test_e126_other_roles_are_refused(api: TestClient, uid: str) -> None:
    response = api.get(AUDIT, headers=who(uid))
    assert response.status_code == 403 and reason(response) == "role_required"


def test_e126_needs_a_staff_sign_in(api: TestClient) -> None:
    assert api.get(AUDIT).status_code == 401
    assert api.get(AUDIT, headers=bearer(staff_token("sa1", second_factor=None))).status_code == 401


# --- E-27 audit `staff.signed_in`, and CLI audit ----------------------------------------------------------------------


def test_staff_me_writes_staff_signed_in_at_most_every_15_minutes(api: TestClient, database: Database,
                                                                   clock: list[datetime]) -> None:
    for _ in range(3):
        assert api.get(ME, headers=who("io1")).status_code == 200
    clock[0] = NOW + timedelta(minutes=15)
    assert api.get(ME, headers=who("io1")).status_code == 200
    signed_in = events(database, "staff.signed_in")
    assert [(e.actor, e.subject) for e in signed_in] == [(staff_id("io1"), f"staff:{staff_id('io1')}")] * 2
    assert signed_in[0].after == {"realm": "firebase", "department_scoping": "enforced"}
    assert signed_in[0].actor_roles == "io"


def test_the_cli_writes_audit_events(database: Database) -> None:
    who_ = ["--tenant", TENANT, "--object-id", "dh-new"]
    assert cli.main(["assign-department", *who_, "--department", "D9", "--head", "--by", "owner"],
                    database=database) == 0
    assert cli.main(["revoke", *who_, "--role", "dh", "--by", "owner"], database=database) == 0
    assert cli.main(["revoke", *who_, "--role", "dh"], database=database) == 0  # nothing to revoke: no event
    assert cli.main(["deactivate", *who_], database=database) == 0
    assert [(e.kind, e.actor, e.department) for e in events(database)] == [
        ("staff.department_assigned", "cli:owner", "D9"), ("staff.role_revoked", "cli:owner", None),
        ("staff.deactivated", "cli:unnamed administrator", None)]
