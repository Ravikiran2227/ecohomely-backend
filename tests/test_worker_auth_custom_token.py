"""R1 identity (00_PROJECT_DOCUMENTATION/R1_IDENTITY_DESIGN.md §7.3, NEW /
RECONSTRUCTED): the custom-token sign-in on the WORKER side.

The REAL `FirebaseWorkerIdentityProvider` (the real Firebase Admin SDK
verification, as `test_customer_auth_firebase.py`: tokens signed with a
local RSA key, only Google's certificate download replaced) — no live
Firebase, no credentials:

- a partner custom token (`eh_role == "partner"`) is accepted by the worker
  provider; a customer custom token is refused by it, and a partner custom
  token is refused by the customer provider (R-2: the role check is in the
  verifier, not in routes);
- through a production-configured app: an unlinked UID is still 403
  `worker_not_linked`; after Operations links the UID, `/worker/me` answers;
  a customer custom token never reaches the worker routes (401);
- the applicant KYC document route (a bank detail change) is
  revocation-checked (O-5).
"""

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import google.oauth2.id_token
import pytest
from fastapi.testclient import TestClient
from google.auth import crypt, jwt

from app.auth.firebase_customer_provider import EMULATOR_HOST_ENV_VAR, FirebaseCustomerIdentityProvider
from app.auth.worker_identity import FirebaseWorkerIdentityProvider, VerifiedWorkerIdentity, WorkerCredentialsInvalid
from app.customers.identity import CustomerCredentialsInvalid
from app.db.base import Base
from app.db.session import Database
from app.dev.seed import seed
from tests.conftest import bearer
from tests.production_auth import FakeWorkerIdentityProvider, create_production_app, ops, seed_staff
from tests.test_customer_auth_firebase import KID, PUBLIC_KEY, SIGNING_KEY

PROJECT = "ecohomely-r1-worker-test"
PARTNER_UID = "partner-uid-0001"
CUSTOMER_UID = "customer-uid-0001"
PHONE = "+919876502222"
API = "/api/v1"


def _custom_token(uid: str, role: str, **overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": f"https://securetoken.google.com/{PROJECT}", "aud": PROJECT, "auth_time": now - 60,
        "user_id": uid, "sub": uid, "iat": now - 60, "exp": now + 3600,
        "firebase": {"identities": {}, "sign_in_provider": "custom"},
        "eh_v": 1, "eh_role": role, "eh_phone": PHONE, "eh_pv_at": now - 90, "eh_amr": "otp",
    }
    claims.update(overrides)
    return jwt.encode(crypt.RSASigner.from_string(SIGNING_KEY, key_id=KID), claims).decode()


@pytest.fixture(autouse=True)
def _no_emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR, raising=False)


@pytest.fixture
def certs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google.oauth2.id_token, "_fetch_certs", lambda _request, _url: {KID: PUBLIC_KEY})


def _worker_provider(kinds: tuple[str, ...] = ("phone", "custom")) -> FirebaseWorkerIdentityProvider:
    return FirebaseWorkerIdentityProvider(PROJECT, allow_emulator=False, accepted_kinds=kinds)


# --- the verifiers ------------------------------------------------------------------------------------------


def test_a_partner_custom_token_is_accepted_by_the_worker_provider(certs: None) -> None:
    identity = _worker_provider().verify(_custom_token(PARTNER_UID, "partner"))
    assert (identity.uid, identity.phone_number) == (PARTNER_UID, PHONE)
    assert PHONE not in repr(identity)


def test_a_customer_custom_token_is_refused_by_the_worker_provider(certs: None) -> None:
    with pytest.raises(WorkerCredentialsInvalid):
        _worker_provider().verify(_custom_token(CUSTOMER_UID, "customer"))


def test_a_partner_custom_token_is_refused_by_the_customer_provider(certs: None) -> None:
    customer = FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False, accepted_kinds=("phone", "custom"))
    assert customer.verify(_custom_token(CUSTOMER_UID, "customer")).subject == CUSTOMER_UID
    with pytest.raises(CustomerCredentialsInvalid):
        customer.verify(_custom_token(PARTNER_UID, "partner"))


@pytest.mark.parametrize("overrides", [
    {"eh_role": "Partner"}, {"eh_v": 2}, {"eh_phone": "9876502222"}, {"eh_pv_at": "FUTURE"},
    {"aud": "another-project"},
])
def test_the_worker_provider_applies_every_claim_check(certs: None, overrides: dict[str, Any]) -> None:
    if overrides.get("eh_pv_at") == "FUTURE":  # computed when the test RUNS, not at collection
        overrides = {"eh_pv_at": int(time.time()) + 600}
    with pytest.raises(WorkerCredentialsInvalid):
        _worker_provider().verify(_custom_token(PARTNER_UID, "partner", **overrides))


def test_the_worker_provider_accepts_eh_pv_at_30_seconds_in_the_future(certs: None) -> None:
    """R1-FU1: up to 60 s of clock skew is allowed."""
    identity = _worker_provider().verify(_custom_token(PARTNER_UID, "partner", eh_pv_at=int(time.time()) + 30))
    assert identity.uid == PARTNER_UID


