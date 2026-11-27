"""Shared fixtures. No test needs a running PostgreSQL server."""

from collections.abc import Iterator
from datetime import UTC, datetime, time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.config import Settings
from app.db.base import Base
from app.db.session import Database
from app.dev.seed import seed
from app.main import create_app
from app.schedule.models import DayOfWeek, WorkerScheduleEntry

TEST_DATABASE_URL = "postgresql+psycopg://test:test@127.0.0.1:1/ecohomely_test"


class StubDatabase(Database):
    """SQLite-backed Database whose reachability is controlled by the test."""

    def __init__(self, reachable: bool = True) -> None:
        super().__init__("sqlite://")
        self.reachable = reachable

    def is_reachable(self) -> bool:
        return self.reachable


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"app_env": "test", "database_url": TEST_DATABASE_URL}
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


# Phase 2.9A: the smallest configuration production accepts. TEST VALUES ONLY:
# no real Firebase project, Entra tenant or storage account. Where an app is
# built, its identity providers and storage are injected test doubles
# (`tests/production_auth.create_production_app`), so nothing reaches a network.
PRODUCTION_SETTINGS: dict[str, object] = {
    "app_env": "production",
    "customer_auth_provider": "firebase", "firebase_project_id": "ecohomely-test",
    "worker_auth_provider": "firebase", "worker_firebase_project_id": "ecohomely-test",
    # R1 identity: production states its sign-in kinds and checks revocation on sensitive routes.
    "firebase_accepted_signin_kinds": "phone", "firebase_check_revoked": True,
    # R1-FU1: the Worker API's sign-in kinds, stated separately (required: worker auth is firebase).
    "worker_firebase_accepted_signin_kinds": "phone",
    "staff_auth_provider": "entra", "entra_tenant_id": "11111111-2222-3333-4444-555555555555",
    "entra_api_audience": "api://ecohomely-test", "entra_required_scope": "access_as_user",
    # Stage 4 (owner decision 20 Nov 2026): production evidence storage is GCS only (Azure is refused there).
    "evidence_storage_provider": "gcs", "evidence_gcs_bucket": "ecohomely-test-evidence",
    "evidence_gcs_signer_email": "ecohomely-api@ecohomely-test.iam.gserviceaccount.com",
    "evidence_storage_required": True,
}


def production_settings(**overrides: object) -> Settings:
    return make_settings(**{**PRODUCTION_SETTINGS, **overrides})


@pytest.fixture
def database() -> StubDatabase:
    return StubDatabase()


@pytest.fixture
def client(database: StubDatabase) -> Iterator[TestClient]:
    app = create_app(make_settings(), database=database, auth_provider=DevTokenAuthProvider())
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


VENDOR = bearer("dev:w-1001:vendor_worker")
EMPLOYEE = bearer("dev:w-2002:employee")


@pytest.fixture
def seeded_database(tmp_path: Path) -> Iterator[Database]:
    """File-backed SQLite with the full schema and the dev seed rows."""
    database = Database(f"sqlite:///{tmp_path / 'api.db'}")
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session, session.begin():
        seed(session, now=datetime.now(UTC))
    yield database
    database.dispose()


@pytest.fixture
def api(seeded_database: Database) -> Iterator[TestClient]:
    app = create_app(make_settings(), database=seeded_database, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def schedule_every_day(db: Database, *worker_ids: str) -> None:
    """Module 36: dispatch excludes workers not scheduled at the job's
    service time (`scheduled_off`), and the seed gives nobody a schedule.
    Dispatch and acceptance tests that are not about the schedule give
    their workers 00:00-23:59 IST every day (the widest same-day block),
    which covers every seeded job window."""
    with db.session_factory() as session, session.begin():
        for worker_id in worker_ids:
            for day in DayOfWeek:
                session.merge(WorkerScheduleEntry(id=f"sched-{worker_id}-{day.value}", worker_id=worker_id,
                                                  day_of_week=day.value, start_time=time(0, 0),
                                                  end_time=time(23, 59), active=True))


@pytest.fixture
def scheduled_seed_workers(request: pytest.FixtureRequest) -> None:
    """Module 39: accepting a pre-assigned job needs a covering schedule.
    Opted into with `pytestmark`; only touches tests that use the seed."""
    if "seeded_database" in request.fixturenames:
        schedule_every_day(request.getfixturevalue("seeded_database"), "w-1001", "w-2002")


class FakeCustomerIdentityProvider:
    """Module 55E-1: a `CustomerIdentityProvider` for route tests — no
    Firebase, no credentials. `tokens` maps a bearer token to the identity
    it verifies as, or to the exception `verify` raises; any other token is
    invalid. R1 identity: `revocation_checked` records the tokens verified
    with `check_revoked=True` (sensitive routes); `revoked` lists tokens
    refused ONLY by that check (a revoked session)."""

    name = "firebase"

    def __init__(self, tokens: dict[str, object] | None = None, *, revoked: tuple[str, ...] = ()) -> None:
        self.tokens = tokens or {}
        self.revoked = set(revoked)
        self.seen: list[str] = []
        self.revocation_checked: list[str] = []

    def verify(self, token: str, *, check_revoked: bool = False) -> object:
        from app.customers.identity import CustomerCredentialsInvalid

        self.seen.append(token)
        if check_revoked:
            self.revocation_checked.append(token)
            if token in self.revoked:
                raise CustomerCredentialsInvalid
        outcome = self.tokens.get(token)
        if outcome is None:
            raise CustomerCredentialsInvalid
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
