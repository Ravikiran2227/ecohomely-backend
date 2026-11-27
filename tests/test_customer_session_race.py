"""Phase 1 regression: a burst of first sessions for ONE Firebase UID must
never answer `phone_in_use` (409) to that UID itself.

Found by `test_customer_session_postgres.py::
test_a_burst_of_first_sessions_for_one_uid_creates_one_customer`, which
failed intermittently (a 409 among the expected 200s). The race, forced here
deterministically:

    B: no account mapped to uid-1 yet            (A has not committed)
    A: maps uid-1, inserts, commits -> 201
    B: the phone is now held ... by uid-1's own account -> 409 phone_in_use

By the module's own rule (`app/customers/session_service.py`), the same UID
winning a race is idempotent: B must get that account (200), exactly as when
the race is lost on the unique index instead. A DIFFERENT UID holding the
phone is still `PhoneInUse` (checked below, unchanged).

Runs on file-backed SQLite; also on PostgreSQL when
`ECOHOMELY_TEST_POSTGRES_URL` points at a DISPOSABLE database.
"""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.customers import session_service
from app.customers.identity import VerifiedCustomerIdentity
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database
from tests.conftest import FakeCustomerIdentityProvider, bearer
from tests.production_auth import create_production_app
from tests.disposable_db import assert_disposable, disposable_postgres_url

# Set only to a provably disposable database (`tests/disposable_db.py`).
PG_URL = disposable_postgres_url()
SESSION = "/api/v1/customer/session"
PHONE = "+919876500001"
WAIT = 20.0

TOKENS: dict[str, object] = {
    "token-1": VerifiedCustomerIdentity(provider="firebase", subject="uid-1", phone_number=PHONE),
    "token-2": VerifiedCustomerIdentity(provider="firebase", subject="uid-2", phone_number=PHONE),
}


@pytest.fixture(params=["sqlite", "postgres"])
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        db = Database(PG_URL)
    else:
        db = Database(f"sqlite:///{tmp_path / 'race.db'}")
    assert_disposable(db.engine)
    Base.metadata.drop_all(db.engine)
    Base.metadata.create_all(db.engine)
    yield db
    assert_disposable(db.engine)
    Base.metadata.drop_all(db.engine)
    db.dispose()


@pytest.fixture
def api(database: Database) -> Iterator[TestClient]:
    app = create_production_app(database,
                                customer_identity_provider=FakeCustomerIdentityProvider(dict(TOKENS)))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _session(api: TestClient, token: str, name: str) -> Any:
    return api.post(SESSION, headers=bearer(token), json={"name": name})


def _race(api: TestClient, monkeypatch: pytest.MonkeyPatch, first: str, second: str) -> tuple[Any, Any]:
    """`first` (B) is paused after finding no mapped account and before its
    phone check; `second` (A) then runs to completion; then B resumes."""
    paused, resume = Event(), Event()
    original, calls = session_service._phone_in_use, []

    def phone_in_use(db: Any, phone: str) -> bool:
        if not calls:  # B's check: wait until A has committed its account
            calls.append(True)
            paused.set()
            assert resume.wait(WAIT), "never resumed"
        return original(db, phone)

    monkeypatch.setattr(session_service, "_phone_in_use", phone_in_use)
    with ThreadPoolExecutor(max_workers=1) as pool:
        b = pool.submit(_session, api, first, "Second tap")
        assert paused.wait(WAIT), "B never reached its phone check"
        a = _session(api, second, "First tap")
        resume.set()
        return a, b.result(WAIT)


def _firebase_customers(database: Database) -> list[tuple[Any, ...]]:
    with database.session_factory() as session:
        return [(c.id, c.auth_subject, c.phone_e164) for c in
                session.scalars(select(Customer).where(Customer.auth_provider == "firebase"))]


def test_the_same_uid_that_won_meanwhile_gets_its_account(database: Database, api: TestClient,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = _race(api, monkeypatch, first="token-1", second="token-1")
    assert a.status_code == 201, a.text
    assert b.status_code == 200, b.text  # was 409 phone_in_use
    assert b.json()["customer"]["id"] == a.json()["customer"]["id"]
    assert b.json()["customer"]["name"] == "First tap"  # the stored account; B's name is not applied
    assert len(_firebase_customers(database)) == 1


def test_a_different_uid_that_took_the_phone_meanwhile_is_still_phone_in_use(
        database: Database, api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = _race(api, monkeypatch, first="token-2", second="token-1")
    assert a.status_code == 201, a.text
    assert b.status_code == 409, b.text
    assert b.json()["error"]["details"] == {"reason": "phone_in_use"}
    assert [row[1] for row in _firebase_customers(database)] == ["uid-1"]
