"""M8 final verification: `GET /api/v1/customer/account/deletion` on REAL
PostgreSQL, through the PRODUCTION-configured app (Firebase customer
identities via the fake verifying provider, no dev principals).

Runs only when `ECOHOMELY_TEST_POSTGRES_URL` points at a disposable
PostgreSQL database (`tests/disposable_db.py`); the schema is built by the
real Alembic migrations (`upgrade head`) and dropped after each test.

Covers: the active-booking count (every `JobStatus`, per customer), that the
endpoint is read only (no INSERT/UPDATE/DELETE statement is issued and no
row version — PostgreSQL `xmin` — changes), authentication and
authorization, that deletion stays unavailable, and that no write method
exists on the route."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.core.clock import get_now
from app.customers import account_deletion
from app.customers.identity import VerifiedCustomerIdentity
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database
from app.jobs.enums import TERMINAL_STATUSES, JobStatus
from app.jobs.models import Job
from tests.conftest import FakeCustomerIdentityProvider, bearer
from tests.disposable_db import disposable_postgres_url
from tests.production_auth import create_production_app, ops
from tests.test_e2e_booking_lifecycle import BOOKED_AT, BOOKING

PG_URL = disposable_postgres_url()
pytestmark = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")

BACKEND_ROOT = Path(__file__).resolve().parents[1]
API = "/api/v1"
DELETION = f"{API}/customer/account/deletion"
SESSION = f"{API}/customer/session"
JOBS = f"{API}/customer/jobs"


def _identity(uid: str, phone: str) -> VerifiedCustomerIdentity:
    return VerifiedCustomerIdentity(provider="firebase", subject=uid, phone_number=phone)


TOKENS: dict[str, object] = {
    "token-a": _identity("uid-a", "+919800000001"),
    "token-b": _identity("uid-b", "+919800000002"),
    "token-unmapped": _identity("uid-unmapped", "+919800000003"),
}
A, B, UNMAPPED = bearer("token-a"), bearer("token-b"), bearer("token-unmapped")


def _alembic() -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", PG_URL or "")
    return config


def _reset_schema(database: Database) -> None:
    Base.metadata.drop_all(database.engine)
    with database.engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))


@pytest.fixture
def pg() -> Iterator[Database]:
    assert PG_URL
    database = Database(PG_URL)
    _reset_schema(database)
    command.upgrade(_alembic(), "head")  # the real migrated schema
    yield database
    _reset_schema(database)
    database.dispose()


@pytest.fixture
def api(pg: Database) -> Iterator[TestClient]:
    app = create_production_app(pg, customer_identity_provider=FakeCustomerIdentityProvider(dict(TOKENS)))
    app.dependency_overrides[get_now] = lambda: BOOKED_AT
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post(SESSION, headers=A, json={"name": "Asha Rao"}).status_code == 201
        assert client.post(SESSION, headers=B, json={"name": "Ravi Kumar"}).status_code == 201
        yield client


def _book(api: TestClient, headers: dict[str, str], key: str) -> str:
    response = api.post(JOBS, headers={**headers, "Idempotency-Key": key}, json=BOOKING)
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _set_status(pg: Database, job_id: str, status: JobStatus) -> None:
    with pg.session_factory() as session, session.begin():
        job = session.get(Job, job_id)
        assert job is not None
        job.status = status
        # Instant Cycle 2: the terminal statuses carry their recorded facts (DB checks).
        if status == JobStatus.CANCELLED:
            job.cancelled_at = datetime(2030, 1, 2, tzinfo=UTC)
            job.cancellation_reason, job.cancelled_by_type = "other", "operations"
        elif status == JobStatus.NO_SHOW:
            job.no_show_at = datetime(2030, 1, 2, tzinfo=UTC)


def _customer_id(pg: Database, uid: str) -> str:
    with pg.session_factory() as session:
        return str(session.scalar(select(Customer.id).where(Customer.auth_subject == uid)))


def _sql_active(pg: Database, customer_id: str) -> int:
    """The same count, independently, in plain SQL."""
    with pg.engine.connect() as connection:
        return int(connection.execute(
            text("SELECT count(*) FROM jobs WHERE customer_id = :c AND status NOT IN ('completed', 'cancelled', 'no_show')"),
            {"c": customer_id}).scalar_one())


def _status(api: TestClient, headers: dict[str, str]) -> dict[str, Any]:
    response = api.get(DELETION, headers=headers)
    assert response.status_code == 200, response.text
    return dict(response.json())


# --- 1 / 5. The endpoint, deletion unavailable -------------------------------------------------------


def test_new_customer_nothing_active_still_unavailable(api: TestClient) -> None:
    assert _status(api, A) == {"available": False, "eligible": False, "active_bookings": 0,
                               "blocked_by": ["not_available"]}


def test_shipped_code_never_offers_deletion() -> None:
    assert account_deletion.DELETION_AVAILABLE is False


# --- 2. Active-booking count accuracy -----------------------------------------------------------------


def test_count_is_per_customer_and_excludes_only_completed(api: TestClient, pg: Database) -> None:
    a_jobs = [_book(api, A, f"pg-del-a-{n:04d}") for n in range(3)]
    b_jobs = [_book(api, B, f"pg-del-b-{n:04d}") for n in range(2)]
    a_id, b_id = _customer_id(pg, "uid-a"), _customer_id(pg, "uid-b")

    assert _status(api, A)["active_bookings"] == 3 == _sql_active(pg, a_id)
    assert _status(api, B)["active_bookings"] == 2 == _sql_active(pg, b_id)

    _set_status(pg, a_jobs[0], JobStatus.COMPLETED)
    _set_status(pg, a_jobs[1], JobStatus.QUALITY_PASSED)  # not completed yet: still active
    _set_status(pg, b_jobs[0], JobStatus.COMPLETED)
    body = _status(api, A)
    assert body["active_bookings"] == 2 == _sql_active(pg, a_id)
    assert body["blocked_by"] == ["not_available", "active_bookings"]
    assert _status(api, B)["active_bookings"] == 1 == _sql_active(pg, b_id)

    for job_id in (*a_jobs, *b_jobs):
        _set_status(pg, job_id, JobStatus.COMPLETED)
    for headers in (A, B):
        assert _status(api, headers) == {"available": False, "eligible": False, "active_bookings": 0,
                                         "blocked_by": ["not_available"]}


def test_every_status_except_completed_counts(api: TestClient, pg: Database) -> None:
    statuses = list(JobStatus)
    jobs = [_book(api, A, f"pg-del-s-{n:04d}") for n in range(len(statuses))]
    for job_id, status in zip(jobs, statuses, strict=True):
        _set_status(pg, job_id, status)
    expected = len(statuses) - len(TERMINAL_STATUSES)  # all but completed / cancelled / no_show (Cycle 2)
    assert _status(api, A)["active_bookings"] == expected == _sql_active(pg, _customer_id(pg, "uid-a"))
    with pg.session_factory() as session:  # the statuses really are stored as set
        stored = set(session.scalars(select(Job.status).where(Job.id.in_(jobs))))
    assert stored == set(statuses)


# --- 3. Read only ------------------------------------------------------------------------------------


def _row_versions(pg: Database) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table with its PostgreSQL row version (`xmin`):
    any INSERT, UPDATE or DELETE changes this."""
    tables = sorted(Base.metadata.tables)
    out: dict[str, list[tuple[Any, ...]]] = {}
    with pg.engine.connect() as connection:
        for table in tables:
            out[table] = [tuple(r) for r in connection.execute(
                text(f'SELECT xmin::text, * FROM "{table}" ORDER BY 2'))]  # noqa: S608 - fixed table names
        out["alembic_version"] = [tuple(r) for r in connection.execute(text("SELECT * FROM alembic_version"))]
    return out


