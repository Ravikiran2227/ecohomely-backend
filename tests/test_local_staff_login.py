"""T-M1b: the dev-only loopback staff sign-in of the local profile (STAFF_AUTH_PROVIDER=local), the local seed and the
CORS preflight the Admin console needs. Synthetic data, no network."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select

import app.db.models  # noqa: F401
from app.auth.entra import StaffCredentialsInvalid
from app.auth.local_staff import LIFETIME, LOCAL_TENANT, LocalStaffVerifier
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.dev import local_seed
from app.main import create_app
from app.service_area.status_models import ServiceAreaPincode
from app.staff.models import StaffMember, StaffRoleGrant
from tests.conftest import make_settings, production_settings

CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"
NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
LOOPBACK = ("127.0.0.1", 50000)
LOOPBACK_URL = "http://127.0.0.1:8000"
ORIGIN = "http://127.0.0.1:5190"
OPS = "/api/v1/operations"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'local.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        local_seed.seed_local(session, area_csv=CSV, now=NOW)
    yield db
    db.dispose()


def local_app(database: Database, **settings: object) -> Any:
    values: dict[str, object] = {"staff_auth_provider": "local", "cors_allowed_origins": ORIGIN, **settings}
    return create_app(make_settings(**values), database=database)


@pytest.fixture
def client(database: Database) -> Iterator[TestClient]:
    # T2-M3 (F4): the login also checks the Host header, so the client addresses 127.0.0.1 (not "testserver").
    with TestClient(local_app(database), client=LOOPBACK, base_url=LOOPBACK_URL,
                    raise_server_exceptions=False) as test_client:
        yield test_client


def login(client: TestClient, staff: str) -> dict[str, str]:
    response = client.post("/api/v1/dev/staff/login", json={"staff": staff})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


# --- the verifier -----------------------------------------------------------------------------------------------------


def test_a_token_round_trips_and_names_the_local_tenant() -> None:
    verifier = LocalStaffVerifier(clock=lambda: NOW)
    token, expires = verifier.issue("dh1")
    identity = verifier.verify(token)
    assert (identity.tenant_id, identity.object_id) == (LOCAL_TENANT, "dh1") and expires == NOW + LIFETIME


def test_an_expired_token_is_refused() -> None:
    now = [NOW]
    verifier = LocalStaffVerifier(clock=lambda: now[0])
    token, _ = verifier.issue("dh1")
    now[0] = NOW + LIFETIME - timedelta(seconds=1)
    assert verifier.verify(token).object_id == "dh1"
    now[0] = NOW + LIFETIME
    with pytest.raises(StaffCredentialsInvalid):
        verifier.verify(token)


def test_tampered_foreign_and_malformed_tokens_are_refused() -> None:
    verifier = LocalStaffVerifier(clock=lambda: NOW)
    other = LocalStaffVerifier(clock=lambda: NOW)  # a different random key: another 05 process
    token, _ = verifier.issue("dh1")
    prefix, payload, signature = token.split(".")
    bad = ["", "x", "a.b", "a.b.c.d", token + "x", f"{prefix}.{payload}.{signature[:-2]}AA",
           f"{prefix}.{payload}x.{signature}", f"wrong.{payload}.{signature}", other.issue("dh1")[0],
           "Bearer " + token, f"{prefix}..", f"{prefix}.{payload}."]
    for candidate in bad:
        with pytest.raises(StaffCredentialsInvalid):
            verifier.verify(candidate)
    forged_payload = other.issue("sa1")[0].split(".")[1]  # a payload for sa1 under the wrong signature
    with pytest.raises(StaffCredentialsInvalid):
        verifier.verify(f"{prefix}.{forged_payload}.{signature}")


# --- settings ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("app_env", ["development", "test"])
def test_local_staff_auth_is_allowed_in_development_and_test_on_loopback(app_env: str) -> None:
    for host in ("127.0.0.1", "localhost", "::1"):
        assert make_settings(app_env=app_env, staff_auth_provider="local", api_host=host).staff_auth_provider == "local"


def test_local_staff_auth_is_refused_in_production_and_off_loopback() -> None:
    with pytest.raises(ValidationError, match="STAFF_AUTH_PROVIDER=local is refused when APP_ENV=production"):
        production_settings(staff_auth_provider="local")
    for host in ("0.0.0.0", "192.168.1.5", "example.com", ""):
        with pytest.raises(ValidationError, match="needs API_HOST to be a loopback address"):
            make_settings(staff_auth_provider="local", api_host=host)


def test_config_check_refuses_local_staff_auth_outside_the_development_deployment(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import config_check

    for name in ("DEPLOYMENT_ENV", "STAFF_AUTH_PROVIDER", "APP_ENV", "API_HOST", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:not-a-real-password@127.0.0.1:5432/x")
    monkeypatch.setenv("STAFF_AUTH_PROVIDER", "local")
    # T2-M3 (finding F5): the refusal really fires. An unknown deployment (DEPLOYMENT_ENV=staging with
    # APP_ENV=development) and a non-loopback database are refused for the local sign-in; the development
    # deployment on loopback is accepted.
    monkeypatch.setenv("DEPLOYMENT_ENV", "staging")
    errors = config_check.check({}, env_file=None).errors
    assert "STAFF_AUTH_PROVIDER=local is allowed only for DEPLOYMENT_ENV=development" in errors, errors
    monkeypatch.setenv("DEPLOYMENT_ENV", "development")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:not-a-real-password@db.example.test:5432/x")
    report = config_check.check({}, env_file=None)
    assert not report.ok and any("STAFF_AUTH_PROVIDER=local needs a loopback database" in e for e in report.errors)
    assert "db.example.test" not in report.render() and "not-a-real-password" not in report.render()
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:not-a-real-password@127.0.0.1:5432/x")
    report = config_check.check({}, env_file=None)
    assert report.ok, report.errors


# --- the login route --------------------------------------------------------------------------------------------------


def test_login_returns_a_token_the_staff_routes_accept(client: TestClient) -> None:
    response = client.post("/api/v1/dev/staff/login", json={"staff": "dh1"})
    body = response.json()
    assert response.status_code == 200 and body["roles"] == ["dh"] and body["staff_id"] == "stf-local-dh1"
    assert body["token_type"] == "Bearer" and body["second_factor"].startswith("none")
    headers = {"Authorization": f"Bearer {body['token']}"}
    me = client.get("/api/v1/staff/me", headers=headers).json()  # T2-M2 (owner-approved edit): E-27 adds fields
    assert (me["staff_id"], me["roles"]) == ("stf-local-dh1", ["dh"])
    listing = client.get(f"{OPS}/service-areas", headers=headers)
    assert listing.status_code == 200 and listing.json()["total"] == 35


def test_roles_come_from_the_database_not_from_the_token(client: TestClient, database: Database) -> None:
    headers = login(client, "fo1")  # finance officer: no service-area view role
    assert client.get(f"{OPS}/service-areas", headers=headers).status_code == 403
    with database.session_factory() as session, session.begin():
        member = session.scalar(select(StaffMember).where(StaffMember.entra_object_id == "fo1"))
        session.add(StaffRoleGrant(id="g-extra", staff_id=member.id, role="cs", granted_by="test"))
    assert client.get(f"{OPS}/service-areas", headers=headers).status_code == 200  # the same token, a new grant


def test_login_refusals(client: TestClient, database: Database) -> None:
    url = "/api/v1/dev/staff/login"
    assert client.post(url, json={"staff": "nobody"}).status_code == 401
    assert client.post(url, json={}).status_code == 422
    assert client.post(url, json={"staff": "dh1", "role": "sa"}).status_code == 422
    assert client.post(url, json={"staff": "  "}).status_code == 422
    with database.session_factory() as session, session.begin():
        session.scalar(select(StaffMember).where(StaffMember.entra_object_id == "io1")).active = False
    inactive = client.post(url, json={"staff": "io1"})
    assert inactive.status_code == 403
    # an Entra-tenant member with the same key is not a local member
    with database.session_factory() as session, session.begin():
        session.add(StaffMember(id="stf-entra", entra_tenant_id="some-tenant", entra_object_id="entra-only",
                                display_name="E", active=True))
    assert client.post(url, json={"staff": "entra-only"}).status_code == 401


def test_login_answers_loopback_clients_only(database: Database) -> None:
    with TestClient(local_app(database), client=("203.0.113.9", 4000), raise_server_exceptions=False) as remote:
        response = remote.post("/api/v1/dev/staff/login", json={"staff": "dh1"})
        assert response.status_code == 403 and response.json()["error"]["details"]["reason"] == "loopback_only"
    with TestClient(local_app(database), client=("::1", 4000), base_url="http://[::1]:8000",
                    raise_server_exceptions=False) as v6:
        assert v6.post("/api/v1/dev/staff/login", json={"staff": "dh1"}).status_code == 200


def test_the_login_route_does_not_exist_without_the_local_provider(database: Database) -> None:
    for provider in ("none",):
        app = create_app(make_settings(staff_auth_provider=provider), database=database)
        with TestClient(app, client=LOOPBACK, raise_server_exceptions=False) as plain:
            assert plain.post("/api/v1/dev/staff/login", json={"staff": "dh1"}).status_code == 404
            assert plain.get(f"{OPS}/service-areas").status_code == 404  # no staff realm at all


def test_a_token_of_another_process_or_a_ghost_member_is_refused(database: Database, client: TestClient) -> None:
    other = LocalStaffVerifier()
    assert client.get("/api/v1/staff/me", headers={"Authorization": f"Bearer {other.issue('dh1')[0]}"}
                      ).status_code == 401
    own = client.app.state.staff_verifier
    ghost = own.issue("ghost")[0]  # a valid signature for a key that is no staff member
    assert client.get("/api/v1/staff/me", headers={"Authorization": f"Bearer {ghost}"}).status_code == 403
    assert client.get("/api/v1/staff/me").status_code == 401


def test_two_local_people_can_run_the_two_person_flow_end_to_end(client: TestClient) -> None:
    key = {"Idempotency-Key": "00000000-0000-4000-8000-000000000001"}
    dh1, dh2 = login(client, "dh1"), login(client, "dh2")
    proposal = client.post(f"{OPS}/service-areas/530057/status-proposals", headers={**dh1, **key},
                           json={"model": "instant", "to_status": "pilot", "reason_code": "demand", "daily_cap": 3})
    assert proposal.status_code == 201
    item = proposal.json()["id"]
    own = client.post(f"{OPS}/approvals/{item}/decision", headers=dh1, json={"decision": "approve"})
    assert own.status_code == 409 and own.json()["error"]["details"]["reason"] == "separation_of_duties"
    done = client.post(f"{OPS}/approvals/{item}/decision", headers=dh2, json={"decision": "approve"})
    assert done.status_code == 200 and done.json()["status"] == "approved"
    row = client.get("/api/v1/service-areas/pincodes/530057?model=instant").json()
    assert (row["status"], row["slots_available"]) == ("pilot", True) and "pilot_slots_left_today" not in row


# --- CORS for the console and app previews ----------------------------------------------------------------------------


def test_cors_preflight_allows_the_console_origin_and_its_headers(client: TestClient) -> None:
    preflight = client.options(f"{OPS}/service-areas/530057/suspend", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type,idempotency-key,x-request-id"})
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == ORIGIN
    allowed = preflight.headers["access-control-allow-headers"].lower()
    assert all(h in allowed for h in ("authorization", "idempotency-key", "x-request-id", "content-type"))
    simple = client.get("/api/v1/service-areas/pincodes/530002", headers={"Origin": ORIGIN})
    assert simple.headers["access-control-allow-origin"] == ORIGIN and "x-request-id" in simple.headers[
        "access-control-expose-headers"].lower()


@pytest.mark.parametrize("origin", ["http://localhost:5190", "http://127.0.0.1:5999", "https://evil.example",
                                    "http://127.0.0.1.evil.com:5190"])
def test_cors_refuses_other_origins(client: TestClient, origin: str) -> None:
    response = client.options(f"{OPS}/service-areas", headers={"Origin": origin,
                                                               "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in response.headers


def test_the_profile_script_origins_are_exact_loopback_origins() -> None:
    script = (Path(__file__).resolve().parents[3] / "_local" / "scripts" / "local_profile_05.ps1")
    if not script.exists():
        pytest.skip("the local profile script is outside this repository")
    line = next(ln for ln in script.read_text(encoding="utf-8").splitlines() if "CORS_ALLOWED_ORIGINS =" in ln)
    origins = line.split("'")[1].split(",")
    assert make_settings(cors_allowed_origins=",".join(origins)).cors_origins == origins
    assert all(o.startswith("http://127.0.0.1:") for o in origins) and {ORIGIN, "http://127.0.0.1:5191"} <= set(origins)


# --- the local seed ---------------------------------------------------------------------------------------------------


def test_the_seed_creates_the_local_world_once(database: Database) -> None:
    with database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(StaffMember)) == 17  # T-I: + vt1 (VO and TR)
        assert session.scalar(select(func.count()).select_from(StaffRoleGrant)) == 18
        assert session.scalar(select(func.count()).select_from(ServiceAreaPincode)) == 35
        dh = session.scalars(select(StaffRoleGrant.staff_id).where(StaffRoleGrant.role == "dh")).all()
        assert sorted(dh) == ["stf-local-dh1", "stf-local-dh2"]  # two different department heads
        from app.workers.models import Worker  # T-M2b: the dev workers hold approved pincodes and an active subscription
        from app.gates.models import WorkerSubscription
        from app.gates.pincodes import WorkerServicePincode

        assert {s.worker_id for s in session.scalars(select(WorkerSubscription))} >= {"w-1001", "w-2002"}
        assert session.scalar(select(func.count()).select_from(WorkerServicePincode).where(
            WorkerServicePincode.worker_id == "w-1001")) > 0
    with database.session_factory() as session, session.begin():
        again = local_seed.seed_local(session, area_csv=CSV, now=NOW)
    assert again == {"staff": 0, "grants": 0, "customers": 0, "pincodes": 0}


def test_the_seed_includes_the_partner_dev_workers(database: Database) -> None:
    from app.workers.models import Worker

    with database.session_factory() as session:
        assert {w.id for w in session.scalars(select(Worker))} >= {"w-1001", "w-2002"}


def test_the_seed_refuses_production_and_a_non_local_profile(monkeypatch: pytest.MonkeyPatch,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(local_seed, "get_settings", lambda: make_settings())  # staff provider `none`
    assert local_seed.main([]) == 2 and "Refused" in capsys.readouterr().err
    monkeypatch.setattr(local_seed, "get_settings", lambda: production_settings())
    assert local_seed.main([]) == 2


def test_the_seed_refuses_a_changed_area_list(tmp_path: Path, database: Database) -> None:
    changed = tmp_path / "changed.csv"
    changed.write_text(CSV.read_text(encoding="utf-8").replace("Live,Wave 1", "Live,Wave 2", 1), encoding="utf-8")
    from app.service_area.table import ServiceAreaTableError

    with database.session_factory() as session:
        session.execute(ServiceAreaPincode.__table__.delete())
        with pytest.raises(ServiceAreaTableError, match="SHA-256"):
            local_seed.seed_local(session, area_csv=changed, now=NOW)
