"""T2-M2: the staff realm - Firebase staff sign-in with a TOTP second factor, the TEST-ONLY TOTP fallback (contract D8),
P4 roles with department scoping (T-4 interim vs enforced), forbidden role combinations, `/staff/me` (E-27), the
administrator CLI, and the local dev login still working.

Firebase: the REAL Admin SDK `verify_id_token` in emulator mode (FIREBASE_AUTH_EMULATOR_HOST set: unsigned tokens, the
mode the local emulator issues); no emulator process and no network. Synthetic data; the TOTP seed is the PUBLIC test
seed of `app.staff.totp_fallback`."""

import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from google.auth import crypt, jwt
from pydantic import ValidationError
from sqlalchemy import func, select

import app.db.models  # noqa: F401
from app.auth.entra import StaffCredentialsInvalid, StaffIdentity
from app.auth.firebase_customer_provider import EMULATOR_HOST_ENV_VAR
from app.auth.firebase_staff import FirebaseStaffVerifier, StaffMfaRequired
from app.auth.staff_roles import StaffActor, acts_as_head_of, ensure_head_of
from app.core.errors import ApiError
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.dev import local_seed
from app.main import create_app
from app.staff import cli, totp
from app.staff import totp_fallback as fb
from app.staff.departments import Scoping, combination_problem, scope
from app.staff.models import Department, StaffDepartmentAssignment, StaffMember, StaffRole, StaffRoleGrant
from app.staff.service import RoleCombinationRefused, assign_department, grant_role, upsert_staff_member
from tests.conftest import make_settings, production_settings

PROJECT = "demo-ecohomely"  # the local emulator's demo project (no real project)
TENANT = f"firebase:{PROJECT}"
EMULATOR = "127.0.0.1:9099"
LOOPBACK = ("127.0.0.1", 50000)
API = "/api/v1"
ME = f"{API}/staff/me"
LIST = f"{API}/operations/service-areas"  # E-33, P4 row 17 (view roles incl. DH, IO)
EXCHANGE = f"{API}/dev/staff/totp-session"
R, D = StaffRole, Department


def _key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


_SIGNING_KEY = _key()  # only to shape the JWT; emulator tokens are sent unsigned


def staff_token(uid: str, *, provider: str = "password", second_factor: str | None = "totp",
                role: str | None = "staff", project: str = PROJECT) -> str:
    """An emulator-style (unsigned) Firebase ID token."""
    now = int(time.time())
    firebase: dict[str, Any] = {"identities": {"email": [f"{uid}@example.test"]}, "sign_in_provider": provider}
    if second_factor is not None:
        firebase["sign_in_second_factor"] = second_factor
    claims: dict[str, Any] = {"iss": f"https://securetoken.google.com/{project}", "aud": project,
                              "auth_time": now - 60, "user_id": uid, "sub": uid, "iat": now - 60, "exp": now + 3600,
                              "email": f"{uid}@example.test", "firebase": firebase}
    if role is not None:
        claims["eh_role"] = role
    signed = jwt.encode(crypt.RSASigner.from_string(_SIGNING_KEY, key_id="k1"), claims).decode()
    return signed.rsplit(".", 1)[0] + "."


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, EMULATOR)


# staff key -> (roles, {department: is_head}, active)
STAFF: dict[str, tuple[list[StaffRole], dict[Department, bool], bool]] = {
    "dh-none": ([R.DH], {}, True),  # a DH without a headed department
    "dh-d4": ([R.DH], {D.D4: True}, True),
    "io1": ([R.IO], {}, True),
    "sa1": ([R.SA], {}, True),
    "off": ([R.IO], {}, False),
}


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'staff.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        for uid, (roles, departments, active) in STAFF.items():
            member = upsert_staff_member(session, TENANT, uid, f"Staff {uid}")
            member.active = active
            for role in roles:
                grant_role(session, member, role, "test")
            for department, head in departments.items():
                assign_department(session, member, department, head=head, granted_by="test")
    yield db
    db.dispose()


