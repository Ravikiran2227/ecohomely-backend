"""Phase 2.9C: local HTTP integration — the real app served by uvicorn on a
local socket (`tests/http_server.py`), on a database built by the real
migrations (`alembic upgrade head`: SQLite, and the disposable PostgreSQL
when `ECOHOMELY_TEST_POSTGRES_URL` is set).

Identities are local stand-ins: fake Firebase verifiers, the real Entra
verifier with locally generated keys, the in-memory evidence storage double
flagged real. Nothing here reaches Azure, Firebase or Entra.

- readiness and liveness of a migrated, production-configured server;
- the full recorded contract scenario (Customer, Worker and Management
  calls) replayed over HTTP and compared with the recorded fixtures;
- every route refuses anonymous callers;
- a write is committed before its response is sent, and a failed commit is
  reported, never answered 200 (the Phase 2.9C defect: the commit used to
  run after the response had gone out);
- concurrent scope-change decisions (exactly one wins), retries and
  idempotency, cross-worker and cross-role refusals;
- evidence: legacy placeholder rows never pass a production review; upload
  and verification failures; storage outages fail closed;
- a database outage: alive, not ready, 503 for data routes, no leaks."""

import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import OperationalError

from app.core.clock import get_now
from app.customers.identity import VerifiedCustomerIdentity
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database
from app.evidence.models import EvidenceUpload
from app.incidents.models import Incident
from app.jobs.completion_models import JobEvidence, QualityReview
from app.jobs.models import Job
from app.scope_changes.models import ScopeChange, ScopeChangeEvent
from app.territories.models import ServiceTerritory
from app.workers.models import Worker
from tests.contract.scenario import (
    CYCLE2_FLAGS, CYCLE3_FLAGS, CYCLE4_FLAGS, FIREBASE_TOKENS, expire_unpaid, run_cycle2, run_cycle3, run_cycle4,
    run_scenario, shape,
)
from tests.contract.test_api_contract_fixtures import REQUESTS_WITH_SERVER_IDS, _fixtures
from tests.conftest import FakeCustomerIdentityProvider, bearer, make_settings
from tests.disposable_db import assert_disposable, disposable_postgres_url
from tests.evidence_fakes import InMemoryEvidenceStorage, jpeg_bytes
from tests.http_server import HttpApi, http_api
from tests.production_auth import (
    FakeWorkerIdentityProvider, create_production_app, db_fingerprint, ops, quality, seed_staff, worker_identity,
)
from tests.test_e2e_booking_lifecycle import BOOKED_AT, BOOKING, OTHER_WORKER_ID, WORKER_ID, Clock
from tests.test_evidence_migration import _config
from tests.test_evidence_production_guard import _seed_verified

PG_URL = disposable_postgres_url()
API = "/api/v1"
T0 = datetime(2030, 1, 3, 5, 0, tzinfo=UTC)
A, B = bearer("tok-worker-a"), bearer("tok-worker-b")
CUSTOMER, OTHER_CUSTOMER = bearer("tok-customer-a"), bearer("tok-customer-b")
WORKER_TOKENS: dict[str, object] = {"tok-worker-a": worker_identity("uid-a", "+919000000011"),
                                    "tok-worker-b": worker_identity("uid-b", "+919000000012")}
CUSTOMER_TOKENS: dict[str, object] = {
    "tok-customer-a": VerifiedCustomerIdentity(provider="firebase", subject="uid-cust-a", phone_number="+919811100021"),
    "tok-customer-b": VerifiedCustomerIdentity(provider="firebase", subject="uid-cust-b", phone_number="+919811100022"),
}
SECRET = "Sup3rS3cretPw"


def _reset(database: Database) -> None:
    assert_disposable(database.engine)
    Base.metadata.drop_all(database.engine)
    with database.engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
        if database.engine.dialect.name == "postgresql":
            connection.execute(text("DROP FUNCTION IF EXISTS ecohomely_refuse_audit_change()"))


