from fastapi.testclient import TestClient

from app.api.v1.router import API_V1_PREFIX
from app.auth.dev_provider import DevTokenAuthProvider
from app.main import create_app
from tests.conftest import StubDatabase, make_settings
from tests.production_auth import create_production_app


def _paths() -> set[str]:
    app = create_app(make_settings(), database=StubDatabase(), auth_provider=DevTokenAuthProvider())
    return set(app.openapi()["paths"])


def test_health_reports_api_and_database_ok(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_health_reports_database_unavailable_but_api_still_runs() -> None:
    app = create_app(make_settings(), database=StubDatabase(reachable=False))
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "unavailable"}


def test_app_starts_with_real_engine_when_postgres_is_unreachable() -> None:
    # Default Database from settings; port 1 refuses connections.
    app = create_app(make_settings())
    with TestClient(app) as client:
        assert client.get("/health").json()["database"] == "unavailable"


def test_versioned_api_prefix_is_registered() -> None:
    assert API_V1_PREFIX == "/api/v1"
    paths = _paths()
    assert "/health" in paths
    assert f"{API_V1_PREFIX}/auth/me" in paths


def test_only_the_expected_endpoints_are_exposed() -> None:
    assert _paths() == {
        "/health",
        "/ready",  # Phase 2.9A: readiness
        f"{API_V1_PREFIX}/service-areas/pincodes/{{pincode}}",  # T-M1a: E-30, public and rate limited
        "/share/{token}",  # T-M2b: E-64, the public share-trip page (token-authorised, every view logged)
        # Project-head decision 19 Nov 2026 (guard-list item 2): public app-config reads, GET-only, no personal data
        # or secret, rate-limited (tests/test_t_public_app_config.py).
        f"{API_V1_PREFIX}/app-config/versions/{{app}}",
        f"{API_V1_PREFIX}/app-config/announcements",
        f"{API_V1_PREFIX}/worker/jobs/{{job_id}}/locations",  # T-M2b: E-61, only while en_route
        f"{API_V1_PREFIX}/worker/tickets",  # T-I: E-124, the partner's own support tickets
        f"{API_V1_PREFIX}/worker/tickets/{{ticket_id}}",
        f"{API_V1_PREFIX}/worker/tickets/{{ticket_id}}/messages",
        f"{API_V1_PREFIX}/worker/jobs/{{job_id}}/rating",  # T-M3: E-90b
        f"{API_V1_PREFIX}/auth/me",
        f"{API_V1_PREFIX}/worker/me",
        f"{API_V1_PREFIX}/worker/jobs",
        f"{API_V1_PREFIX}/worker/jobs/{{job_id}}",
        *(f"{API_V1_PREFIX}/worker/jobs/{{job_id}}/{action}"
          for action in ("accept", "start-journey", "arrive", "confirm-scope", "start", "checklist",
                         "evidence", "customer-confirmation", "quality-review", "events")),
        # Phase 2.5B: evidence uploads and signed reads (503 without a storage provider).
        f"{API_V1_PREFIX}/worker/jobs/{{job_id}}/evidence/uploads",
        f"{API_V1_PREFIX}/worker/jobs/{{job_id}}/evidence/uploads/{{upload_id}}/complete",
        f"{API_V1_PREFIX}/worker/jobs/{{job_id}}/evidence/{{evidence_id}}/access",
        f"{API_V1_PREFIX}/worker/availability",
        f"{API_V1_PREFIX}/worker/capacity",
        f"{API_V1_PREFIX}/worker/skills",
        f"{API_V1_PREFIX}/worker/qualifications",
        f"{API_V1_PREFIX}/worker/eligibility",
        f"{API_V1_PREFIX}/worker/eligibility/{{service_id}}",
        f"{API_V1_PREFIX}/worker/territories",
        f"{API_V1_PREFIX}/worker/schedule",
        f"{API_V1_PREFIX}/worker/schedule/exceptions",
        f"{API_V1_PREFIX}/worker/training",
        f"{API_V1_PREFIX}/worker/training/{{assignment_id}}",
        *(f"{API_V1_PREFIX}/worker/training/{{assignment_id}}/{action}" for action in ("start", "progress", "complete")),
        f"{API_V1_PREFIX}/worker/offers",
        f"{API_V1_PREFIX}/worker/offers/{{offer_id}}",
        f"{API_V1_PREFIX}/worker/offers/{{offer_id}}/accept",
        f"{API_V1_PREFIX}/worker/offers/{{offer_id}}/reject",
        # Phase 2.8C: the incident MVP (the worker's own reports on their own jobs).
        f"{API_V1_PREFIX}/worker/incident-contact",
        f"{API_V1_PREFIX}/worker/incidents",
        f"{API_V1_PREFIX}/worker/incidents/{{incident_id}}",
        f"{API_V1_PREFIX}/worker/incidents/{{incident_id}}/notes",
        # Phase 2.8D: the scope-change MVP (the worker's own requests on their own jobs).
        f"{API_V1_PREFIX}/worker/jobs/{{job_id}}/scope-changes",
        f"{API_V1_PREFIX}/worker/scope-changes",
        f"{API_V1_PREFIX}/worker/scope-changes/{{scope_change_id}}",
    }


DEV_DECISION_PATHS = {
    f"{API_V1_PREFIX}/dev/customer/jobs/{{job_id}}/confirmation",
    f"{API_V1_PREFIX}/dev/quality/jobs/{{job_id}}/review",
    f"{API_V1_PREFIX}/dev/dispatch/jobs/{{job_id}}/preview",
    f"{API_V1_PREFIX}/dev/dispatch/jobs/{{job_id}}/offer",
    f"{API_V1_PREFIX}/dev/operations/workers/{{worker_id}}/capacity",
    f"{API_V1_PREFIX}/dev/operations/workers/{{worker_id}}/skills/{{service_id}}",
    f"{API_V1_PREFIX}/dev/operations/workers/{{worker_id}}/qualifications/{{service_id}}",
    f"{API_V1_PREFIX}/dev/operations/workers/{{worker_id}}/training",
    f"{API_V1_PREFIX}/dev/operations/training/{{assignment_id}}/assessment",
}


def test_decision_routes_exist_only_with_dev_auth() -> None:
    """Customer/quality decisions have no production identity yet: their
    routes are mounted only when dev auth is active, never in production."""
    assert not DEV_DECISION_PATHS & _paths()
    dev = create_app(make_settings(app_env="development", enable_dev_auth=True), database=StubDatabase())
    assert DEV_DECISION_PATHS <= set(dev.openapi()["paths"])
    production = create_production_app(StubDatabase())
    assert not DEV_DECISION_PATHS & set(production.openapi()["paths"])
