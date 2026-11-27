"""Deployment preparation: the opt-in CORS allowlist (`CORS_ALLOWED_ORIGINS`).

Default: no CORS headers (same-origin / reverse proxy only, as before).
Configured: exact origins only, never `*`, never credentials; https only in
production."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import create_app
from tests.conftest import StubDatabase, make_settings, production_settings

ADMIN = "https://admin.staging.example.test"


def _client(**settings: object) -> TestClient:
    return TestClient(create_app(make_settings(**settings), database=StubDatabase()))


def test_no_cors_headers_by_default() -> None:
    response = _client().get("/health", headers={"Origin": ADMIN})
    assert "access-control-allow-origin" not in response.headers


def test_an_allowed_origin_gets_cors_headers_without_credentials() -> None:
    client = _client(cors_allowed_origins=f"{ADMIN}, http://localhost:5173")
    response = client.get("/health", headers={"Origin": ADMIN})
    assert response.headers["access-control-allow-origin"] == ADMIN
    assert "access-control-allow-credentials" not in response.headers
    preflight = client.options("/api/v1/operations/jobs", headers={
        "Origin": ADMIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization, content-type"})
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == ADMIN


def test_another_origin_gets_no_cors_headers() -> None:
    client = _client(cors_allowed_origins=ADMIN)
    response = client.get("/health", headers={"Origin": "https://evil.example.test"})
    assert "access-control-allow-origin" not in response.headers
    preflight = client.options("/api/v1/operations/jobs", headers={
        "Origin": "https://evil.example.test", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in preflight.headers


@pytest.mark.parametrize("value", ["*", "https://admin.example.test/path", "admin.example.test",
                                   "https://*.example.test", "https://a.test,ftp://b.test"])
def test_only_exact_origins_are_accepted(value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(cors_allowed_origins=value)


def test_production_requires_https_origins() -> None:
    with pytest.raises(ValidationError, match="https"):
        production_settings(cors_allowed_origins="http://admin.example.test")
    assert production_settings(cors_allowed_origins=ADMIN).cors_origins == [ADMIN]
