"""Phase 2 test support: production identities WITHOUT real credentials.

- Entra: RSA keys generated here, per test run; tokens are minted and signed
  with them and verified by the REAL `EntraTokenVerifier` through an injected
  key resolver (no network, no Microsoft tenant). The tenant id, audience and
  scope below are test values, not real configuration.
- Firebase (customers and workers): fake verifying providers mapping a bearer
  token to a verified identity, exactly like `tests/conftest.FakeCustomerIdentityProvider`.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth.entra import EntraTokenVerifier, StaffAuthUnavailable, StaffCredentialsInvalid
from app.auth.worker_identity import VerifiedWorkerIdentity, WorkerCredentialsInvalid
from app.core.clock import get_now
from app.db.session import Database
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.main import create_app
from app.offers.models import JobOffer
from app.staff.models import StaffMember, StaffRole, StaffRoleGrant
from app.workers.models import Worker
from tests.conftest import FakeCustomerIdentityProvider, bearer, make_settings, production_settings
from tests.evidence_fakes import InMemoryEvidenceStorage, jpeg_bytes
from tests.http_server import http_api

TENANT = "11111111-2222-3333-4444-555555555555"  # test value
OTHER_TENANT = "99999999-8888-7777-6666-555555555555"  # test value
AUDIENCE = "api://ecohomely-test"  # test value
SCOPE = "access_as_user"  # test value
KID = "test-key-1"

_SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC_KEYS = {KID: _SIGNING_KEY.public_key()}


def key_resolver(token: str) -> Any:
    kid = jwt.get_unverified_header(token).get("kid")
    if kid not in PUBLIC_KEYS:
        raise StaffCredentialsInvalid
    return PUBLIC_KEYS[kid]


def unavailable_key_resolver(token: str) -> Any:
    raise StaffAuthUnavailable


def verifier(resolver: Any = key_resolver) -> EntraTokenVerifier:
    return EntraTokenVerifier(TENANT, AUDIENCE, SCOPE, key_resolver=resolver)


def entra_token(oid: str, *, now: datetime | None = None, key: Any = None, headers: dict[str, Any] | None = None,
                algorithm: str = "RS256", drop: tuple[str, ...] = (), **overrides: Any) -> str:
    """An Entra-shaped v2.0 access token for this API, signed with the test key."""
    now = now or datetime.now(UTC)
    claims: dict[str, Any] = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": AUDIENCE, "tid": TENANT, "oid": oid,
        "scp": SCOPE, "ver": "2.0", "iat": int(now.timestamp()) - 10, "nbf": int(now.timestamp()) - 10,
        "exp": int((now + timedelta(hours=1)).timestamp()), "sub": f"sub-{oid}", "name": f"Staff {oid}",
    }
    claims.update(overrides)
    for name in drop:
        claims.pop(name, None)
    return jwt.encode(claims, key or _SIGNING_KEY, algorithm=algorithm, headers={"kid": KID, **(headers or {})})


def other_key() -> Any:
    return _OTHER_KEY


# --- Staff ---------------------------------------------------------------------------------------------------

OPS_OID, QUALITY_OID, BOTH_OID, INACTIVE_OID, UNMAPPED_OID = "oid-ops", "oid-quality", "oid-both", "oid-off", "oid-x"
OPS_ID, QUALITY_ID, BOTH_ID, INACTIVE_ID = "stf-ops", "stf-quality", "stf-both", "stf-off"


def seed_staff(database: Database) -> None:
    with database.session_factory() as session, session.begin():
        for staff_id, oid, active, roles in (
            (OPS_ID, OPS_OID, True, [StaffRole.OPERATIONS]),
            (QUALITY_ID, QUALITY_OID, True, [StaffRole.QUALITY_REVIEWER]),
            (BOTH_ID, BOTH_OID, True, [StaffRole.OPERATIONS, StaffRole.QUALITY_REVIEWER]),
            (INACTIVE_ID, INACTIVE_OID, False, [StaffRole.OPERATIONS]),
        ):
            session.add(StaffMember(id=staff_id, entra_tenant_id=TENANT, entra_object_id=oid,
                                    display_name=staff_id, active=active))
            session.flush()
            for role in roles:
                session.add(StaffRoleGrant(id=f"grant-{staff_id}-{role.value}", staff_id=staff_id, role=role.value,
                                           granted_by="test"))


def ops() -> dict[str, str]:
    return bearer(entra_token(OPS_OID))


def quality() -> dict[str, str]:
    return bearer(entra_token(QUALITY_OID))


# --- Firebase workers ----------------------------------------------------------------------------------------

class FakeWorkerIdentityProvider:
    """Maps a bearer token to a verified Firebase worker identity; anything
    else is invalid (as a forged / expired / dev token would be). R1
    identity: `revocation_checked` records the tokens verified with
    `check_revoked=True`; `revoked` lists tokens refused only by that check."""

    name = "firebase"

    def __init__(self, tokens: dict[str, object] | None = None, *, revoked: tuple[str, ...] = ()) -> None:
        self.tokens = tokens or {}
        self.revoked = set(revoked)
        self.revocation_checked: list[str] = []

    def verify(self, token: str, *, check_revoked: bool = False) -> VerifiedWorkerIdentity:
        if check_revoked:
            self.revocation_checked.append(token)
            if token in self.revoked:
                raise WorkerCredentialsInvalid
        outcome = self.tokens.get(token)
        if outcome is None:
            raise WorkerCredentialsInvalid
        if isinstance(outcome, Exception):
            raise outcome
        return outcome  # type: ignore[return-value]


def worker_identity(uid: str, phone: str = "+919000000001") -> VerifiedWorkerIdentity:
    return VerifiedWorkerIdentity(uid=uid, phone_number=phone)


@contextmanager
def production_app(database: Database, *, worker_tokens: dict[str, object] | None = None,
                   customer_tokens: dict[str, object] | None = None, staff: EntraTokenVerifier | None = None,
                   now: Any = None, transport: str = "asgi") -> Iterator[Any]:
    """A PRODUCTION-configured app: no dev provider and no /dev route exists.
    Phase 2.9C: `transport="http"` serves it under uvicorn on a local socket
    (`tests/http_server.py`) instead of calling it in-process."""
    app = create_production_app(
        database, customer_identity_provider=FakeCustomerIdentityProvider(dict(customer_tokens or {})),
        worker_identity_provider=FakeWorkerIdentityProvider(dict(worker_tokens or {})), staff_verifier=staff)
    if now is not None:
        app.dependency_overrides[get_now] = now
    if transport == "http":
        with http_api(app) as client:
            yield client
        return
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def create_production_app(database: Database, *, settings: dict[str, object] | None = None,
                          **injected: Any) -> FastAPI:
    """Phase 2.9A: `create_app` with the complete production configuration
    (`tests/conftest.PRODUCTION_SETTINGS`) and test doubles for what it
    would otherwise reach over the network: customer and worker identity
    (fake verifying providers, no tokens unless given), Entra (the real
    verifier on a local key resolver) and evidence storage (the in-memory
    double, flagged real: `app.state.evidence_storage`). Any of them can be
    overridden; passing None keeps the default."""
    defaults: dict[str, Any] = {
        "customer_identity_provider": FakeCustomerIdentityProvider({}),
        "worker_identity_provider": FakeWorkerIdentityProvider({}),
        "staff_verifier": verifier(),
        "evidence_storage": InMemoryEvidenceStorage(is_real=True),
    }
    defaults.update({name: value for name, value in injected.items() if value is not None})
    return create_app(production_settings(**(settings or {})), database=database, **defaults)


def upload_evidence(api: TestClient, job_id: str, headers: dict[str, str], *, now: datetime,
                    key: str) -> list[dict[str, str]]:
    """Phase 2.9A: production accepts server-verified uploads only, so a
    production flow uploads a real `before` and `after` JPEG through the
    Worker API (intent → signed PUT to the storage double → completion) and
    returns the submission items. The job must be on site (scope confirmed,
    in progress or checklist completed)."""
    storage = api.app.state.evidence_storage  # type: ignore[attr-defined]
    uploads = f"/api/v1/worker/jobs/{job_id}/evidence/uploads"
    items = []
    for type_, color in (("before", (40, 60, 80)), ("after", (200, 210, 220))):
        data = jpeg_bytes(color=color)
        created = api.post(uploads, headers=headers, json={"client_upload_id": f"{key}-{type_}", "type": type_,
                                                           "content_type": "image/jpeg", "size_bytes": len(data)})
        assert created.status_code == 201, created.text
        storage.client_put(created.json()["upload_request"], data, now=now)
        upload_id = created.json()["upload"]["id"]
        done = api.post(f"{uploads}/{upload_id}/complete", headers=headers)
        assert done.status_code == 200 and done.json()["upload"]["status"] == "verified", done.text
        items.append({"type": type_, "upload_id": upload_id})
    return items


def db_fingerprint(database: Database) -> tuple[Any, ...]:
    """Counts and identity links that any authorized write would change."""
    with database.session_factory() as session:
        return (
            session.scalar(select(func.count()).select_from(JobEvent)),
            session.scalar(select(func.count()).select_from(JobOffer)),
            tuple(session.execute(select(Job.id, Job.status, Job.territory_id, Job.assigned_worker_id)
                                  .order_by(Job.id)).all()),
            tuple(session.execute(select(Worker.id, Worker.auth_subject, Worker.active).order_by(Worker.id)).all()),
            session.scalar(select(func.count()).select_from(StaffRoleGrant)),
        )