@pytest.fixture(params=["sqlite", "postgres"])
def migrated(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    """A database built by `alembic upgrade head` (append-only triggers
    included), with the workers and customers the flows use, and staff."""
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        url = PG_URL
    else:
        url = f"sqlite:///{tmp_path / 'http.db'}"
    database = Database(url)
    _reset(database)
    command.upgrade(_config(url), "head")
    with database.session_factory() as session, session.begin():
        for worker_id in (WORKER_ID, OTHER_WORKER_ID):  # exactly the contract scenario's workers
            _add_worker(session, worker_id)
        session.add_all([Customer(id="cust-e2e", name="E2E Customer", active=True),
                         Customer(id="cust-other", name="Other Customer", active=True)])
    seed_staff(database)
    yield database
    _reset(database)
    database.dispose()


def _add_worker(session: Any, worker_id: str) -> None:
    session.add(Worker(id=worker_id, workforce_type="employee", name=f"Ravi {worker_id}",
                       phone=f"+9190000{worker_id[-4:].replace('-', '0'):0>4}", service_category="Cleaning",
                       active=True))


def _link_workers(database: Database) -> None:
    with database.session_factory() as session, session.begin():
        for worker_id, uid in ((WORKER_ID, "uid-a"), (OTHER_WORKER_ID, "uid-b")):
            session.execute(update(Worker).where(Worker.id == worker_id)
                            .values(auth_provider="firebase", auth_subject=uid))


def _job(database: Database, job_id: str, *, status: str = "in_progress", worker_id: str = WORKER_ID) -> None:
    with database.session_factory() as session, session.begin():
        session.add(Job(id=job_id, customer_name="C", service_category="Cleaning", package_name="Deep Home Cleaning",
                        address="1 Test Street", area="Indiranagar", latitude=12.97, longitude=77.59,
                        scheduled_at=T0, estimated_duration_minutes=60, priority="normal", status=status,
                        assigned_worker_id=worker_id))


def _production(database: Database, storage: InMemoryEvidenceStorage | None = None, now: Any = None) -> Any:
    app = create_production_app(
        database, worker_identity_provider=FakeWorkerIdentityProvider(dict(WORKER_TOKENS)),
        customer_identity_provider=FakeCustomerIdentityProvider(dict(CUSTOMER_TOKENS)),
        evidence_storage=storage or InMemoryEvidenceStorage(is_real=True))
    app.dependency_overrides[get_now] = now or (lambda: T0)
    return app


def _count(database: Database, model: Any) -> int:
    with database.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


# --- Liveness, readiness, the recorded contract -----------------------------------------------------------------


def test_a_migrated_production_server_is_alive_and_ready(migrated: Database) -> None:
    with http_api(_production(migrated)) as api:
        assert api.get("/health").json() == {"status": "ok", "database": "ok"}
        ready = api.get("/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "checks": {
        "database": "ok", "schema": "ok", "worker_auth": "ok", "staff_auth": "ok", "evidence_storage": "ok",
        "evidence_required": "ok"}}


