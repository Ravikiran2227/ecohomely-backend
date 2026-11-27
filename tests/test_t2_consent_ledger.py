"""T2-M1: the consent ledger (COM-CNS-001), E-131 customer consents, E-130 internal consent check (service realm),
and waitlist consent (E-31) landing in the ledger. SQLite with real transactions; synthetic data; no network
(the Google verifier is exercised with a local RSA key and an injected key resolver)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

import app.db.models  # noqa: F401
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.consent import service
from app.consent.models import ConsentRecord, ConsentSource, SubjectType
from app.consent.service_auth import (
    GoogleServiceTokenVerifier, ServiceAuthUnavailable, ServiceCredentialsInvalid,
)
from app.core.clock import get_now
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.main import create_app
from app.service_area.status_models import ServiceAreaWaitlist
from app.service_area.table import load_service_area_table, seed_service_area_table
from tests.conftest import bearer, make_settings, production_settings

CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"
NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
API = "/api/v1"
UNSERVED = "530057"
CUSTOMER = bearer("dev-customer-account:cust-1")
SERVICE = bearer("dev-service:functions-emulator")
WAITLIST = {"pincode": UNSERVED, "model": "instant",
            "consent": {"channel": "SMS", "purpose": "service_availability", "text_version": "wl-consent-v1"}}


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'consent.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        seed_service_area_table(session, load_service_area_table(CSV), actor="seed-script", now=NOW)
        session.add(Customer(id="cust-1", name="Test Customer", active=True))
        session.add(Customer(id="cust-2", name="Other Customer", active=True))
    yield db
    db.dispose()


@pytest.fixture
def clock() -> list[datetime]:
    return [NOW]


def client_for(database: Database, clock: list[datetime], **settings: object) -> TestClient:
    app = create_app(make_settings(**settings), database=database, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: clock[0]
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def api(database: Database, clock: list[datetime]) -> Iterator[TestClient]:
    with client_for(database, clock, internal_service_auth_provider="dev") as client:
        yield client


def ledger(database: Database) -> list[ConsentRecord]:
    with database.session_factory() as session:
        return list(session.scalars(select(ConsentRecord).order_by(ConsentRecord.id)))


def key(n: int) -> dict[str, str]:
    return {"Idempotency-Key": f"00000000-0000-4000-8000-{n:012d}"}


def check(api: TestClient, headers: dict[str, str] = SERVICE, **body: Any) -> Any:
    return api.post(f"{API}/internal/consent/check", json=body, headers=headers)


# --- E-131 ----------------------------------------------------------------------------------------------------------


def test_e131_put_records_and_get_lists_the_current_consent(api: TestClient, database: Database,
                                                            clock: list[datetime]) -> None:
    assert api.get(f"{API}/customer/consents", headers=CUSTOMER).json() == {"items": []}
    body = {"opt_in": True, "purpose": "marketing", "text_version": "mk-v1"}
    first = api.put(f"{API}/customer/consents/push", json=body, headers=CUSTOMER)
    assert first.status_code == 200
    assert first.json() == {"channel": "push", "purpose": "marketing", "opt_in": True, "text_version": "mk-v1",
                            "source": "app", "recorded_at": NOW.isoformat()}
    clock[0] = NOW + timedelta(minutes=1)
    again = api.put(f"{API}/customer/consents/push", json=body, headers=CUSTOMER)
    assert again.json() == first.json() and len(ledger(database)) == 1  # repeating it appends nothing
    clock[0] = NOW + timedelta(minutes=2)
    out = api.put(f"{API}/customer/consents/push", json={**body, "opt_in": False}, headers=CUSTOMER)
    assert out.json()["opt_in"] is False  # one-tap opt-out: a new row, the old one untouched
    rows = ledger(database)
    assert [r.opt_in for r in rows] == [True, False] and rows[0].recorded_by == "customer:cust-1"
    listed = api.get(f"{API}/customer/consents", headers=CUSTOMER).json()["items"]
    assert len(listed) == 1 and listed[0]["opt_in"] is False
    assert api.get(f"{API}/customer/consents", headers=bearer("dev-customer-account:cust-2")).json() == {"items": []}


def test_e131_refuses_unknown_values_and_other_realms(api: TestClient, database: Database) -> None:
    good = {"opt_in": True, "purpose": "marketing", "text_version": "v1"}
    assert api.put(f"{API}/customer/consents/pigeon", json=good, headers=CUSTOMER).status_code == 422
    assert api.put(f"{API}/customer/consents/sms", json={**good, "purpose": "anything"},
                   headers=CUSTOMER).status_code == 422
    assert api.put(f"{API}/customer/consents/sms", json={**good, "extra": 1}, headers=CUSTOMER).status_code == 422
    assert api.put(f"{API}/customer/consents/sms", json={**good, "text_version": ""}, headers=CUSTOMER).status_code == 422
    assert api.put(f"{API}/customer/consents/sms", json=good).status_code == 401
    assert api.put(f"{API}/customer/consents/sms", json=good, headers=SERVICE).status_code == 401
    assert ledger(database) == []


# --- E-31 waitlist -> ledger ----------------------------------------------------------------------------------------


def test_waitlist_consent_lands_in_the_ledger_once(api: TestClient, database: Database) -> None:
    created = api.post(f"{API}/customer/waitlist", json=WAITLIST, headers={**CUSTOMER, **key(1)})
    assert created.status_code == 201
    assert api.post(f"{API}/customer/waitlist", json=WAITLIST, headers={**CUSTOMER, **key(1)}).status_code == 200
    duplicate = api.post(f"{API}/customer/waitlist", json=WAITLIST, headers={**CUSTOMER, **key(2)})
    assert duplicate.status_code == 409  # already waitlisted: rolled back, no second ledger row
    rows = ledger(database)
    assert len(rows) == 1
    row = rows[0]
    assert (row.subject_type, row.subject_id, row.channel, row.purpose, row.opt_in, row.text_version, row.source) == (
        "customer", "cust-1", "sms", "service_availability", True, "wl-consent-v1", "waitlist")
    assert row.source_ref == f"waitlist:{created.json()['waitlist_id']}"
    assert check(api, subject_id="cust-1", channel="sms", purpose="service_availability").json() == {"allowed": True}


def test_a_failed_ledger_insert_fails_the_waitlist_insert(database: Database) -> None:
    with database.session_factory() as session:
        session.add(ServiceAreaWaitlist(pincode=UNSERVED, product="instant", customer_id="cust-1",
                                        consent_channel="sms", consent_purpose="p", consent_text_version="v",
                                        created_at=NOW))
        with database.engine.begin() as connection:  # make the ledger insert fail: drop the table
            ConsentRecord.__table__.drop(connection)
        with pytest.raises(Exception):  # noqa: B017 - any database error
            session.commit()
        session.rollback()
    with database.session_factory() as session:
        assert list(session.scalars(select(ServiceAreaWaitlist))) == []


# --- E-130 ----------------------------------------------------------------------------------------------------------


def test_e130_answers_from_the_ledger_and_fails_closed(api: TestClient, database: Database) -> None:
    with database.session_factory() as session, session.begin():
        for opt_in in (True, False, True):
            service.record(session, subject_type=SubjectType.CUSTOMER, subject_id="cust-1", channel="push",
                           purpose="marketing", opt_in=opt_in, text_version=f"v{int(opt_in)}",
                           source=ConsentSource.APP, recorded_by="customer:cust-1", now=NOW)
        service.record(session, subject_type=SubjectType.CUSTOMER, subject_id="cust-2", channel="sms",
                       purpose="marketing", opt_in=False, text_version="v1", source=ConsentSource.APP,
                       recorded_by="customer:cust-2", now=NOW)
        service.record(session, subject_type=SubjectType.WORKER, subject_id="w-1001", channel="push",
                       purpose="service_feedback", opt_in=True, text_version="v1", source=ConsentSource.STAFF,
                       recorded_by="stf-1", now=NOW)
    assert check(api, subject_id="cust-1", channel="push", purpose="marketing").json() == {"allowed": True}
    assert check(api, subject_id="cust-1", channel="PUSH", purpose="Marketing").json() == {"allowed": True}
    assert check(api, subject_id="cust-1", channel="sms", purpose="marketing").json() == {"allowed": False}
    assert check(api, subject_id="cust-2", channel="sms", purpose="marketing").json() == {"allowed": False}  # opt-out
    assert check(api, subject_id="nobody", channel="push", purpose="marketing").json() == {"allowed": False}
    assert check(api, subject_id="cust-1", channel="push", purpose="unknown").json() == {"allowed": False}
    assert check(api, subject_id="cust-1", channel="fax", purpose="marketing").json() == {"allowed": False}
    assert check(api, subject_id="w-1001", subject_type="worker", channel="push",
                 purpose="service_feedback").json() == {"allowed": True}
    assert check(api, subject_id="w-1001", channel="push", purpose="service_feedback").json() == {"allowed": False}
    assert check(api, subject_id="", channel="push", purpose="marketing").status_code == 422
    assert check(api, subject_id="cust-1", channel="push", purpose="marketing", extra=1).status_code == 422


def test_e130_needs_a_service_token(api: TestClient) -> None:
    body = {"subject_id": "cust-1", "channel": "push", "purpose": "marketing"}
    assert api.post(f"{API}/internal/consent/check", json=body).status_code == 401
    assert check(api, headers=CUSTOMER, **body).status_code == 401  # a customer token is not a service token
    assert check(api, headers=bearer("dev:w-1001:vendor_worker"), **body).status_code == 401
    assert check(api, headers=bearer("dev-service:bad name"), **body).status_code == 401


def test_e130_is_not_mounted_without_a_service_realm(database: Database, clock: list[datetime]) -> None:
    with client_for(database, clock) as client:
        body = {"subject_id": "cust-1", "channel": "push", "purpose": "marketing"}
        assert client.post(f"{API}/internal/consent/check", json=body, headers=SERVICE).status_code == 404
        assert client.get(f"{API}/customer/consents", headers=CUSTOMER).status_code == 200  # E-131 still there


def test_is_allowed_fails_closed_on_any_error(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("database down")

    monkeypatch.setattr(service, "latest", broken)
    with database.session_factory() as session:
        assert service.is_allowed(session, SubjectType.CUSTOMER, "cust-1", "push", "marketing") is False


# --- Settings and the Google service verifier ------------------------------------------------------------------------


def test_settings_refuse_an_incomplete_or_unsafe_service_realm() -> None:
    with pytest.raises(ValidationError, match="INTERNAL_SERVICE_AUTH_PROVIDER=dev is refused"):
        production_settings(internal_service_auth_provider="dev")
    with pytest.raises(ValidationError, match="INTERNAL_SERVICE_AUDIENCE and INTERNAL_SERVICE_ALLOWED_EMAILS"):
        make_settings(internal_service_auth_provider="google", internal_service_audience="https://api.test")
    with pytest.raises(ValidationError, match="INTERNAL_SERVICE_AUDIENCE and INTERNAL_SERVICE_ALLOWED_EMAILS"):
        make_settings(internal_service_auth_provider="google", internal_service_allowed_emails="fn@test.invalid")
    ok = production_settings(internal_service_auth_provider="google", internal_service_audience="https://api.test",
                             internal_service_allowed_emails="fn@test.invalid")
    assert ok.internal_service_auth_provider == "google"
    assert make_settings().internal_service_auth_provider == "none"


_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
AUD = "https://api.test.invalid"
EMAIL = "functions@test-project.iam.gserviceaccount.invalid"


def google_token(*, key: Any = _KEY, kid: str = "k1", alg: str = "RS256", **overrides: Any) -> str:
    now = int(datetime.now(UTC).timestamp())
    claims = {"iss": "https://accounts.google.com", "aud": AUD, "iat": now, "exp": now + 600, "email": EMAIL,
              "email_verified": True, "sub": "123"}
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


def google_verifier() -> GoogleServiceTokenVerifier:
    def resolve(token: str) -> Any:
        kid = jwt.get_unverified_header(token).get("kid")
        if kid == "down":
            raise ServiceAuthUnavailable
        if kid != "k1":
            raise ServiceCredentialsInvalid
        return _KEY.public_key()

    return GoogleServiceTokenVerifier(AUD, frozenset({EMAIL.upper()}), key_resolver=resolve)


def test_google_service_token_verification() -> None:
    v = google_verifier()
    assert v.verify(google_token()).name == EMAIL
    assert v.verify(google_token(iss="accounts.google.com")).name == EMAIL
    refused = [
        google_token(key=_OTHER), google_token(kid="other"), google_token(aud="https://elsewhere"),
        google_token(iss="https://evil.example"), google_token(email="other@test.invalid"),
        google_token(email_verified=False), google_token(email_verified=None), google_token(email=None),
        google_token(exp=int(datetime.now(UTC).timestamp()) - 3600), "not-a-jwt",
        jwt.encode({"aud": AUD}, "secret-for-test", algorithm="HS256", headers={"kid": "k1"}),
    ]
    for token in refused:
        with pytest.raises(ServiceCredentialsInvalid):
            v.verify(token)
    with pytest.raises(ServiceAuthUnavailable):
        v.verify(google_token(kid="down"))
    with pytest.raises(ValueError):
        GoogleServiceTokenVerifier(" ", frozenset({EMAIL}))
    with pytest.raises(ValueError):
        GoogleServiceTokenVerifier(AUD, frozenset({" "}))


def test_e130_with_the_google_realm(database: Database, clock: list[datetime]) -> None:
    app = create_app(make_settings(internal_service_auth_provider="google", internal_service_audience=AUD,
                                   internal_service_allowed_emails=EMAIL), database=database,
                     auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    app.state.internal_service_verifier = google_verifier()
    body = {"subject_id": "cust-1", "channel": "push", "purpose": "marketing"}
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post(f"{API}/internal/consent/check", json=body,
                           headers=bearer(google_token())).json() == {"allowed": False}
        assert client.post(f"{API}/internal/consent/check", json=body, headers=SERVICE).status_code == 401
        assert client.post(f"{API}/internal/consent/check", json=body,
                           headers=bearer(google_token(kid="down"))).status_code == 503
