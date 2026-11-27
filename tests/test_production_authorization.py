"""Phase 2: production authentication and role-based authorization (negative paths).

A production-configured app with fake Firebase verifiers and the REAL Entra
verifier on locally generated keys. Every refused request is checked to leave
the database unchanged."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.auth.worker_identity import WorkerAuthUnavailable
from app.customers.identity import VerifiedCustomerIdentity
from app.db.base import Base
from app.db.session import Database
from app.main import create_app
from app.workers.models import Worker
from tests.conftest import FakeCustomerIdentityProvider, StubDatabase, bearer, make_settings, production_settings
from tests.evidence_fakes import InMemoryEvidenceStorage
from tests.production_auth import (
    AUDIENCE, INACTIVE_OID, OPS_ID, OTHER_TENANT, QUALITY_OID, TENANT, UNMAPPED_OID, FakeWorkerIdentityProvider,
    create_production_app, db_fingerprint, entra_token, ops, other_key, production_app, quality, seed_staff,
    unavailable_key_resolver, verifier, worker_identity,
)
from tests.test_e2e_booking_lifecycle import BOOKED_AT, OTHER_WORKER_ID, WORKER_ID, _schema

API = "/api/v1"
OPS_API = f"{API}/operations"
JOBS = f"{OPS_API}/jobs"
NOW = datetime.now(UTC)

WORKER_TOKENS = {
    "firebase-worker-1": worker_identity("uid-worker-1"),
    "firebase-worker-2": worker_identity("uid-worker-2"),
    "firebase-unlinked": worker_identity("uid-nobody"),
    "firebase-customer-1": worker_identity("uid-customer-1"),  # a CUSTOMER's Firebase user, not a worker
    "firebase-down": WorkerAuthUnavailable(),
}
CUSTOMER_TOKENS = {"firebase-customer-1": VerifiedCustomerIdentity(provider="firebase", subject="uid-customer-1",
                                                                   phone_number="+919811100001")}
WORKER, OTHER_WORKER, UNLINKED = (bearer("firebase-worker-1"), bearer("firebase-worker-2"),
                                  bearer("firebase-unlinked"))
CUSTOMER = bearer("firebase-customer-1")


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'authz.db'}")
    _schema(db)
    seed_staff(db)
    with db.session_factory() as session, session.begin():  # Operations already linked both workers
        for worker_id, uid in ((WORKER_ID, "uid-worker-1"), (OTHER_WORKER_ID, "uid-worker-2")):
            worker = session.get(Worker, worker_id)
            worker.auth_provider, worker.auth_subject = "firebase", uid
    yield db
    Base.metadata.drop_all(db.engine)
    db.dispose()


@pytest.fixture
def api(database: Database) -> Iterator[TestClient]:
    # The app's business clock is the end-to-end tests' booking time (token
    # expiry is still judged against real time by the verifiers).
    with production_app(database, worker_tokens=WORKER_TOKENS, customer_tokens=CUSTOMER_TOKENS,
                        now=lambda: BOOKED_AT) as client:
        yield client


def _unauthorized(response) -> None:  # type: ignore[no-untyped-def]
    assert response.status_code == 401, response.text
    assert response.headers.get("www-authenticate") == "Bearer"
    assert response.json()["error"]["code"] == "unauthorized"


# --- Staff tokens ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("label", "headers"), [
    ("missing", {}),
    ("malformed", bearer("not.a.jwt")),
    ("expired", bearer(entra_token("oid-ops", exp=int((NOW - timedelta(minutes=5)).timestamp())))),
    ("wrong audience", bearer(entra_token("oid-ops", aud="api://another-api"))),
    ("wrong tenant", bearer(entra_token("oid-ops", tid=OTHER_TENANT,
                                        iss=f"https://login.microsoftonline.com/{OTHER_TENANT}/v2.0"))),
    ("foreign signing key", bearer(entra_token("oid-ops", key=other_key()))),
    ("app-only token", bearer(entra_token("oid-ops", drop=("scp",), roles=["operations"]))),
    ("dev operations token", bearer("dev-operations:ops-1")),
    ("dev quality token", bearer("dev-quality:qa-1")),
    ("worker firebase token", bearer("firebase-worker-1")),
    ("customer firebase token", bearer("firebase-customer-1")),
])
def test_invalid_staff_credentials_are_401_and_change_nothing(api: TestClient, database: Database, label: str,
                                                              headers: dict[str, str]) -> None:
    before = db_fingerprint(database)
    _unauthorized(api.get(JOBS, headers=headers))
    _unauthorized(api.post(f"{JOBS}/job-x/validate", headers=headers))
    _unauthorized(api.post(f"{OPS_API}/dispatch/jobs/job-x/offer", headers=headers, json={"valid_for_minutes": 5}))
    _unauthorized(api.put(f"{OPS_API}/workers/{WORKER_ID}/identity", headers=headers,
                          json={"firebase_uid": "uid-attacker"}))
    _unauthorized(api.post(f"{API}/quality/jobs/job-x/review", headers=headers, json={"result": "passed"}))
    assert db_fingerprint(database) == before
    body = api.get(JOBS, headers=headers).text
    assert "oid-ops" not in body and "not.a.jwt" not in body  # never echoed


@pytest.mark.parametrize("oid", [UNMAPPED_OID, INACTIVE_OID])
def test_verified_but_unauthorized_staff_are_403(api: TestClient, database: Database, oid: str) -> None:
    before = db_fingerprint(database)
    for response in (api.get(JOBS, headers=bearer(entra_token(oid))),
                     api.post(f"{API}/quality/jobs/job-x/review", headers=bearer(entra_token(oid)),
                              json={"result": "passed"})):
        assert response.status_code == 403
    assert db_fingerprint(database) == before


def test_roles_claimed_in_a_token_grant_nothing(api: TestClient) -> None:
    token = bearer(entra_token(UNMAPPED_OID, roles=["operations", "quality_reviewer"], groups=["admins"]))
    assert api.get(JOBS, headers=token).status_code == 403


def test_operations_staff_cannot_perform_quality_actions(api: TestClient, database: Database) -> None:
    before = db_fingerprint(database)
    response = api.post(f"{API}/quality/jobs/job-x/review", headers=ops(), json={"result": "passed"})
    assert response.status_code == 403
    assert db_fingerprint(database) == before


@pytest.mark.parametrize(("method", "path", "body"), [
    ("GET", f"{JOBS}", None),
    ("POST", f"{JOBS}/job-x/validate", None),
    ("PUT", f"{JOBS}/job-x/territory", {"territory_id": "terr-e2e"}),
    ("POST", f"{OPS_API}/dispatch/jobs/job-x/offer", {"valid_for_minutes": 5}),
    ("POST", f"{OPS_API}/offers/offer-x/reject", {"reason": "x"}),
    ("PUT", f"{OPS_API}/workers/{WORKER_ID}/qualifications/cleaning", {"status": "approved"}),
    ("PUT", f"{OPS_API}/workers/{WORKER_ID}/identity", {"firebase_uid": "uid-x"}),
    ("POST", f"{OPS_API}/training/assignment-x/assessment", {"result": "pass"}),
])
def test_quality_reviewers_cannot_perform_operations(api: TestClient, database: Database, method: str, path: str,
                                                     body: dict | None) -> None:
    before = db_fingerprint(database)
    assert api.request(method, path, headers=quality(), json=body).status_code == 403
    assert db_fingerprint(database) == before


def test_staff_verification_unavailable_is_503(database: Database) -> None:
    with production_app(database, staff=verifier(unavailable_key_resolver)) as client:
        assert client.get(JOBS, headers=ops()).status_code == 503


def test_the_operator_cannot_be_spoofed(api: TestClient, database: Database) -> None:
    """The recorded operator is the staff id resolved from the verified token,
    whatever the request claims (headers, query parameters, body fields)."""
    from tests.test_e2e_booking_lifecycle import BOOKING, TERRITORY

    assert api.post(f"{API}/customer/session", headers=CUSTOMER, json={"name": "Asha Rao"}).status_code == 201
    job_id = api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": "spoof-key-0001"},
                      json=BOOKING).json()["id"]
    assert api.put(f"{OPS_API}/territories/{TERRITORY}", headers=ops(),
                   json={"name": "T", "code": "T1", "active": True}).status_code == 200
    assert api.put(f"{JOBS}/{job_id}/territory", headers=ops(), json={"territory_id": TERRITORY}).status_code == 200
    spoof = {"X-Operator-Id": "ops-evil", "X-Staff-Role": "quality_reviewer"}
    response = api.post(f"{JOBS}/{job_id}/validate", headers={**ops(), **spoof},
                        params={"operator_id": "ops-evil", "requested_by": "ops-evil"})
    assert response.status_code == 200, response.text
    events = api.get(f"{JOBS}/{job_id}/events", headers=ops()).json()["items"]
    validated = next(e for e in events if e["event_type"] == "validated")
    assert validated["metadata"]["requested_by"] == OPS_ID
    # A body may not carry an operator either (unknown fields are refused).
    assert api.put(f"{OPS_API}/workers/{WORKER_ID}/identity", headers=ops(),
                   json={"firebase_uid": "uid-new", "operator_id": "ops-evil"}).status_code == 422


# --- Worker tokens -------------------------------------------------------------------------------------------

def test_an_unlinked_firebase_identity_is_not_a_worker(api: TestClient, database: Database) -> None:
    before = db_fingerprint(database)
    for headers in (UNLINKED, CUSTOMER):  # a customer's Firebase user is not a worker either
        response = api.get(f"{API}/worker/me", headers=headers)
        assert response.status_code == 403
        assert response.json()["error"]["details"] == {"reason": "worker_not_linked"}
        assert api.put(f"{API}/worker/availability", headers=headers, json={"status": "available"}).status_code == 403
    assert db_fingerprint(database) == before


@pytest.mark.parametrize("token", ["dev:w-e2e:employee", "garbage", ""])
def test_dev_and_invalid_worker_tokens_are_401_in_production(api: TestClient, token: str) -> None:
    _unauthorized(api.get(f"{API}/worker/me", headers=bearer(token) if token else {}))


def test_worker_verification_unavailable_is_503(api: TestClient) -> None:
    assert api.get(f"{API}/worker/me", headers=bearer("firebase-down")).status_code == 503


def test_a_worker_is_the_linked_one_and_cannot_choose_another(api: TestClient) -> None:
    me = api.get(f"{API}/worker/me", headers={**WORKER, "X-Worker-Id": OTHER_WORKER_ID},
                 params={"worker_id": OTHER_WORKER_ID})
    assert me.status_code == 200 and me.json()["id"] == WORKER_ID
    jobs = api.get(f"{API}/worker/jobs", headers={**WORKER, "X-Worker-Id": OTHER_WORKER_ID},
                   params={"worker_id": OTHER_WORKER_ID})
    assert jobs.status_code == 200
    assert all(job["assigned_worker_id"] == WORKER_ID for job in jobs.json()["items"])


def test_an_inactive_linked_worker_is_refused(api: TestClient, database: Database) -> None:
    with database.session_factory() as session, session.begin():
        session.get(Worker, WORKER_ID).active = False
    assert api.get(f"{API}/worker/me", headers=WORKER).status_code == 403


@pytest.mark.parametrize(("method", "path", "body"), [
    ("GET", f"{JOBS}", None),
    ("PUT", f"{OPS_API}/workers/{WORKER_ID}/qualifications/cleaning", {"status": "approved"}),  # own qualification
    ("PUT", f"{OPS_API}/workers/{WORKER_ID}/identity", {"firebase_uid": "uid-worker-1"}),
    ("POST", f"{API}/quality/jobs/job-x/review", {"result": "passed"}),
])
def test_workers_and_customers_cannot_perform_staff_actions(api: TestClient, database: Database, method: str,
                                                            path: str, body: dict | None) -> None:
    before = db_fingerprint(database)
    for headers in (WORKER, CUSTOMER):
        _unauthorized(api.request(method, path, headers=headers, json=body))
    assert db_fingerprint(database) == before


def test_customers_cannot_use_the_worker_api_and_workers_not_the_customer_api(api: TestClient) -> None:
    assert api.get(f"{API}/worker/jobs", headers=CUSTOMER).status_code == 403  # not linked to a worker
    assert api.get(f"{API}/customer/jobs", headers=WORKER).status_code == 401  # not a customer credential


# --- Linking rules -------------------------------------------------------------------------------------------

def test_linking_is_explicit_unique_and_never_by_phone(api: TestClient, database: Database) -> None:
    identity = f"{OPS_API}/workers/{WORKER_ID}/identity"
    other = f"{OPS_API}/workers/{OTHER_WORKER_ID}/identity"
    assert api.get(identity, headers=ops()).json() == {"worker_id": WORKER_ID, "linked": True,
                                                       "auth_provider": "firebase", "firebase_uid": "uid-worker-1"}
    assert api.put(identity, headers=ops(), json={"firebase_uid": "uid-worker-1"}).status_code == 200  # idempotent
    conflict = api.put(identity, headers=ops(), json={"firebase_uid": "uid-new"})
    assert conflict.status_code == 409 and conflict.json()["error"]["details"] == {"reason": "worker_already_linked"}
    assert api.delete(other, headers=ops()).json()["linked"] is False
    in_use = api.put(other, headers=ops(), json={"firebase_uid": "uid-worker-1"})
    assert in_use.status_code == 409 and in_use.json()["error"]["details"] == {"reason": "identity_in_use"}
    for body in ({"phone": "+919000000002"}, {"firebase_uid": "uid y"}, {"firebase_uid": ""}, {}):
        assert api.put(other, headers=ops(), json=body).status_code == 422
    assert api.put(f"{OPS_API}/workers/w-missing/identity", headers=ops(),
                   json={"firebase_uid": "uid-z"}).status_code == 404
    # The unlinked worker can no longer sign in, even with a verified token.
    assert api.get(f"{API}/worker/me", headers=OTHER_WORKER).status_code == 403
    with database.session_factory() as session:
        assert session.scalar(select(Worker.auth_subject).where(Worker.id == OTHER_WORKER_ID)) is None


# --- Development routes and configuration ----------------------------------------------------------------------

def test_production_mounts_no_dev_route_and_refuses_dev_providers() -> None:
    app = create_production_app(StubDatabase())
    assert not {p for p in app.openapi()["paths"] if "/dev/" in p}
    for injected in ({"auth_provider": DevTokenAuthProvider()}, {"actor_provider": DevActorAuthProvider()}):
        with pytest.raises(RuntimeError, match="Development authentication providers"):
            create_production_app(StubDatabase(), **injected)


def test_dev_and_production_realms_never_accept_each_others_tokens(database: Database) -> None:
    """Development with dev auth AND Entra configured: both route sets exist,
    each accepts only its own identities."""
    app = create_app(make_settings(app_env="development", enable_dev_auth=True), database=database,
                     staff_verifier=verifier())
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get(f"{API}/dev/operations/jobs", headers=bearer("dev-operations:ops-1")).status_code == 200
        _unauthorized(client.get(f"{API}/dev/operations/jobs", headers=ops()))
        assert client.get(JOBS, headers=ops()).status_code == 200
        _unauthorized(client.get(JOBS, headers=bearer("dev-operations:ops-1")))
        _unauthorized(client.post(f"{API}/quality/jobs/job-x/review", headers=bearer("dev-quality:qa-1"),
                                  json={"result": "passed"}))


def test_production_without_staff_auth_refuses_to_start() -> None:
    """Phase 2.9A: production used to start without staff identity (and so
    without any Operations / Quality route); it now refuses, in `Settings`
    and again in `create_app`."""
    with pytest.raises(ValueError, match="STAFF_AUTH_PROVIDER must be entra"):
        production_settings(staff_auth_provider="none")
    unchecked = production_settings().model_copy(update={"staff_auth_provider": "none"})
    with pytest.raises(RuntimeError, match="staff identity verifier"):
        create_app(unchecked, database=StubDatabase(), customer_identity_provider=FakeCustomerIdentityProvider({}),
                   worker_identity_provider=FakeWorkerIdentityProvider({}),
                   evidence_storage=InMemoryEvidenceStorage(is_real=True))


@pytest.mark.parametrize("worker_auth_provider", ["dev"])
def test_production_without_worker_auth_refuses_to_start(worker_auth_provider: str) -> None:
    """Phase 2.9A: the `dev` worker provider (worker routes answering 503 in
    production) refuses to start, in `Settings` and again in `create_app`."""
    with pytest.raises(ValueError, match="WORKER_AUTH_PROVIDER must be firebase"):
        production_settings(worker_auth_provider=worker_auth_provider)
    unchecked = production_settings().model_copy(update={"worker_auth_provider": worker_auth_provider})
    with pytest.raises(RuntimeError, match="worker identity provider"):
        create_app(unchecked, database=StubDatabase(), customer_identity_provider=FakeCustomerIdentityProvider({}),
                   staff_verifier=verifier(), evidence_storage=InMemoryEvidenceStorage(is_real=True))


@pytest.mark.parametrize("overrides", [
    {"worker_auth_provider": "firebase"},
    {"staff_auth_provider": "entra"},
    {"staff_auth_provider": "entra", "entra_tenant_id": TENANT, "entra_api_audience": AUDIENCE},
    {"staff_auth_provider": "entra", "entra_tenant_id": TENANT, "entra_required_scope": "s"},
])
def test_a_selected_provider_without_configuration_refuses_to_start(overrides: dict) -> None:
    with pytest.raises(ValueError):
        make_settings(**overrides)


def test_quality_reviewers_hold_only_their_grant(api: TestClient) -> None:
    token = bearer(entra_token(QUALITY_OID))
    assert api.get(f"{JOBS}/job-x", headers=token).status_code == 403
    assert api.post(f"{API}/quality/jobs/no-such-job/review", headers=token,
                    json={"result": "passed"}).status_code == 404  # authorized; the job does not exist