def test_the_recorded_contract_scenario_over_http(migrated: Database) -> None:
    """The Customer, Worker and Management calls the clients' contract tests
    are built from, sent over HTTP to a server on a migrated database; every
    response keeps its recorded shape and every request is still accepted."""
    from app.auth.dev_actors import DevActorAuthProvider
    from app.auth.dev_provider import DevTokenAuthProvider
    from app.main import create_app

    clock, storage = Clock(), InMemoryEvidenceStorage()
    dev = create_app(make_settings(incident_operations_contact_phone="+91 00000 00000"), database=migrated,
                     auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider(),
                     evidence_storage=storage)
    dev.dependency_overrides[get_now] = lambda: clock.now
    firebase = create_production_app(migrated, settings={"firebase_project_id": "ecohomely-contract"},
                                     customer_identity_provider=FakeCustomerIdentityProvider(dict(FIREBASE_TOKENS)))
    with http_api(dev) as api, http_api(firebase) as fb_api:
        live = run_scenario(api, clock, fb_api, storage)
    # Instant Cycle 2: the same database behind a server with the Cycle 2 flags (mock provider only).
    cycle2 = create_app(make_settings(incident_operations_contact_phone="+91 00000 00000", **CYCLE2_FLAGS),
                        database=migrated, auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    cycle2.dependency_overrides[get_now] = lambda: clock.now
    with http_api(cycle2) as api2:
        run_cycle2(api2, clock, live, expire_unpaid(migrated))
    # Instant Cycle 3: every Cycle 3 flag, mock push provider (nothing is sent).
    cycle3 = create_app(make_settings(incident_operations_contact_phone="+91 00000 00000", **CYCLE3_FLAGS),
                        database=migrated, auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    cycle3.dependency_overrides[get_now] = lambda: clock.now
    with http_api(cycle3) as api3:
        run_cycle3(api3, clock, live, migrated)
    # Instant Cycle 4: activation, scheduler, alert board (mock push provider).
    cycle4 = create_app(make_settings(incident_operations_contact_phone="+91 00000 00000", **CYCLE4_FLAGS),
                        database=migrated, auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    cycle4.dependency_overrides[get_now] = lambda: clock.now
    with http_api(cycle4) as api4:
        run_cycle4(api4, clock, live, migrated)

    fixtures = _fixtures()
    assert sorted(live) == sorted(fixtures)
    assert [n for n, payload in fixtures.items() if shape(live[n]) != shape(payload)] == []
    for name, payload in fixtures.items():
        if name in REQUESTS_WITH_SERVER_IDS:
            assert shape(live[name]) == shape(payload), name
        elif name.endswith(".request"):
            assert live[name] == payload, name


PUBLIC_APP_CONFIG = {"/api/v1/app-config/versions/{app}", "/api/v1/app-config/announcements"}


def test_every_route_refuses_anonymous_callers_over_http(migrated: Database) -> None:
    app = _production(migrated)
    paths = app.openapi()["paths"]
    with http_api(app) as api:
        unexpected = []
        for path, methods in sorted(paths.items()):
            url = path.replace("{", "").replace("}", "")
            for method in methods:
                status = api.request(method.upper(), url, json={}).status_code
                expected = 200 if path in ("/health", "/ready") else 401
                if path == "/share/{token}":
                    expected = 422  # T-M2b E-64 is public by design (the token is the credential); "token" is not a valid one
                if path.endswith("/service-areas/pincodes/{pincode}"):
                    expected = 422  # T-M1a E-30 is public by design; the placeholder "pincode" is not a pincode
                if path in PUBLIC_APP_CONFIG:
                    # Project-head decision 19 Nov 2026 (guard-list item 2): the public app-config reads, allowed only
                    # because they are GET-only, carry no personal data or secret and are rate-limited (proven in
                    # tests/test_t_public_app_config.py). 422: the placeholder / missing query is not valid input.
                    expected = 422 if method == "get" else 405
                if status != expected:
                    unexpected.append((method.upper(), path, status))
    assert len(paths) > 90 and unexpected == []


# --- A response is never sent before its transaction is committed ----------------------------------------------


@pytest.mark.parametrize("failure", ["slow", "fails"])
def test_a_write_is_committed_before_its_response_is_sent(migrated: Database, failure: str) -> None:
    """Phase 2.9C defect: the request session was committed by the exit code
    of a `yield` dependency, which FastAPI runs AFTER the response is sent.
    A client could read 200 before the data was committed — or even though
    the commit then failed. Now the commit happens first: a slow commit
    delays the response, a failed commit is a 503 and nothing is stored."""
    commits: list[str] = []

    def before_commit(session: Any) -> None:
        if not session.info.get("probe"):
            return
        commits.append(failure)
        if failure == "slow":
            time.sleep(0.6)
        else:
            raise OperationalError("COMMIT", {}, Exception("simulated database failure at commit"))

    # Mark only the sessions the served app opens for requests.
    factory = migrated.session_factory
    migrated.session_factory = lambda: factory(info={"probe": True})  # type: ignore[method-assign]
    event.listen(factory, "before_commit", before_commit)
    try:
        with http_api(_production(migrated)) as api:
            response = api.put(f"{API}/operations/territories/terr-http-1", headers=ops(),
                               json={"name": "Koramangala", "code": "KOR", "active": True})
            visible = _count(migrated, ServiceTerritory)  # read immediately, as a client would next
    finally:
        event.remove(factory, "before_commit", before_commit)
        migrated.session_factory = factory  # type: ignore[method-assign]
    assert commits, "the request committed through the probed session"
    if failure == "slow":
        assert response.status_code == 200, response.text
        assert visible == 1, "the response was sent before the write was committed"
    else:
        assert response.status_code == 503, f"a failed commit was answered {response.status_code}"
        assert response.json()["error"]["code"] == "unavailable"
        assert visible == 0


# --- Concurrency, retries, isolation ----------------------------------------------------------------------------


def _scope_change(api: HttpApi, key: str = "scope-key-http-0001", job: str = "job-a",
                  headers: dict[str, str] = A, **overrides: Any) -> Any:
    body = {"change_type": "additional_service", "priority": "medium", "title": "Balcony cleaning",
            "description": "The customer asked for the balcony too.", "requested_scope": "Clean the balcony.",
            **overrides}
    return api.post(f"{API}/worker/jobs/{job}/scope-changes", headers={**headers, "Idempotency-Key": key}, json=body)


def test_concurrent_scope_change_decisions_over_http(migrated: Database) -> None:
    """Six Operations decisions race over real connections (the server runs
    them on its thread pool): exactly one is recorded, every other is refused
    — 409 `already_decided`, or on SQLite possibly 503 when the database is
    locked — and the stored outcome is the winner's."""
    _link_workers(migrated)
    _job(migrated, "job-a")
    with http_api(_production(migrated)) as api:
        created = _scope_change(api)
        assert created.status_code == 201, created.text
        change_id = created.json()["id"]
        barrier = threading.Barrier(6)
        results: list[tuple[str, int, Any]] = []

        def decide(decision: str) -> None:
            body = {"decision": decision, "reason": None if decision == "approved" else "Not in the package."}
            barrier.wait()
            response = api.post(f"{API}/operations/scope-changes/{change_id}/decision", headers=ops(), json=body)
            results.append((decision, response.status_code, response.json()))

        threads = [threading.Thread(target=decide, args=(d,)) for d in ["approved", "rejected"] * 3]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    winners = [(decision, body) for decision, status, body in results if status == 200]
    assert len(winners) == 1, results
    refused = {status for _, status, _ in results if status != 200}
    allowed = {409, 503} if migrated.engine.dialect.name == "sqlite" else {409}
    assert refused <= allowed, results
    assert all(body["error"]["details"]["reason"] == "already_decided"
               for _, status, body in results if status == 409)
    with migrated.session_factory() as session:
        change = session.get(ScopeChange, change_id)
        decided = session.scalars(select(ScopeChangeEvent).where(ScopeChangeEvent.event_type == "decided")).all()
    assert change is not None and change.status == winners[0][0]
    assert len(decided) == 1 and decided[0].to_status == winners[0][0]


def test_retries_are_recorded_once_over_http(migrated: Database) -> None:
    _link_workers(migrated)
    _job(migrated, "job-a")
    with http_api(_production(migrated, now=lambda: BOOKED_AT)) as api:  # bookable: BOOKING is days ahead
        first, again = _scope_change(api), _scope_change(api)
        assert (first.status_code, again.status_code) == (201, 200)
        assert first.json()["id"] == again.json()["id"]
        assert _scope_change(api, title="Something else").status_code == 409  # same key, another body

        report = {"job_id": "job-a", "incident_type": "access_problem", "severity": "low", "title": "Gate locked",
                  "description": "The building gate was locked on arrival."}
        reports = [api.post(f"{API}/worker/incidents",
                            headers={**A, "Idempotency-Key": "incident-key-http-1"}, json=report) for _ in range(2)]
        assert [r.status_code for r in reports] == [201, 200]
        assert reports[0].json()["id"] == reports[1].json()["id"]

        assert api.post(f"{API}/customer/session", headers=CUSTOMER, json={"name": "Asha Rao"}).status_code == 201
        bookings = [api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": "booking-http-0001"},
                             json=BOOKING) for _ in range(2)]
        assert [b.status_code for b in bookings] == [201, 200], bookings[0].text
        assert bookings[0].json()["id"] == bookings[1].json()["id"]
    assert (_count(migrated, ScopeChange), _count(migrated, Incident)) == (1, 1)


def test_cross_worker_and_cross_role_access_is_refused_over_http(migrated: Database) -> None:
    _link_workers(migrated)
    _job(migrated, "job-a")
    with http_api(_production(migrated)) as api:
        change_id = _scope_change(api).json()["id"]
        before = db_fingerprint(migrated)
        assert api.get(f"{API}/worker/jobs/job-a", headers=B).status_code == 403          # another worker's job
        assert _scope_change(api, key="scope-key-http-b001", headers=B).status_code == 403
        assert api.get(f"{API}/worker/scope-changes/{change_id}", headers=B).status_code == 404
        assert api.post(f"{API}/operations/scope-changes/{change_id}/decision", headers=quality(),
                        json={"decision": "approved"}).status_code == 403             # Quality is not Operations
        assert api.get(f"{API}/operations/jobs", headers=A).status_code == 401           # worker token, staff route
        assert api.get(f"{API}/worker/me", headers=ops()).status_code == 401              # staff token, worker route
        assert api.get(f"{API}/worker/jobs", headers=CUSTOMER).status_code == 401         # customer token
        assert api.get(f"{API}/worker/me", headers=bearer("dev:w-e2e:employee")).status_code == 401  # dev token
        assert api.get(f"{API}/worker/me", headers=bearer("not-a-token")).status_code == 401
        assert api.post(f"{API}/customer/session", headers=OTHER_CUSTOMER, json={"name": "Other"}).status_code == 201
        assert api.get(f"{API}/customer/jobs/job-a", headers=OTHER_CUSTOMER).status_code == 403  # not theirs (documented: 403 other's, 404 unknown)
        assert db_fingerprint(migrated) == before


# --- Evidence ---------------------------------------------------------------------------------------------------


def test_legacy_placeholder_evidence_never_passes_a_production_review(migrated: Database) -> None:
    """A job whose evidence was stored as `mock://` references (e.g. before
    enforcement existed) can never pass review in production — not even an
    ordinary first visit. Nothing is written; a fail is still possible."""
    _job(migrated, "job-legacy", status="quality_review")
    with migrated.session_factory() as session, session.begin():
        for n, type_ in enumerate(("before", "after")):
            session.add(JobEvidence(id=f"evd-legacy-{n}", job_id="job-legacy", worker_id=WORKER_ID,
                                    evidence_type=type_, reference=f"mock://{type_}-1", captured_at=T0))
        session.add(QualityReview(id="qr-legacy", job_id="job-legacy", status="pending"))
    review = f"{API}/quality/jobs/job-legacy/review"
    with http_api(_production(migrated)) as api:
        before = db_fingerprint(migrated)
        refused = api.post(review, headers=quality(), json={"result": "passed"})
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["details"]["reason"] == "evidence_not_verifiable"
        assert db_fingerprint(migrated) == before
        failed = api.post(review, headers=quality(), json={"result": "failed", "reason": "No real photos."})
        assert failed.status_code == 200 and failed.json()["job"]["status"] == "re_clean_required"


def test_upload_and_verification_failures_over_http(migrated: Database) -> None:
    _link_workers(migrated)
    _job(migrated, "job-a")
    storage = InMemoryEvidenceStorage(is_real=True)
    uploads = f"{API}/worker/jobs/job-a/evidence/uploads"

    def intent(cid: str, data: bytes, type_: str = "before") -> Any:
        return api.post(uploads, headers=A, json={"client_upload_id": cid, "type": type_,
                                                  "content_type": "image/jpeg", "size_bytes": len(data)})

    with http_api(_production(migrated, storage)) as api:
        storage.available = False                                       # storage outage: nothing written
        assert intent("cid-http-down", jpeg_bytes()).status_code == 503
        assert _count(migrated, EvidenceUpload) == 0
        storage.available = True

        missing = intent("cid-http-missing", jpeg_bytes())                # completed before the bytes arrived
        done = api.post(f"{uploads}/{missing.json()['upload']['id']}/complete", headers=A)
        assert done.status_code == 409, done.text

        small = jpeg_bytes((100, 100))                                    # too small to be evidence
        created = intent("cid-http-small", small)
        storage.client_put(created.json()["upload_request"], small, now=T0)
        rejected = api.post(f"{uploads}/{created.json()['upload']['id']}/complete", headers=A)
        assert rejected.status_code == 200 and rejected.json()["upload"]["status"] == "rejected"

        photo = jpeg_bytes(color=(10, 20, 30))
        created = intent("cid-http-ok", photo)
        storage.client_put(created.json()["upload_request"], photo, now=T0)
        verified = api.post(f"{uploads}/{created.json()['upload']['id']}/complete", headers=A)
        assert verified.status_code == 200 and verified.json()["upload"]["status"] == "verified"

        # Another worker can neither list nor complete these uploads.
        assert api.get(uploads, headers=B).status_code == 403


def test_a_review_pass_fails_closed_while_storage_is_down_over_http(migrated: Database) -> None:
    storage = InMemoryEvidenceStorage(is_real=True)
    with migrated.session_factory() as session, session.begin():
        _add_worker(session, "w-1")  # the worker `_seed_verified` records
    _job(migrated, "job-1", status="quality_review", worker_id="w-1")
    _seed_verified(migrated, storage, "job-1", "eup-http-1", (10, 20, 30))
    with migrated.session_factory() as session, session.begin():
        session.add(QualityReview(id="qr-http-1", job_id="job-1", status="pending"))
    review = f"{API}/quality/jobs/job-1/review"
    with http_api(_production(migrated, storage)) as api:
        storage.available = False
        before = db_fingerprint(migrated)
        down = api.post(review, headers=quality(), json={"result": "passed"})
        assert down.status_code == 503 and down.json()["error"]["details"] == {
            "reason": "evidence_storage_unavailable"}
        assert db_fingerprint(migrated) == before
        storage.available = True
        passed = api.post(review, headers=quality(), json={"result": "passed"})
        assert passed.status_code == 200 and passed.json()["job"]["status"] == "completed"


# --- The database is unavailable --------------------------------------------------------------------------------


def test_a_database_outage_over_http(caplog: pytest.LogCaptureFixture) -> None:
    unreachable = Database(f"postgresql+psycopg://ecohomely:{SECRET}@127.0.0.1:1/ecohomely_e2e",
                           connect_timeout_seconds=1)
    with http_api(_production(unreachable)) as api:
        live = api.get("/health")
        ready = api.get("/ready")
        data = api.get(f"{API}/worker/me", headers=A)
        staff = api.get(f"{API}/operations/jobs", headers=ops())
    assert live.status_code == 200 and live.json()["database"] == "unavailable"
    assert ready.status_code == 503 and ready.json()["checks"]["database"] == "unavailable"
    assert (data.status_code, data.json()["error"]["code"]) == (503, "unavailable")
    assert (staff.status_code, staff.json()["error"]["code"]) == (503, "unavailable")
    for response in (live, ready, data, staff):
        assert SECRET not in response.text and "127.0.0.1" not in response.text
    assert SECRET not in caplog.text
    unreachable.dispose()
