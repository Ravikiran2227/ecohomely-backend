"""Module 55E-2: customer identity mapping and `POST /api/v1/customer/session`.

The verified identity comes from the Module 55E-1 seam (a fake provider
here — no Firebase); the Firebase UID is authoritative, the phone never
links an account, and a new account needs a name."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.clock import get_now
from app.customers import session_service
from app.customers.identity import VerifiedCustomerIdentity
from app.customers.models import Customer
from app.db.session import Database
from app.main import create_app
from tests.conftest import FakeCustomerIdentityProvider, bearer, production_settings
from tests.evidence_fakes import InMemoryEvidenceStorage
from tests.production_auth import FakeWorkerIdentityProvider, create_production_app, verifier
from tests.test_customer_booking_api import BODY, NOW

SESSION = "/api/v1/customer/session"
JOBS = "/api/v1/customer/jobs"
PHONE_A, PHONE_B = "+919876500001", "+919876500002"
TOKENS = {
    "token-uid-a": VerifiedCustomerIdentity(provider="firebase", subject="uid-a", phone_number=PHONE_A),
    # The same Firebase user after their phone number changed in Firebase.
    "token-uid-a-new-phone": VerifiedCustomerIdentity(provider="firebase", subject="uid-a", phone_number=PHONE_B),
    "token-uid-b": VerifiedCustomerIdentity(provider="firebase", subject="uid-b", phone_number=PHONE_B),
    # A different Firebase user holding A's (recycled) phone number.
    "token-uid-c-phone-a": VerifiedCustomerIdentity(provider="firebase", subject="uid-c", phone_number=PHONE_A),
    # R1 identity: custom-token sessions (the phone is the verified `eh_phone`).
    "custom-uid-d": VerifiedCustomerIdentity(provider="firebase", subject="uid-d", phone_number="+919876500004",
                                             method="custom"),
    "custom-uid-e-phone-a": VerifiedCustomerIdentity(provider="firebase", subject="uid-e", phone_number=PHONE_A,
                                                     method="custom"),
}
FORBIDDEN_IN_RESPONSE = ("token-", "uid-", "auth_subject", "auth_provider", "firebase", "sub", "iss", "aud",
                         "created_at", "updated_at", "active")


def _production_settings() -> Any:
    return production_settings()


@pytest.fixture
def fake() -> FakeCustomerIdentityProvider:
    return FakeCustomerIdentityProvider(dict(TOKENS))


@pytest.fixture
def client(fake: FakeCustomerIdentityProvider, seeded_database: Database) -> Iterator[TestClient]:
    app = create_production_app(seeded_database, customer_identity_provider=fake)
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _session(client: TestClient, token: str = "token-uid-a", body: Any = None) -> Any:
    kwargs: dict[str, Any] = {} if body is None else {"json": body}
    return client.post(SESSION, headers=bearer(token), **kwargs)


def _customers(db: Database) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        return sorted((c.id, c.name, c.active, c.auth_provider, c.auth_subject, c.phone_e164)
                      for c in session.scalars(select(Customer)))


def _by_subject(db: Database, subject: str) -> Customer:
    with db.session_factory() as session:
        customer = session_service.find_by_auth_identity(session, "firebase", subject)
        assert customer is not None
        session.expunge(customer)
        return customer


def _count(db: Database) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(Customer)) or 0


# --- 1. schema --------------------------------------------------------------------------------------------


def test_the_customer_model_has_the_identity_fields(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session:
        columns = {c.name: c for c in Customer.__table__.columns}
        assert {"auth_provider", "auth_subject", "phone_e164"} <= set(columns)
        assert all(columns[n].nullable for n in ("auth_provider", "auth_subject", "phone_e164"))
        assert session.get(Customer, "cust-1001") is not None


# --- 2-3. Case B: new UID, unused phone ------------------------------------------------------------------------


def test_a_new_uid_creates_one_customer_from_the_verified_identity(client: TestClient,
                                                                    seeded_database: Database) -> None:
    before = _count(seeded_database)
    response = _session(client, body={"name": "  Asha Rao  "})

    assert response.status_code == 201, response.text
    body = response.json()
    customer = _by_subject(seeded_database, "uid-a")
    assert (customer.auth_provider, customer.auth_subject, customer.phone_e164, customer.name, customer.active) == (
        "firebase", "uid-a", PHONE_A, "Asha Rao", True)
    assert customer.id.startswith("cust-") and customer.id != "uid-a"
    assert body == {"customer": {"id": customer.id, "name": "Asha Rao", "phone_e164": PHONE_A}}
    assert _count(seeded_database) == before + 1


# --- 4-7. Cases A and D: existing UID ---------------------------------------------------------------------------


def test_an_existing_uid_returns_the_same_customer_without_writing(client: TestClient,
                                                                   seeded_database: Database) -> None:
    created = _session(client, body={"name": "Asha Rao"}).json()
    snapshot = _customers(seeded_database)

    for body in (None, {}, {"name": "Someone Else"}):
        again = _session(client, body=body)
        assert again.status_code == 200, again.text
        assert again.json() == created  # same id; the name is NOT overwritten
    assert _customers(seeded_database) == snapshot  # no duplicate, no write


def test_an_existing_uid_with_a_changed_phone_keeps_its_account_and_stored_phone(client: TestClient,
                                                                                  seeded_database: Database) -> None:
    """Case D: the UID is authoritative. The new phone neither re-links nor
    creates anything, and the stored phone is not changed automatically."""
    created = _session(client, body={"name": "Asha Rao"}).json()
    snapshot = _customers(seeded_database)

    response = _session(client, "token-uid-a-new-phone", body={"name": "Asha Rao"})

    assert response.status_code == 200
    assert response.json() == created
    assert response.json()["customer"]["phone_e164"] == PHONE_A
    assert _customers(seeded_database) == snapshot


# --- 8-9. Case C: new UID, phone already used --------------------------------------------------------------------


def test_a_new_uid_with_a_phone_in_use_is_409_and_links_nothing(client: TestClient,
                                                                seeded_database: Database) -> None:
    _session(client, body={"name": "Asha Rao"})
    snapshot = _customers(seeded_database)

    response = _session(client, "token-uid-c-phone-a", body={"name": "New Owner Of The Number"})

    assert response.status_code == 409, response.text
    assert response.json()["error"] == {
        "code": "conflict", "message": "This phone number is already registered to another customer account.",
        "details": {"reason": "phone_in_use"}}
    assert _customers(seeded_database) == snapshot  # the existing customer is untouched; no new one
    # And the new UID still resolves to nobody on the customer routes.
    assert client.get(JOBS, headers=bearer("token-uid-c-phone-a")).status_code == 401


# --- R1 identity: a custom-token identity bootstraps exactly like a phone identity ----------------------------------


def test_a_custom_token_identity_creates_its_customer_like_a_phone_identity(client: TestClient,
                                                                             seeded_database: Database) -> None:
    response = _session(client, "custom-uid-d", body={"name": "Divya Nair"})
    assert response.status_code == 201, response.text
    customer = _by_subject(seeded_database, "uid-d")
    # `auth_provider` stays `firebase` (the issuer), so uid mappings are unchanged.
    assert (customer.auth_provider, customer.auth_subject, customer.phone_e164) == (
        "firebase", "uid-d", "+919876500004")
    again = _session(client, "custom-uid-d")
    assert again.status_code == 200 and again.json() == response.json()
    assert client.get(JOBS, headers=bearer("custom-uid-d")).status_code == 200


def test_a_custom_token_eh_phone_in_use_is_409_phone_in_use(client: TestClient, seeded_database: Database) -> None:
    _session(client, body={"name": "Asha Rao"})  # uid-a holds PHONE_A
    snapshot = _customers(seeded_database)
    response = _session(client, "custom-uid-e-phone-a", body={"name": "Someone"})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"] == {"reason": "phone_in_use"}
    assert _customers(seeded_database) == snapshot


def test_a_phone_held_by_a_pre_existing_customer_is_never_claimed(client: TestClient,
                                                                  seeded_database: Database) -> None:
    """No automatic phone linking, even onto a customer without any UID."""
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-ops-entered", name="Pre-entered", active=True, phone_e164=PHONE_A))
    response = _session(client, body={"name": "Asha Rao"})
    assert response.status_code == 409
    with seeded_database.session_factory() as session:
        row = session.get(Customer, "cust-ops-entered")
        assert row is not None and (row.auth_provider, row.auth_subject) == (None, None)


# --- 10-15. request contract ----------------------------------------------------------------------------------


@pytest.mark.parametrize("body", [None, {}, {"name": None}])
def test_a_new_customer_needs_a_name(client: TestClient, seeded_database: Database, body: Any) -> None:
    before = _customers(seeded_database)
    response = _session(client, body=body)
    assert response.status_code == 422, response.text
    details = response.json()["error"]["details"]
    assert (details[0]["loc"], details[0]["type"]) == (["body", "name"], "name_required")
    assert _customers(seeded_database) == before


@pytest.mark.parametrize("name", ["", "   ", "x" * 201])
def test_an_invalid_name_is_422(client: TestClient, seeded_database: Database, name: str) -> None:
    before = _customers(seeded_database)
    assert _session(client, body={"name": name}).status_code == 422
    assert _customers(seeded_database) == before


@pytest.mark.parametrize("field, value", [
    ("customer_id", "cust-1001"), ("auth_subject", "uid-z"), ("auth_provider", "firebase"),
    ("phone_e164", "+919999999999"), ("phone", "+919999999999"), ("role", "admin"), ("active", True),
    ("id", "cust-1001"), ("unknown", 1),
])
def test_server_owned_and_unknown_fields_are_rejected(client: TestClient, seeded_database: Database,
                                                      field: str, value: Any) -> None:
    before = _customers(seeded_database)
    response = _session(client, body={"name": "Asha Rao", field: value})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"][0]["loc"] == ["body", field]
    assert _customers(seeded_database) == before


# --- 16-17. Case E / F / G -------------------------------------------------------------------------------------


def test_an_inactive_mapped_customer_is_403_and_not_reactivated(client: TestClient,
                                                                seeded_database: Database) -> None:
    created_id = _session(client, body={"name": "Asha Rao"}).json()["customer"]["id"]
    with seeded_database.session_factory() as session, session.begin():
        session.get(Customer, created_id).active = False  # type: ignore[union-attr]

    response = _session(client, body={"name": "Asha Rao"})

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "This customer account is inactive."  # the Module 54 contract
    assert client.get(JOBS, headers=bearer("token-uid-a")).status_code == 403
    assert _by_subject(seeded_database, "uid-a").active is False


@pytest.mark.parametrize("headers", [{}, bearer("not-a-known-token"), {"Authorization": "Basic abc"}])
def test_no_or_invalid_identity_is_the_module_55e1_401(client: TestClient, seeded_database: Database,
                                                       fake: FakeCustomerIdentityProvider,
                                                       headers: dict[str, str]) -> None:
    before = _customers(seeded_database)
    response = client.post(SESSION, headers=headers, json={"name": "Asha Rao"})
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert _customers(seeded_database) == before


# --- 18-19, 27. dev customers and dev mode -----------------------------------------------------------------------


def test_dev_customers_are_untouched_by_firebase_sessions(client: TestClient, seeded_database: Database) -> None:
    def dev_rows() -> list[tuple[Any, ...]]:
        return [row for row in _customers(seeded_database) if row[0] in ("cust-1001", "cust-1002")]

    assert dev_rows() == [("cust-1001", "Test Customer", True, None, None, None),
                          ("cust-1002", "Inactive Test Customer", False, None, None, None)]
    _session(client, body={"name": "Asha Rao"})
    _session(client, "token-uid-b", body={"name": "Bala"})
    assert dev_rows() == [("cust-1001", "Test Customer", True, None, None, None),
                          ("cust-1002", "Inactive Test Customer", False, None, None, None)]


@pytest.mark.parametrize(("token", "status"), [
    ("dev-customer-account:cust-1001", 200), ("dev-customer-account:cust-1002", 403),
    ("dev-customer-account:cust-9999", 401), ("dev:w-1001:vendor_worker", 403), ("dev-operations:ops-1", 403),
])
def test_dev_mode_session_resolves_the_dev_account_and_never_creates(api: TestClient, seeded_database: Database,
                                                                     token: str, status: int) -> None:
    before = _customers(seeded_database)
    response = api.post(SESSION, headers=bearer(token), json={"name": "Ignored"})
    assert response.status_code == status, response.text
    if status == 200:
        assert response.json() == {"customer": {"id": "cust-1001", "name": "Test Customer", "phone_e164": None}}
    assert _customers(seeded_database) == before


def test_dev_customer_routes_still_work(api: TestClient) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    token = bearer("dev-customer-account:cust-1001")
    created = api.post(JOBS, headers={**token, "Idempotency-Key": "m55e2-dev-0001"}, json=BODY)
    assert created.status_code == 201, created.text
    assert api.get(f"{JOBS}/{created.json()['id']}", headers=token).status_code == 200
    assert api.get(f"/api/v1/dev/customer/jobs/{created.json()['id']}", headers=token).status_code == 200


# --- 20-23. races, uniqueness, rollback --------------------------------------------------------------------------


def _race(monkeypatch: pytest.MonkeyPatch, competitor: Any) -> None:
    """Runs `competitor` (committed in its own session) after this request's
    checks and before its insert — both requests saw no account."""
    original = session_service._phone_in_use
    pending = [competitor]

    def racing(db: Any, phone: str) -> bool:
        result = original(db, phone)
        if pending:
            pending.pop()()
        return result

    monkeypatch.setattr(session_service, "_phone_in_use", racing)


def _competing_bootstrap(db: Database, token: str, name: str) -> Any:
    def run() -> None:
        with db.session_factory() as session, session.begin():
            session_service.bootstrap_session(session, TOKENS[token], name)
    return run


def test_a_concurrent_first_session_for_the_same_uid_is_idempotent(client: TestClient, seeded_database: Database,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    _race(monkeypatch, _competing_bootstrap(seeded_database, "token-uid-a", "Winner Name"))
    before = _count(seeded_database)

    response = _session(client, body={"name": "Loser Name"})

    assert response.status_code == 200, response.text  # the loser returns the winner's account
    winner = _by_subject(seeded_database, "uid-a")
    assert response.json()["customer"] == {"id": winner.id, "name": "Winner Name", "phone_e164": PHONE_A}
    assert _count(seeded_database) == before + 1


def test_a_concurrent_first_session_with_the_same_phone_is_409(client: TestClient, seeded_database: Database,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    _race(monkeypatch, _competing_bootstrap(seeded_database, "token-uid-a", "First"))
    before = _count(seeded_database)

    response = _session(client, "token-uid-c-phone-a", body={"name": "Second"})

    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"] == {"reason": "phone_in_use"}
    assert _count(seeded_database) == before + 1
    with seeded_database.session_factory() as session:
        assert session_service.find_by_auth_identity(session, "firebase", "uid-c") is None


@pytest.mark.parametrize("duplicate", [
    {"auth_provider": "firebase", "auth_subject": "uid-a", "phone_e164": "+919000000001"},
    {"auth_provider": "firebase", "auth_subject": "uid-other", "phone_e164": PHONE_A},
])
def test_the_database_enforces_identity_and_phone_uniqueness(seeded_database: Database,
                                                             duplicate: dict[str, str]) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-one", name="One", active=True, auth_provider="firebase",
                             auth_subject="uid-a", phone_e164=PHONE_A))
    with pytest.raises(IntegrityError), seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-two", name="Two", active=True, **duplicate))


@pytest.mark.parametrize("fields", [
    {"auth_provider": "firebase"},                         # provider without subject
    {"auth_subject": "uid-x"},                             # subject without provider
    {"auth_provider": "password", "auth_subject": "x"},    # unknown provider
])
def test_the_database_rejects_incomplete_or_unknown_identities(seeded_database: Database,
                                                               fields: dict[str, str]) -> None:
    with pytest.raises(IntegrityError), seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-bad", name="Bad", active=True, **fields))


def test_many_dev_customers_without_identity_can_coexist(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add_all([Customer(id=f"cust-dev-{n}", name="Dev", active=True) for n in range(3)])
    assert _count(seeded_database) >= 5


def test_a_genuine_integrity_failure_is_not_swallowed(client: TestClient, seeded_database: Database,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """Not an identity race (here: an id collision) → 500, nothing written."""
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-" + "0" * 32, name="Existing", active=True))
    monkeypatch.setattr(session_service, "uuid4", lambda: SimpleNamespace(hex="0" * 32))
    before = _customers(seeded_database)

    response = _session(client, body={"name": "Asha Rao"})

    assert response.status_code == 500
    assert "IntegrityError" not in response.text and "UNIQUE" not in response.text
    assert _customers(seeded_database) == before


# A failure AFTER the insert rolling the whole request back is asserted on real
# PostgreSQL (`test_customer_session_postgres.py`): pysqlite starts no
# transaction before a write, so a SAVEPOINT opened after only reads becomes
# the outermost transaction and its RELEASE commits — SQLite cannot model it.


# --- 24-26. response, leakage, production routes ---------------------------------------------------------------


def test_the_response_has_only_the_approved_public_fields(client: TestClient, seeded_database: Database) -> None:
    response = _session(client, body={"name": "Asha Rao"})
    assert set(response.json()) == {"customer"}
    assert set(response.json()["customer"]) == {"id", "name", "phone_e164"}
    for text in FORBIDDEN_IN_RESPONSE:
        assert text not in response.text, text
    with seeded_database.session_factory() as session:
        stored = [str(v) for v in session.execute(select(Customer.__table__)).all()]
    assert not any("token-uid-a" in row for row in stored)  # the raw token is never persisted


def test_a_mapped_customer_uses_the_existing_customer_api_and_ownership(client: TestClient,
                                                                        seeded_database: Database) -> None:
    a_id = _session(client, body={"name": "Asha Rao"}).json()["customer"]["id"]
    _session(client, "token-uid-b", body={"name": "Bala"})
    a = bearer("token-uid-a")

    assert client.get("/api/v1/customer/catalog", headers=a).status_code == 200
    created = client.post(JOBS, headers={**a, "Idempotency-Key": "m55e2-fb-0001"}, json=BODY)
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    with seeded_database.session_factory() as session:
        from app.jobs.models import Job
        assert session.get(Job, job_id).customer_id == a_id  # type: ignore[union-attr]
    assert [b["id"] for b in client.get(JOBS, headers=a).json()["items"]] == [job_id]

    b = bearer("token-uid-b")
    assert client.get(JOBS, headers=b).json()["items"] == []
    assert client.get(f"{JOBS}/{job_id}", headers=b).status_code == 403  # the existing ownership rule
    assert client.get(f"{JOBS}/{job_id}/timeline", headers=b).status_code == 403
    assert client.get(f"{JOBS}/job-unknown", headers=a).status_code == 404


def test_an_unmapped_uid_cannot_use_the_customer_api_until_its_session(client: TestClient) -> None:
    token = bearer("token-uid-b")
    assert client.get(JOBS, headers=token).status_code == 401
    assert _session(client, "token-uid-b", body={"name": "Bala"}).status_code == 201
    assert client.get(JOBS, headers=token).status_code == 200


def test_the_session_route_exists_in_production_firebase_mode_only_beside_the_customer_api() -> None:
    from tests.conftest import StubDatabase
    # The real (default) Firebase customer provider; the other production doubles injected.
    production = create_app(_production_settings(), database=StubDatabase(),
                            worker_identity_provider=FakeWorkerIdentityProvider({}), staff_verifier=verifier(),
                            evidence_storage=InMemoryEvidenceStorage(is_real=True))
    paths = set(production.openapi()["paths"])
    assert SESSION in paths
    assert not {p for p in paths if p.startswith("/api/v1/dev/")}
