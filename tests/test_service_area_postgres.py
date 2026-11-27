"""M6: the service-area territory lookup and the read-only Ops report on
REAL PostgreSQL.

The booking check looks up `service_territories.active` by `code`
(`app/service_area/check.py`); the Ops report runs in a PostgreSQL
`SET TRANSACTION READ ONLY` transaction (`app/service_area/verify.py`).
The SQLite suites cover the logic; this proves both against PostgreSQL.

Runs only when `ECOHOMELY_TEST_POSTGRES_URL` points at a disposable
PostgreSQL database (the schema is dropped and recreated per test).
Synthetic test data only (`tests/service_area_fixtures.py`)."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.main import create_app
from app.service_area import verify
from app.service_area.check import ServiceAreaDecision, decide
from app.service_area.config import load_service_area
from app.territories.models import ServiceTerritory, WorkerServiceTerritory
from app.workers.models import Worker
from tests.conftest import bearer, make_settings
from tests.disposable_db import disposable_postgres_url
from tests.service_area_fixtures import (
    INSIDE_A, INSIDE_B, OUTSIDE_ALL, PIN_A, PIN_B, TERRITORY_A, TERRITORY_B, write_config,
)

PG_URL = disposable_postgres_url()
pytestmark = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
CUSTOMER = bearer("dev-customer-account:cust-1")
JOBS = "/api/v1/customer/jobs"
BODY: dict[str, Any] = {
    "service_id": "cleaning",
    "package_name": "Deep Home Cleaning",
    "scheduled_at": "2030-01-02T10:00:00+05:30",
    "estimated_duration_minutes": 240,
    "address": "SYNTHETIC TEST ADDRESS",
    "area": "Test Area",
    "latitude": INSIDE_A[0],
    "longitude": INSIDE_A[1],
}


@pytest.fixture
def pg() -> Iterator[Database]:
    assert PG_URL
    database = Database(PG_URL)
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-1", name="Test Customer", active=True))
        session.add(Worker(id="w-1", workforce_type="employee", name="W", phone="p-w-1",
                           service_category="Cleaning", active=True))
        session.add_all([
            ServiceTerritory(id="t-a", name="TEST A (synthetic)", code=TERRITORY_A, active=True),
            ServiceTerritory(id="t-b", name="TEST B (synthetic)", code=TERRITORY_B, active=False),
        ])
        session.flush()
        session.add(WorkerServiceTerritory(id="wst-1", worker_id="w-1", territory_id="t-a", active=True))
    yield database
    Base.metadata.drop_all(database.engine)
    database.dispose()


def _client(pg: Database, config: Path | None) -> Iterator[TestClient]:
    settings = make_settings(service_area_enforcement_enabled=True, service_area_config_path=str(config)) \
        if config is not None else make_settings()
    app = create_app(settings, database=pg, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def on(pg: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from _client(pg, write_config(tmp_path))


@pytest.fixture
def off(pg: Database) -> Iterator[TestClient]:
    yield from _client(pg, None)


def _post(client: TestClient, body: dict[str, Any], key: str) -> Any:
    return client.post(JOBS, headers={**CUSTOMER, "Idempotency-Key": key}, json=body)


def _at(point: tuple[float, float]) -> dict[str, Any]:
    return {**BODY, "latitude": point[0], "longitude": point[1]}


def _rows(pg: Database) -> tuple[int, int]:
    with pg.session_factory() as session:
        return (session.scalar(select(func.count()).select_from(Job)) or 0,
                session.scalar(select(func.count()).select_from(JobEvent)) or 0)


def _rejected(response: Any) -> None:
    assert response.status_code == 422, response.text
    assert [d["type"] for d in response.json()["error"]["details"]] == ["area_not_serviceable"]


def test_lookup_through_the_api(on: TestClient, pg: Database) -> None:
    """Active territory: booked (territory_id still null). Inactive
    territory (B), and a pin outside every pincode: refused, nothing
    written — all on PostgreSQL."""
    created = _post(on, BODY, "pg-sa-0001")
    assert created.status_code == 201, created.text
    with pg.session_factory() as session:
        job = session.get(Job, created.json()["id"])
        assert job is not None and job.territory_id is None and job.status == "requested"

    before = _rows(pg)
    _rejected(_post(on, _at(INSIDE_B), "pg-sa-0002"))
    _rejected(_post(on, _at(OUTSIDE_ALL), "pg-sa-0003"))
    assert _rows(pg) == before


def test_lookup_follows_the_live_territory_rows(on: TestClient, pg: Database) -> None:
    """Read on every booking, not cached: deactivating, renaming the code
    and reactivating take effect at once."""
    with pg.session_factory() as session, session.begin():
        session.execute(update(ServiceTerritory).where(ServiceTerritory.id == "t-a").values(active=False))
    _rejected(_post(on, BODY, "pg-sa-0010"))
    with pg.session_factory() as session, session.begin():
        session.execute(update(ServiceTerritory).where(ServiceTerritory.id == "t-a")
                        .values(active=True, code="TEST-OTHER"))
    _rejected(_post(on, BODY, "pg-sa-0011"))  # missing by code
    with pg.session_factory() as session, session.begin():
        session.execute(update(ServiceTerritory).where(ServiceTerritory.id == "t-a").values(code=TERRITORY_A))
    assert _post(on, BODY, "pg-sa-0012").status_code == 201


def test_lookup_decisions_on_a_postgresql_session(pg: Database, tmp_path: Path) -> None:
    """`decide` directly on a PostgreSQL session; the code match is exact
    (PostgreSQL `=` on varchar is case-sensitive)."""
    def lower_a(document: dict[str, Any]) -> None:
        document["pincodes"][0]["territory_code"] = TERRITORY_A.lower()

    config = load_service_area(write_config(tmp_path / "exact"))
    lowered = load_service_area(write_config(tmp_path / "lower", edit_config=lower_a))
    with pg.session_factory() as session:
        assert session.bind is not None and session.bind.dialect.name == "postgresql"
        assert decide(session, config, *INSIDE_A) == ServiceAreaDecision(True, "accepted", PIN_A)
        assert decide(session, config, *INSIDE_B) == ServiceAreaDecision(False, "territory_inactive", PIN_B)
        assert decide(session, config, *OUTSIDE_ALL) == ServiceAreaDecision(False, "outside_enabled_pincodes", None)
        assert decide(session, lowered, *INSIDE_A) == ServiceAreaDecision(False, "territory_missing", PIN_A)
        assert not session.new and not session.dirty


def test_off_is_unchanged_on_postgresql(off: TestClient) -> None:
    for index, point in enumerate([INSIDE_A, INSIDE_B, OUTSIDE_ALL, (12.97, 77.64)]):
        assert _post(off, _at(point), f"pg-sa-off-{index}").status_code == 201


def test_ops_report_runs_read_only_on_postgresql(pg: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    """The real command path: its own engine on PG_URL, `SET TRANSACTION
    READ ONLY`, rollback; nothing written and no URL printed."""
    assert PG_URL
    monkeypatch.setattr("app.core.config.get_settings", lambda: make_settings(database_url=PG_URL))
    before = _rows(pg)
    assert verify.main(["--config", str(write_config(tmp_path)), "--min-workers", "1"]) == 0
    out = capsys.readouterr().out
    document = json.loads(out)
    by_pin = {p["pincode"]: p for p in document["pincodes"]}
    assert (by_pin[PIN_A]["territory"], by_pin[PIN_A]["covering_workers"], by_pin[PIN_A]["verdict"]) == (
        "active", 1, "PASS")
    assert (by_pin[PIN_B]["territory"], by_pin[PIN_B]["verdict"]) == ("inactive", "FAIL")
    assert "e2e:e2e" not in out and "55432" not in out
    assert _rows(pg) == before


def test_read_only_transaction_refuses_writes_on_postgresql(pg: Database) -> None:
    """The guard the report relies on: inside `SET TRANSACTION READ ONLY`,
    PostgreSQL itself refuses a write."""
    from sqlalchemy.exc import InternalError, OperationalError, ProgrammingError

    with pg.session_factory() as session:
        session.execute(text("SET TRANSACTION READ ONLY"))
        with pytest.raises((InternalError, OperationalError, ProgrammingError), match="read-only transaction"):
            session.execute(update(ServiceTerritory).values(name="changed"))
        session.rollback()
    with pg.session_factory() as session:
        assert session.scalar(select(ServiceTerritory.name).where(ServiceTerritory.id == "t-a")) == \
            "TEST A (synthetic)"