def test_read_only_no_write_statement_and_no_row_changes(api: TestClient, pg: Database) -> None:
    job_id = _book(api, A, "pg-del-ro-0001")
    _set_status(pg, job_id, JobStatus.IN_PROGRESS)
    before = _row_versions(pg)

    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    event.listen(pg.engine, "before_cursor_execute", record)
    try:
        for headers in (A, B, A):
            api.get(DELETION, headers=headers)
    finally:
        event.remove(pg.engine, "before_cursor_execute", record)

    assert statements, "the requests reached the database"
    writes = [s for s in statements
              if s.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE", "TRUNCATE", "ALTER",
                                                          "DROP", "CREATE"}]
    assert writes == []
    assert _row_versions(pg) == before


def test_no_write_method_on_the_route(api: TestClient, pg: Database) -> None:
    before = _row_versions(pg)
    for method in ("post", "put", "patch", "delete"):
        response = getattr(api, method)(DELETION, headers=A)
        assert response.status_code == 405, (method, response.text)
    assert _row_versions(pg) == before
    with pg.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Customer).where(Customer.active.is_(True))) == 2


# --- 4. Authentication and authorization ----------------------------------------------------------------


def _error(response: Any, status: int) -> None:
    assert response.status_code == status, response.text


def test_authentication_and_authorization(api: TestClient, pg: Database) -> None:
    _error(api.get(DELETION), 401)
    _error(api.get(DELETION, headers=bearer("not-a-known-token")), 401)
    _error(api.get(DELETION, headers=bearer("dev-customer-account:cust-1001")), 401)  # no dev principal in prod
    _error(api.get(DELETION, headers=UNMAPPED), 401)  # verified, but no customer account
    _error(api.get(DELETION, headers=ops()), 401)  # a staff token is not a customer credential

    with pg.session_factory() as session, session.begin():  # an inactive customer
        customer = session.scalar(select(Customer).where(Customer.auth_subject == "uid-b"))
        assert customer is not None
        customer.active = False
    _error(api.get(DELETION, headers=B), 403)
    assert api.get(DELETION, headers=A).status_code == 200


def test_identity_comes_from_the_token_only(api: TestClient) -> None:
    _book(api, B, "pg-del-id-0001")
    # Customer A cannot read B's count by naming B anywhere in the request.
    for params in ({"customer_id": "uid-b"}, {"customer": "uid-b"}):
        assert api.get(DELETION, headers=A, params=params).json()["active_bookings"] == 0
    assert api.get(DELETION, headers={**A, "X-Customer-Id": "uid-b"}).json()["active_bookings"] == 0
    assert _status(api, B)["active_bookings"] == 1