def firebase_app(database: Database, **settings: object) -> Any:
    values: dict[str, object] = {"staff_auth_provider": "firebase", "staff_firebase_project_id": PROJECT,
                                 "staff_totp_fallback_enabled": True, "firebase_auth_emulator_host": EMULATOR,
                                 **settings}
    return create_app(make_settings(**values), database=database)


def client_for(app: Any) -> TestClient:
    # T2-M3 (F4): the dev sign-in routes also check that the Host header names a loopback host.
    return TestClient(app, client=LOOPBACK, base_url="http://127.0.0.1:8000", raise_server_exceptions=False)


@pytest.fixture
def api(database: Database) -> Iterator[TestClient]:
    with client_for(firebase_app(database)) as test_client:
        yield test_client


def reason(response: Any) -> str | None:
    details = response.json()["error"].get("details")
    return details.get("reason") if isinstance(details, dict) else None


def exchange(api: TestClient, uid: str, code: str | None = None) -> Any:
    code = code if code is not None else fb.test_code(uid, datetime.now(UTC))
    return api.post(EXCHANGE, headers=bearer(staff_token(uid, second_factor=None)), json={"code": code})


# --- RFC 6238 TOTP ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("seconds", "code"), [(59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
                                               (1234567890, "89005924"), (2000000000, "69279037"),
                                               (20000000000, "65353130")])
def test_totp_matches_the_rfc_6238_sha1_vectors(seconds: int, code: str) -> None:
    seed = b"12345678901234567890"
    assert totp.totp(seed, seconds, digits=8) == code
    assert totp.totp(seed, seconds) == code[-6:]


def test_matching_counter_allows_one_step_of_drift_and_refuses_malformed_codes() -> None:
    seed, now = b"12345678901234567890", 1234567890
    step = totp.counter_at(now)
    assert totp.matching_counter(seed, totp.totp(seed, now), now) == step
    assert totp.matching_counter(seed, totp.totp(seed, now - 30), now) == step - 1
    assert totp.matching_counter(seed, totp.totp(seed, now + 30), now) == step + 1
    assert totp.matching_counter(seed, totp.totp(seed, now - 90), now) is None
    for bad in ("", "12345", "1234567", "12a456", " 12345"):
        assert totp.matching_counter(seed, bad, now) is None


# --- the test-only fallback -------------------------------------------------------------------------------------------


def test_the_test_seed_is_fixed_per_user_and_public() -> None:
    assert fb.test_seed("u1") == fb.test_seed("u1") != fb.test_seed("u2")
    assert len(fb.test_seed("u1")) == 20 and fb.test_seed_base32("u1").isalnum()


def test_fallback_issues_a_session_once_per_code_and_verifies_it() -> None:
    now = [datetime(2030, 1, 1, 6, 0, tzinfo=UTC)]
    fallback = fb.TotpFallback(clock=lambda: now[0])
    identity = StaffIdentity(tenant_id=TENANT, object_id="u1")
    token, expires = fallback.issue(identity, fb.test_code("u1", now[0]))
    assert expires == now[0] + fb.LIFETIME and fb.TotpFallback.is_session_token(token)
    assert fallback.verify_session(token, tenant_id=TENANT) == identity
    with pytest.raises(fb.CodeRejected):  # the same code again: replay
        fallback.issue(identity, fb.test_code("u1", now[0]))
    with pytest.raises(fb.CodeRejected):  # an older step after a newer one was used
        fallback.issue(identity, fb.test_code("u1", now[0] - timedelta(seconds=30)))
    now[0] += timedelta(seconds=30)
    fallback.issue(identity, fb.test_code("u1", now[0]))  # the next step works
    with pytest.raises(StaffCredentialsInvalid):
        fallback.verify_session(token, tenant_id="firebase:other")
    now[0] = expires
    with pytest.raises(StaffCredentialsInvalid):
        fallback.verify_session(token, tenant_id=TENANT)


