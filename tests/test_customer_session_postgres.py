"""Module 55E-2: customer identity mapping on REAL PostgreSQL.

Runs only when `ECOHOMELY_TEST_POSTGRES_URL` points at a disposable
PostgreSQL database (the schema is dropped and recreated per test), e.g.

    ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e

Covers what SQLite cannot: the 0013 migration on PostgreSQL, the partial
unique indexes under real concurrency (a competing first session is seen
BLOCKED on the index in `pg_stat_activity`, then resolves), and a failure
after the insert rolling the whole request back. Identities come from a
fake Module 55E-1 provider; requests are real HTTP calls through the app."""

import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.customers import session_schemas
from app.customers.identity import VerifiedCustomerIdentity
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database
from tests.conftest import FakeCustomerIdentityProvider, bearer
from tests.production_auth import create_production_app
from tests.disposable_db import disposable_postgres_url

# Set only to a provably disposable database (`tests/disposable_db.py`).
PG_URL = disposable_postgres_url()
pytestmark = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")

SESSION = "/api/v1/customer/session"
WAIT = 20.0
PHONE = "+919876500001"
BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _identity(uid: str, phone: str = PHONE) -> VerifiedCustomerIdentity:
    return VerifiedCustomerIdentity(provider="firebase", subject=uid, phone_number=phone)


TOKENS: dict[str, object] = {f"token-{n}": _identity(f"uid-{n}") for n in range(8)}  # 8 UIDs, one phone
TOKENS["token-other-phone"] = _identity("uid-0", "+919876500099")


# --- Fixtures ---------------------------------------------------------------------------------


def _reset_schema(database: Database) -> None:
    Base.metadata.drop_all(database.engine)
    with database.engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))


@pytest.fixture
def pg() -> Iterator[Database]:
    assert PG_URL
    database = Database(PG_URL)
    _reset_schema(database)
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-dev-1", name="Dev Customer", active=True))
    yield database
    _reset_schema(database)
    database.dispose()


@pytest.fixture
def api(pg: Database) -> Iterator[TestClient]:
    app = create_production_app(pg, customer_identity_provider=FakeCustomerIdentityProvider(dict(TOKENS)))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _session(api: TestClient, token: str, name: str = "Asha Rao") -> Callable[[], Any]:
    return lambda: api.post(SESSION, headers=bearer(token), json={"name": name})


def _customers(pg: Database) -> list[tuple[Any, ...]]:
    with pg.session_factory() as session:
        return sorted((c.id, c.name, c.auth_provider, c.auth_subject, c.phone_e164)
                      for c in session.scalars(select(Customer)))


def _firebase_customers(pg: Database) -> list[tuple[Any, ...]]:
    return [row for row in _customers(pg) if row[2] == "firebase"]


