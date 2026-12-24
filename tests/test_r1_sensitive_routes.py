"""R1 identity (O-5, handover v1.13 §10A; R1_IDENTITY_DESIGN.md R-4, NEW /
RECONSTRUCTED): Firebase session revocation is checked on the SENSITIVE
routes — payments, payouts, profile / bank changes — and only there.

05 today has no payout route and no profile / bank-detail change route for
customers or workers. The sensitive routes that exist are:

- `GET  /customer/jobs/{id}/payment`         (hands out checkout data)
- `GET  /customer/payments/{order}/session`  (hands out Cashfree checkout data)
- `POST /customer/jobs/{id}/payment/verify`  (the checkout callback)
- `POST /customer/jobs/{id}/cancel`          (triggers the refund)
- `POST /customer/jobs/{id}/extra-work/{item_id}/decision` (approves extra charges; owner decision 17 Nov 2026)
- `PUT  /worker/applications/me/documents/{doc_type}` (KYC incl. the bank document)

Booking creation (`POST /customer/jobs`) stays unchecked (owner decision:
latency; rate limits cover it). Every other Firebase-authenticated route keeps the per-request, unchecked
verification. Fake providers (no Firebase): `revocation_checked` records the
tokens verified with `check_revoked=True`, and a token in `revoked` is
refused only by that check."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.customers.identity import VerifiedCustomerIdentity, get_revocation_checked_customer_identity
from app.db.session import Database
from app.main import create_app
from app.onboarding.identity import get_revocation_checked_applicant
from tests.conftest import FakeCustomerIdentityProvider, bearer, make_settings
from tests.production_auth import FakeWorkerIdentityProvider

API = "/api/v1"
FLAGS = {"instant_pricing_enabled": True, "instant_payments_enabled": True, "instant_cancellation_enabled": True,
         "instant_worker_onboarding_enabled": True, "instant_extra_work_enabled": True}
SENSITIVE = {
    ("GET", f"{API}/customer/jobs/{{job_id}}/payment"),
    ("GET", f"{API}/customer/payments/{{provider_order_id}}/session"),  # Cashfree checkout data
    ("POST", f"{API}/customer/jobs/{{job_id}}/payment/verify"),
    ("POST", f"{API}/customer/jobs/{{job_id}}/cancel"),
    # Owner decision 17 Nov 2026: the extra-work decision approves extra charges.
    ("POST", f"{API}/customer/jobs/{{job_id}}/extra-work/{{item_id}}/decision"),
    ("PUT", f"{API}/worker/applications/me/documents/{{doc_type}}"),
}
CHECKED = {get_revocation_checked_customer_identity, get_revocation_checked_applicant}

LIVE, REVOKED = "live-customer", "revoked-customer"
IDENTITIES = {LIVE: VerifiedCustomerIdentity(provider="firebase", subject="uid-live", phone_number="+919811100011"),
              REVOKED: VerifiedCustomerIdentity(provider="firebase", subject="uid-revoked",
                                                phone_number="+919811100012")}


def _calls(dependant: Any) -> set[Any]:
    found = set()
    for dependency in dependant.dependencies:
        found.add(dependency.call)
        found |= _calls(dependency)
    return found


def _api_routes(routes: Any) -> Iterator[APIRoute]:
    """Every APIRoute of the app, including those of included routers
    (FastAPI 0.142 keeps an included router as an `_IncludedRouter` wrapper)."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        nested = getattr(route, "original_router", None) or getattr(route, "routes", None)
        if nested is not None:
            yield from _api_routes(nested.routes if hasattr(nested, "routes") else nested)


@pytest.fixture
def fakes() -> tuple[FakeCustomerIdentityProvider, FakeWorkerIdentityProvider]:
    return (FakeCustomerIdentityProvider(dict(IDENTITIES), revoked=(REVOKED,)), FakeWorkerIdentityProvider({}))


@pytest.fixture
def client(seeded_database: Database,
           fakes: tuple[FakeCustomerIdentityProvider, FakeWorkerIdentityProvider]) -> Iterator[TestClient]:
    customer, worker = fakes
    app = create_app(make_settings(**FLAGS), database=seeded_database, customer_identity_provider=customer,
                     worker_identity_provider=worker)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def test_exactly_the_sensitive_routes_check_revocation(client: TestClient) -> None:
    routes = list(_api_routes(client.app.routes))  # type: ignore[attr-defined]
    assert len(routes) > 50  # the walk found the included routers' routes
    checked = {(method, route.path) for route in routes if _calls(route.dependant) & CHECKED
               for method in route.methods}
    # Route paths here are as declared on their routers (without the /api/v1 mount prefix).
    assert checked == {(method, path.removeprefix(API)) for method, path in SENSITIVE}
    # And they are served under /api/v1 (the revoked-token tests below call them there).
    paths = set(client.app.openapi()["paths"])  # type: ignore[attr-defined]
    assert {path for _, path in SENSITIVE} <= paths


@pytest.mark.parametrize(("method", "path"), [
    ("GET", f"{API}/customer/jobs/job-1001/payment"),
    ("POST", f"{API}/customer/jobs/job-1001/payment/verify"),
    ("POST", f"{API}/customer/jobs/job-1001/cancel"),
    ("POST", f"{API}/customer/jobs/job-1001/extra-work/xw-1/decision"),
])
def test_a_revoked_session_is_refused_on_a_sensitive_customer_route(
        client: TestClient, fakes: tuple[FakeCustomerIdentityProvider, FakeWorkerIdentityProvider],
        method: str, path: str) -> None:
    customer, _ = fakes
    response = client.request(method, path, headers=bearer(REVOKED), json={} if method == "POST" else None)
    assert response.status_code == 401, response.text
    assert response.json()["error"]["message"] == "Invalid or expired credentials."
    assert customer.revocation_checked == [REVOKED]


def test_a_revoked_session_still_passes_the_unchecked_routes(
        client: TestClient, fakes: tuple[FakeCustomerIdentityProvider, FakeWorkerIdentityProvider]) -> None:
    """Accepted risk (R-4): revocation reaches the other routes when the ID
    token expires (<= 1 h) or through the 05 kill switch (`customers.active`)."""
    customer, _ = fakes
    session = client.post(f"{API}/customer/session", headers=bearer(REVOKED), json={"name": "Asha Rao"})
    assert session.status_code == 201, session.text
    assert client.get(f"{API}/customer/jobs", headers=bearer(REVOKED)).status_code == 200
    assert customer.revocation_checked == []


def test_a_live_session_passes_the_check_and_reaches_the_route(
        client: TestClient, fakes: tuple[FakeCustomerIdentityProvider, FakeWorkerIdentityProvider]) -> None:
    customer, _ = fakes
    assert client.post(f"{API}/customer/session", headers=bearer(LIVE), json={"name": "Asha Rao"}).status_code == 201
    response = client.get(f"{API}/customer/jobs/job-1001/payment", headers=bearer(LIVE))
    # Past authentication: the ordinary ownership answer for another customer's booking.
    assert response.status_code in (403, 404), response.text
    assert customer.revocation_checked == [LIVE]