def test_fallback_refuses_tampered_foreign_and_malformed_sessions() -> None:
    now = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
    fallback = fb.TotpFallback(clock=lambda: now)
    other = fb.TotpFallback(clock=lambda: now)  # another 05 process: another key
    token, _ = fallback.issue(StaffIdentity(tenant_id=TENANT, object_id="u1"), fb.test_code("u1", now))
    prefix, payload, signature = token.split(".")
    foreign, _ = other.issue(StaffIdentity(tenant_id=TENANT, object_id="u2"), fb.test_code("u2", now))
    for bad in ("", "x", f"{prefix}.{payload}", f"{prefix}.{payload}.{signature}x", f"{prefix}.{payload}x.{signature}",
                f"other.{payload}.{signature}", foreign, f"{prefix}.{foreign.split('.')[1]}.{signature}",
                f"{prefix}.e30.{signature}", token + ".x"):
        with pytest.raises(StaffCredentialsInvalid):
            fallback.verify_session(bad, tenant_id=TENANT)


def test_fallback_locks_a_user_after_five_wrong_codes_for_fifteen_minutes() -> None:
    now = [datetime(2030, 1, 1, 6, 0, tzinfo=UTC)]
    fallback = fb.TotpFallback(clock=lambda: now[0])
    identity = StaffIdentity(tenant_id=TENANT, object_id="u1")
    for _ in range(fb.MAX_FAILURES):
        with pytest.raises(fb.CodeRejected):
            fallback.issue(identity, "12345")
    with pytest.raises(fb.Locked) as locked:
        fallback.issue(identity, fb.test_code("u1", now[0]))  # even the right code
    assert locked.value.retry_after_seconds == 15 * 60
    fallback.issue(StaffIdentity(tenant_id=TENANT, object_id="u2"), fb.test_code("u2", now[0]))  # others unaffected
    now[0] += fb.LOCK
    fallback.issue(identity, fb.test_code("u1", now[0]))


# --- the Firebase staff verifier --------------------------------------------------------------------------------------


def test_verifier_accepts_a_password_sign_in_with_the_totp_second_factor() -> None:
    verifier = FirebaseStaffVerifier(PROJECT, allow_emulator=True)
    assert verifier.verify(staff_token("u1")) == StaffIdentity(tenant_id=TENANT, object_id="u1")


def test_verifier_requires_the_second_factor() -> None:
    verifier = FirebaseStaffVerifier(PROJECT, allow_emulator=True)
    for second_factor in (None, "phone"):
        with pytest.raises(StaffMfaRequired):
            verifier.verify(staff_token("u1", second_factor=second_factor))
    assert verifier.first_factor(staff_token("u1", second_factor=None)) == (
        StaffIdentity(tenant_id=TENANT, object_id="u1"), False)


@pytest.mark.parametrize("token", [
    lambda: staff_token("u1", provider="phone"),  # a customer / partner sign-in kind
    lambda: staff_token("u1", provider="custom"),
    lambda: staff_token("u1", role="customer"),
    lambda: staff_token("u1", role=None),  # a staff account not enabled by an administrator
    lambda: staff_token("u1", project="demo-other"),  # another project
    lambda: "not-a-token",
    lambda: "",
])
def test_verifier_refuses_non_staff_tokens(token: Any) -> None:
    verifier = FirebaseStaffVerifier(PROJECT, allow_emulator=True)
    with pytest.raises(StaffCredentialsInvalid) as refused:
        verifier.verify(token())
    assert not isinstance(refused.value, StaffMfaRequired)


def test_verifier_never_uses_the_emulator_where_not_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError):
        FirebaseStaffVerifier(PROJECT, allow_emulator=False)
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR)
    with pytest.raises(ValueError):
        FirebaseStaffVerifier(PROJECT, allow_emulator=False, totp_fallback=fb.TotpFallback())
    with pytest.raises(ValueError):
        FirebaseStaffVerifier("  ", allow_emulator=True)