class _Hold:
    """Holds the FIRST session request after its insert, inside its open
    transaction (its unique-index entries are taken, nothing is committed)
    until released."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.holding, self.release = Event(), Event()
        original, used = session_schemas.CustomerSessionResponse.from_customer, []

        def held(customer: Customer) -> Any:
            if not used:
                used.append(True)
                self.holding.set()
                assert self.release.wait(WAIT), "holder was never released"
            return original(customer)

        monkeypatch.setattr(session_schemas.CustomerSessionResponse, "from_customer", held)


def _await_insert_blocked_on_the_index(pg: Database) -> None:
    deadline = time.monotonic() + WAIT
    query = ("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
             "AND pid <> pg_backend_pid() AND wait_event_type = 'Lock' AND query ILIKE 'INSERT INTO customers%'")
    while True:
        with pg.engine.connect() as connection:
            if connection.execute(text(query)).scalar_one() >= 1:
                return
        assert time.monotonic() < deadline, "the competing first session never waited on the unique index"
        time.sleep(0.05)


def _race(pg: Database, api: TestClient, monkeypatch: pytest.MonkeyPatch, first: str, second: str) -> tuple[Any, Any]:
    hold = _Hold(monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(_session(api, first, "First"))
        assert hold.holding.wait(WAIT), "the first session never inserted"
        b = pool.submit(_session(api, second, "Second"))
        _await_insert_blocked_on_the_index(pg)
        assert not b.done()  # really blocked on the index, not just slow
        hold.release.set()
        return a.result(WAIT), b.result(WAIT)


# --- Migration ----------------------------------------------------------------------------------------------


def _alembic() -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", PG_URL or "")
    return config


def test_0013_applies_on_postgresql_and_its_constraints_hold(pg: Database) -> None:
    _reset_schema(pg)
    command.upgrade(_alembic(), "0012_customer_job_intake")
    engine = create_engine(PG_URL or "")
    with engine.begin() as connection:  # a Module 54 dev customer before the migration
        connection.execute(text("INSERT INTO customers (id, name, active) VALUES ('cust-dev', 'Dev', true)"))
    command.upgrade(_alembic(), "head")

    columns = {c["name"]: c for c in inspect(engine).get_columns("customers")}
    assert all(columns[n]["nullable"] for n in ("auth_provider", "auth_subject", "phone_e164"))
    indexes = {i["name"]: i for i in inspect(engine).get_indexes("customers")}
    assert indexes["uq_customers_auth_provider_auth_subject"]["unique"]
    assert indexes["uq_customers_phone_e164"]["unique"]
    with engine.connect() as connection:  # the dev customer is untouched
        assert connection.execute(text(
            "SELECT auth_provider, auth_subject, phone_e164 FROM customers WHERE id = 'cust-dev'")).one() == (
            None, None, None)

    insert = text("INSERT INTO customers (id, name, active, auth_provider, auth_subject, phone_e164) "
                  "VALUES (:id, 'X', true, :provider, :subject, :phone)")
    with engine.begin() as connection:
        connection.execute(insert, {"id": "c1", "provider": "firebase", "subject": "uid-1", "phone": PHONE})
    for duplicate in ({"id": "c2", "provider": "firebase", "subject": "uid-1", "phone": "+919000000002"},
                      {"id": "c3", "provider": "firebase", "subject": "uid-3", "phone": PHONE},
                      {"id": "c4", "provider": None, "subject": "uid-4", "phone": None},
                      {"id": "c5", "provider": "password", "subject": "uid-5", "phone": None}):
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(insert, duplicate)

    with pytest.raises(RuntimeError, match="Refusing to downgrade 0013"):
        command.downgrade(_alembic(), "0012_customer_job_intake")
    assert "auth_subject" in {c["name"] for c in inspect(engine).get_columns("customers")}  # refusal changed nothing
    engine.dispose()


# --- Races ---------------------------------------------------------------------------------------------------


def test_a_concurrent_first_session_for_the_same_uid_resolves_to_one_customer(
        pg: Database, api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _race(pg, api, monkeypatch, "token-0", "token-0")
    assert (first.status_code, second.status_code) == (201, 200), (first.text, second.text)
    assert second.json() == first.json()
    assert _firebase_customers(pg) == [(first.json()["customer"]["id"], "First", "firebase", "uid-0", PHONE)]


def test_a_concurrent_first_session_with_the_same_phone_is_one_success_and_one_409(
        pg: Database, api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _race(pg, api, monkeypatch, "token-0", "token-1")
    assert (first.status_code, second.status_code) == (201, 409), (first.text, second.text)
    assert second.json()["error"]["details"] == {"reason": "phone_in_use"}
    assert "IntegrityError" not in second.text and "duplicate key" not in second.text
    assert _firebase_customers(pg) == [(first.json()["customer"]["id"], "First", "firebase", "uid-0", PHONE)]


def test_a_burst_of_first_sessions_for_one_uid_creates_one_customer(pg: Database, api: TestClient) -> None:
    start = Barrier(8)

    def go(_: int) -> Any:
        start.wait(WAIT)
        return _session(api, "token-0")()

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(go, range(8)))

    assert sorted(r.status_code for r in responses) == [200] * 7 + [201]
    assert len({r.json()["customer"]["id"] for r in responses}) == 1
    assert len(_firebase_customers(pg)) == 1


def test_a_burst_of_new_uids_sharing_a_phone_creates_one_customer(pg: Database, api: TestClient) -> None:
    start = Barrier(8)

    def go(n: int) -> Any:
        start.wait(WAIT)
        return _session(api, f"token-{n}")()

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(go, range(8)))

    assert sorted(r.status_code for r in responses) == [201] + [409] * 7
    assert all(r.json()["error"]["details"] == {"reason": "phone_in_use"} for r in responses if r.status_code == 409)
    assert len(_firebase_customers(pg)) == 1


# --- Rollback -------------------------------------------------------------------------------------------------


def test_a_failure_after_the_insert_rolls_the_whole_session_back(pg: Database, api: TestClient,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(_customer: Customer) -> Any:
        raise RuntimeError("simulated failure after the insert")

    monkeypatch.setattr(session_schemas.CustomerSessionResponse, "from_customer", explode)
    before = _customers(pg)
    assert _session(api, "token-0")().status_code == 500
    assert _customers(pg) == before


def test_an_existing_uid_with_a_new_phone_writes_nothing(pg: Database, api: TestClient) -> None:
    created = _session(api, "token-0")()
    assert created.status_code == 201
    before = _customers(pg)
    again = _session(api, "token-other-phone", "Renamed")()  # uid-0 with a different phone
    assert (again.status_code, again.json()) == (200, created.json())
    assert _customers(pg) == before