def test_the_worker_provider_refuses_eh_pv_at_120_seconds_in_the_future(certs: None) -> None:
    with pytest.raises(WorkerCredentialsInvalid):
        _worker_provider().verify(_custom_token(PARTNER_UID, "partner", eh_pv_at=int(time.time()) + 120))


def test_the_worker_provider_refuses_custom_unless_accepted(certs: None) -> None:
    with pytest.raises(WorkerCredentialsInvalid):
        _worker_provider(("phone",)).verify(_custom_token(PARTNER_UID, "partner"))


def test_the_default_worker_provider_is_phone_only_for_partners() -> None:
    verifier = FirebaseWorkerIdentityProvider(PROJECT, allow_emulator=False)._verifier
    assert (verifier.expected_role, verifier.accepted_kinds) == ("partner", frozenset({"phone"}))


# --- through a production-configured app ------------------------------------------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    from datetime import UTC, datetime

    db = Database(f"sqlite:///{tmp_path / 'r1-worker.db'}")
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        seed(session, now=datetime.now(UTC))
    seed_staff(db)
    yield db
    db.dispose()


@pytest.fixture
def api(database: Database, certs: None) -> Iterator[TestClient]:
    app = create_production_app(database, settings={"worker_firebase_project_id": PROJECT,
                                                    "worker_firebase_accepted_signin_kinds": "phone,custom"},
                                worker_identity_provider=_worker_provider())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def test_an_unlinked_partner_uid_is_still_worker_not_linked(api: TestClient) -> None:
    refused = api.get(f"{API}/worker/me", headers=bearer(_custom_token(PARTNER_UID, "partner")))
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["details"] == {"reason": "worker_not_linked"}


def test_a_linked_partner_uid_reaches_its_worker(api: TestClient) -> None:
    linked = api.put(f"{API}/operations/workers/w-1001/identity", headers=ops(), json={"firebase_uid": PARTNER_UID})
    assert linked.status_code == 200, linked.text
    me = api.get(f"{API}/worker/me", headers=bearer(_custom_token(PARTNER_UID, "partner")))
    assert me.status_code == 200, me.text
    assert me.json()["id"] == "w-1001"


def test_a_customer_custom_token_never_reaches_the_worker_routes(api: TestClient) -> None:
    """Even for a UID Operations linked: the role check refuses it first (401)."""
    api.put(f"{API}/operations/workers/w-1001/identity", headers=ops(), json={"firebase_uid": CUSTOMER_UID})
    refused = api.get(f"{API}/worker/me", headers=bearer(_custom_token(CUSTOMER_UID, "customer")))
    assert refused.status_code == 401, refused.text
    assert refused.json()["error"]["message"] == "Invalid or expired credentials."


# --- O-5: the applicant KYC document route is revocation-checked --------------------------------------------------


APPLICANT = "applicant-token"
REVOKED_APPLICANT = "revoked-applicant-token"
APPLICATIONS = f"{API}/worker/applications"


@pytest.fixture
def onboarding(database: Database) -> Iterator[tuple[TestClient, FakeWorkerIdentityProvider]]:
    fake = FakeWorkerIdentityProvider(
        {APPLICANT: VerifiedWorkerIdentity(uid="applicant-uid-1", phone_number="+919876503333"),
         REVOKED_APPLICANT: VerifiedWorkerIdentity(uid="applicant-uid-2", phone_number="+919876504444")},
        revoked=(REVOKED_APPLICANT,))
    app = create_production_app(database, settings={"instant_worker_onboarding_enabled": True},
                                worker_identity_provider=fake)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, fake


def _apply(client: TestClient, token: str) -> None:
    created = client.post(APPLICATIONS, headers=bearer(token),
                          json={"name": "Ravi Kumar", "service_categories": ["cleaning"]})
    assert created.status_code == 201, created.text


def test_a_kyc_document_submission_is_revocation_checked(
        onboarding: tuple[TestClient, FakeWorkerIdentityProvider]) -> None:
    client, fake = onboarding
    _apply(client, APPLICANT)
    assert fake.revocation_checked == []  # applying and reading are not sensitive
    submitted = client.put(f"{APPLICATIONS}/me/documents/bank", headers=bearer(APPLICANT),
                           json={"number_last4": "1234", "declaration": True})
    assert submitted.status_code == 200, submitted.text
    assert fake.revocation_checked == [APPLICANT]


def test_a_revoked_session_cannot_change_kyc_or_bank_details(
        onboarding: tuple[TestClient, FakeWorkerIdentityProvider]) -> None:
    client, fake = onboarding
    _apply(client, REVOKED_APPLICANT)  # the unchecked path still answers (the check is per route)
    refused = client.put(f"{APPLICATIONS}/me/documents/bank", headers=bearer(REVOKED_APPLICANT),
                         json={"number_last4": "1234", "declaration": True})
    assert refused.status_code == 401, refused.text
    assert refused.json()["error"]["message"] == "Invalid or expired credentials."
    mine = client.get(f"{APPLICATIONS}/me", headers=bearer(REVOKED_APPLICANT))
    assert mine.status_code == 200 and all(d["doc_type"] != "bank" for d in mine.json()["documents"]), mine.text