# --- settings ---------------------------------------------------------------------------------------------------------


def _firebase(**overrides: object) -> Any:
    values: dict[str, object] = {"staff_auth_provider": "firebase", "staff_firebase_project_id": PROJECT,
                                 "staff_totp_fallback_enabled": True, "firebase_auth_emulator_host": EMULATOR,
                                 **overrides}
    return make_settings(**values)


def test_settings_accept_the_local_fallback_configuration() -> None:
    settings = _firebase()
    assert (settings.staff_auth_provider, settings.staff_totp_fallback_enabled) == ("firebase", True)
    assert _firebase(firebase_auth_emulator_host="localhost:9099", api_host="::1").staff_totp_fallback_enabled


@pytest.mark.parametrize(("overrides", "message"), [
    ({"staff_firebase_project_id": None}, "STAFF_FIREBASE_PROJECT_ID is required"),
    ({"staff_firebase_project_id": "ecohomely-app", "staff_totp_fallback_enabled": False}, "production Firebase"),
    ({"staff_auth_provider": "none"}, "needs STAFF_AUTH_PROVIDER=firebase"),
    ({"staff_firebase_project_id": "ecohomely-staging"}, "demo-\\* STAFF_FIREBASE_PROJECT_ID"),
    ({"firebase_auth_emulator_host": None}, "FIREBASE_AUTH_EMULATOR_HOST on a loopback"),
    ({"firebase_auth_emulator_host": "10.0.0.5:9099"}, "FIREBASE_AUTH_EMULATOR_HOST on a loopback"),
    ({"api_host": "0.0.0.0"}, "needs API_HOST to be a loopback"),
])
def test_settings_refuse_unsafe_firebase_staff_configuration(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _firebase(**overrides)


@pytest.fixture
def no_emulator_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production settings refuse FIREBASE_AUTH_EMULATOR_HOST itself; these tests check the other rules."""
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR, raising=False)


@pytest.mark.usefixtures("no_emulator_env")
def test_settings_refuse_the_fallback_and_firebase_staff_in_production() -> None:
    with pytest.raises(ValidationError, match="STAFF_TOTP_FALLBACK_ENABLED is refused when APP_ENV=production"):
        production_settings(staff_totp_fallback_enabled=True)
    with pytest.raises(ValidationError):  # production stays Entra-only until the owner decides (OPEN)
        production_settings(staff_auth_provider="firebase", staff_firebase_project_id="ecohomely-app")


@pytest.mark.usefixtures("no_emulator_env")
def test_scoping_defaults_to_interim_only_on_a_loopback_development_api() -> None:
    assert make_settings().staff_department_scoping == "interim"
    assert make_settings(app_env="development").staff_department_scoping == "interim"
    assert make_settings(api_host="0.0.0.0").staff_department_scoping == "enforced"
    assert production_settings().staff_department_scoping == "enforced"
    assert make_settings(staff_department_scoping="enforced").staff_department_scoping == "enforced"


@pytest.mark.usefixtures("no_emulator_env")
def test_interim_scoping_is_refused_in_production_and_off_loopback() -> None:
    for build in (lambda: production_settings(staff_department_scoping="interim"),
                  lambda: make_settings(api_host="0.0.0.0", staff_department_scoping="interim")):
        with pytest.raises(ValidationError, match="STAFF_DEPARTMENT_SCOPING=interim"):
            build()


# --- department scoping (unit) ----------------------------------------------------------------------------------------


def test_scope_enforced_keeps_dh_only_with_a_headed_department() -> None:
    enforced = Scoping.ENFORCED.value
    assert scope(frozenset({R.DH}), {}, enforced).roles == frozenset()
    headed = scope(frozenset({R.DH}), {D.D4: True, D.D3: False}, enforced)
    assert (headed.roles, headed.head_of, headed.departments) == (frozenset({R.DH}), frozenset({D.D4}),
                                                                 frozenset({D.D3, D.D4}))
    io = scope(frozenset({R.IO, R.SA}), {}, enforced)  # a department role carries its home department
    assert (io.roles, io.departments, io.head_of) == (frozenset({R.IO, R.SA}), frozenset({D.D4}), frozenset())


def test_scope_interim_lets_a_dh_head_every_department() -> None:
    interim = scope(frozenset({R.DH}), {}, Scoping.INTERIM.value)
    assert interim.roles == frozenset({R.DH}) and interim.head_of == frozenset(Department)


def test_ensure_head_of_refuses_another_department() -> None:
    actor = StaffActor(subject="s", roles=frozenset({R.DH}), head_of=frozenset({D.D4}))
    assert acts_as_head_of(actor, D.D4) and not acts_as_head_of(actor, D.D3)
    ensure_head_of(actor, D.D4)
    with pytest.raises(ApiError) as refused:
        ensure_head_of(actor, D.D3)
    assert refused.value.details == {"reason": "department_scope", "department": "D3"}
    ensure_head_of(StaffActor(subject="s", roles=frozenset({R.SA})), D.D3, unless=frozenset({R.SA}))
    with pytest.raises(ApiError):  # head_of without the DH role counts for nothing
        ensure_head_of(StaffActor(subject="s", roles=frozenset({R.IO}), head_of=frozenset({D.D3})), D.D3)


@pytest.mark.parametrize(("roles", "refused"), [
    ({R.FO, R.FA}, True), ({R.PA, R.SA}, True), ({R.AU, R.CS}, True), ({R.AU}, False), ({R.DH, R.SA}, False),
    ({R.FO, R.DH}, False),
])
def test_forbidden_role_combinations(roles: set[StaffRole], refused: bool) -> None:
    assert (combination_problem(frozenset(roles)) is not None) is refused


def test_grant_role_refuses_a_forbidden_combination(database: Database) -> None:
    with database.session_factory() as session, session.begin():
        member = upsert_staff_member(session, TENANT, "finance", "Finance")
        grant_role(session, member, R.FO, "test")
        with pytest.raises(RoleCombinationRefused, match="FO and FA"):
            grant_role(session, member, R.FA, "test")
        auditor = upsert_staff_member(session, TENANT, "auditor", "Auditor")
        grant_role(session, auditor, R.AU, "test")
        with pytest.raises(RoleCombinationRefused, match="AU"):
            grant_role(session, auditor, R.CS, "test")
    with database.session_factory() as session:
        assert sorted(session.scalars(select(StaffRoleGrant.role).where(
            StaffRoleGrant.staff_id == member.id))) == ["fo"]


# --- the HTTP staff realm with Firebase -------------------------------------------------------------------------------


def test_staff_me_with_a_firebase_totp_sign_in(api: TestClient) -> None:
    response = api.get(ME, headers=bearer(staff_token("dh-d4")))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == body["staff_id"] and body["name"] == "Staff dh-d4"
    assert (body["roles"], body["departments"], body["my_departments"]) == (["dh"], ["D4"], ["D4"])
    assert body["department_scoping"] == "interim" and len(body["head_of"]) == len(Department)


def test_staff_me_reports_enforced_scoping(database: Database) -> None:
    with client_for(firebase_app(database, staff_department_scoping="enforced")) as api:
        dh = api.get(ME, headers=bearer(staff_token("dh-d4"))).json()
        assert (dh["roles"], dh["head_of"], dh["department_scoping"]) == (["dh"], ["D4"], "enforced")
        dh_none = api.get(ME, headers=bearer(staff_token("dh-none"))).json()
        assert (dh_none["roles"], dh_none["head_of"]) == ([], [])
        io = api.get(ME, headers=bearer(staff_token("io1"))).json()
        assert (io["roles"], io["departments"]) == (["io"], ["D4"])


def test_a_sign_in_without_totp_is_401_mfa_required(api: TestClient) -> None:
    response = api.get(ME, headers=bearer(staff_token("dh-d4", second_factor=None)))
    assert response.status_code == 401 and reason(response) == "mfa_required"


@pytest.mark.parametrize(("uid", "expected"), [("nobody", "staff_unknown"), ("off", "staff_inactive")])
def test_unknown_and_inactive_staff_are_403(api: TestClient, uid: str, expected: str) -> None:
    response = api.get(ME, headers=bearer(staff_token(uid)))
    assert response.status_code == 403 and reason(response) == expected


def test_a_customer_token_is_401(api: TestClient) -> None:
    assert api.get(ME, headers=bearer(staff_token("dh-d4", provider="phone", role="customer"))).status_code == 401


@pytest.mark.parametrize(("scoping", "uid", "status"), [
    ("interim", "dh-none", 200), ("enforced", "dh-none", 403), ("enforced", "dh-d4", 200),
    ("enforced", "io1", 200), ("enforced", "sa1", 200),
])
def test_department_scoping_of_a_dh_grant_on_e33(database: Database, scoping: str, uid: str, status: int) -> None:
    with client_for(firebase_app(database, staff_department_scoping=scoping)) as api:
        response = api.get(LIST, headers=bearer(staff_token(uid)))
        assert response.status_code == status, response.text
        if status == 403:
            assert reason(response) == "role_required"


# --- the test-only TOTP exchange --------------------------------------------------------------------------------------


def test_exchange_gives_a_session_the_staff_routes_accept(api: TestClient) -> None:
    response = exchange(api, "dh-d4")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["roles"] == ["dh"] and body["token"].startswith("staff-totp-fallback.")
    assert "test-only" in body["second_factor"]
    me = api.get(ME, headers=bearer(body["token"]))
    assert me.status_code == 200 and me.json()["staff_id"] == body["staff_id"]
    assert api.get(LIST, headers=bearer(body["token"])).status_code == 200


def test_exchange_refuses_a_replayed_code(api: TestClient) -> None:
    code = fb.test_code("io1", datetime.now(UTC))
    assert exchange(api, "io1", code).status_code == 200
    replay = exchange(api, "io1", code)
    assert replay.status_code == 401 and reason(replay) == "mfa_required"


def test_exchange_locks_after_five_wrong_codes(api: TestClient) -> None:
    for _ in range(fb.MAX_FAILURES):
        wrong = exchange(api, "sa1", "12345")
        assert wrong.status_code == 401 and reason(wrong) == "mfa_required"
    locked = exchange(api, "sa1")
    assert locked.status_code == 429 and reason(locked) == "rate_limited"
    assert 0 < int(locked.headers["Retry-After"]) <= 15 * 60


@pytest.mark.parametrize(("uid", "expected"), [("nobody", "staff_unknown"), ("off", "staff_inactive")])
def test_exchange_refuses_unknown_and_inactive_staff(api: TestClient, uid: str, expected: str) -> None:
    response = exchange(api, uid)
    assert response.status_code == 403 and reason(response) == expected


def test_exchange_needs_a_valid_first_factor(api: TestClient) -> None:
    code = {"code": fb.test_code("dh-d4", datetime.now(UTC))}
    assert api.post(EXCHANGE, json=code).status_code == 401
    assert api.post(EXCHANGE, json=code, headers=bearer("not-a-token")).status_code == 401
    customer = staff_token("dh-d4", provider="phone", role="customer")
    assert api.post(EXCHANGE, json=code, headers=bearer(customer)).status_code == 401
    assert api.post(EXCHANGE, json={**code, "extra": 1},
                    headers=bearer(staff_token("dh-d4", second_factor=None))).status_code == 422


def test_exchange_answers_loopback_clients_only(database: Database) -> None:
    with TestClient(firebase_app(database), client=("192.168.1.20", 50000), raise_server_exceptions=False) as api:
        response = exchange(api, "dh-d4")
        assert response.status_code == 403 and reason(response) == "loopback_only"


def test_exchange_is_absent_without_the_fallback(database: Database) -> None:
    with client_for(firebase_app(database, staff_totp_fallback_enabled=False)) as api:
        assert exchange(api, "dh-d4").status_code == 404
        session = fb.TotpFallback().issue(StaffIdentity(tenant_id=TENANT, object_id="dh-d4"),
                                          fb.test_code("dh-d4", datetime.now(UTC)))[0]
        assert api.get(ME, headers=bearer(session)).status_code == 401  # a session token is not a Firebase token
        assert api.get(ME, headers=bearer(staff_token("dh-d4"))).status_code == 200


def test_a_session_from_another_process_is_refused(api: TestClient) -> None:
    foreign = fb.TotpFallback().issue(StaffIdentity(tenant_id=TENANT, object_id="dh-d4"),
                                      fb.test_code("dh-d4", datetime.now(UTC)))[0]
    assert api.get(ME, headers=bearer(foreign)).status_code == 401


# --- administrator CLI ------------------------------------------------------------------------------------------------


def test_cli_assigns_departments_and_refuses_a_forbidden_grant(database: Database,
                                                               capsys: pytest.CaptureFixture[str]) -> None:
    who = ["--tenant", TENANT, "--object-id", "dh-none"]
    assert cli.main(["assign-department", *who, "--department", "D3", "--head", "--by", "admin"],
                    database=database) == 0
    assert cli.main(["assign-department", *who, "--department", "D3", "--head", "--by", "admin"],
                    database=database) == 0
    assert "already assigned" in capsys.readouterr().out
    assert cli.main(["unassign-department", *who, "--department", "D9"], database=database) == 0
    assert "was not assigned" in capsys.readouterr().out
    assert cli.main(["assign-department", "--tenant", TENANT, "--object-id", "nobody", "--department", "D3",
                     "--by", "admin"], database=database) == 1
    grant = ["grant", "--tenant", TENANT, "--object-id", "new-pa", "--name", "New PA", "--by", "admin"]
    assert cli.main([*grant, "--role", "pa"], database=database) == 0
    assert cli.main([*grant, "--role", "sa"], database=database) == 2
    assert "PA and SA" in capsys.readouterr().err
    assert cli.main(["list"], database=database) == 0
    listing = capsys.readouterr().out
    assert "D3(head)" in listing and "D4(head)" in listing
    with database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(StaffDepartmentAssignment)
                              .where(StaffDepartmentAssignment.department == "D3")) == 1
        pa = session.scalar(select(StaffMember).where(StaffMember.entra_object_id == "new-pa"))
        assert pa is not None and list(session.scalars(select(StaffRoleGrant.role).where(
            StaffRoleGrant.staff_id == pa.id))) == ["pa"]


# --- the local dev login keeps working --------------------------------------------------------------------------------


def test_the_local_dev_login_still_works(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'local.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        local_seed.seed_local(session, area_csv=None, now=datetime(2030, 1, 1, 6, 0, tzinfo=UTC))
    try:
        app = create_app(make_settings(staff_auth_provider="local"), database=db)
        with client_for(app) as api:
            login = api.post(f"{API}/dev/staff/login", json={"staff": "dh1"})
            assert login.status_code == 200, login.text
            me = api.get(ME, headers=bearer(login.json()["token"]))
            assert me.status_code == 200
            assert (me.json()["roles"], me.json()["department_scoping"]) == (["dh"], "interim")
            assert api.get(LIST, headers=bearer(login.json()["token"])).status_code == 200
            assert api.post(EXCHANGE, json={"code": "123456"}).status_code == 404  # no fallback here
    finally:
        db.dispose()
