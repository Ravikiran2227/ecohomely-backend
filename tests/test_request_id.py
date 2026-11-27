"""Instant Cycle 6 WS3 Part A (A, D): the X-Request-ID middleware.

Every response carries `X-Request-ID` (200, 401, 404, 405, 409, 422 and the
unhandled 500, which Starlette answers OUTSIDE all user middleware); a
well-formed supplied id is echoed, a missing or malformed one is replaced and
never logged; concurrent requests never see each other's id; CORS lets
browsers send and read it; HSTS reaches the 500 too (O-WS3-7). Response
bodies are unchanged (O-WS3-1)."""

import asyncio
import logging
import re
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Query, Request
from fastapi.testclient import TestClient

from app.auth.dev_provider import DevTokenAuthProvider
from app.core.errors import ApiError, ErrorCode
from app.core.request_context import REQUEST_ID_HEADER, is_valid_request_id, request_id_var
from app.main import create_app
from tests.conftest import StubDatabase, make_settings
from tests.production_auth import create_production_app

HEX32 = re.compile(r"[0-9a-f]{32}")
ADMIN = "https://admin.staging.example.test"


def _with_test_routes(app: FastAPI) -> FastAPI:
    log = logging.getLogger("tests.request_id")

    @app.get("/__test/boom")
    def boom() -> None:
        log.info("about to fail")
        raise RuntimeError("boom with a secret message")

    @app.get("/__test/conflict")
    def conflict() -> None:
        raise ApiError(ErrorCode.CONFLICT, "Already done.")

    @app.get("/__test/validate")
    def validate(n: int = Query(...)) -> dict[str, int]:
        return {"n": n}

    @app.get("/__test/log")
    def log_line() -> dict[str, str | None]:
        log.warning("inside the request")
        return {"seen": request_id_var.get()}

    @app.get("/__test/slow")
    async def slow(request: Request, delay: float = 0.0) -> dict[str, Any]:
        before = request_id_var.get()
        await asyncio.sleep(delay)
        log.info("slow request done")
        return {"before": before, "after": request_id_var.get(), "state": request.state.request_id}

    return app


def _app(**settings: object) -> FastAPI:
    return _with_test_routes(create_app(make_settings(**settings), database=StubDatabase(),
                                        auth_provider=DevTokenAuthProvider()))


@pytest.fixture
def client() -> Any:
    with TestClient(_app(), raise_server_exceptions=False) as test_client:
        yield test_client


# --- Validation ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [
    "0123456789abcdef0123456789abcdef", "6f1c2b9e-3a4d-4c5e-8f7a-1b2c3d4e5f60", "abcdefgh", "A" * 128,
    "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01", "req.1:2_3-4"])
def test_well_formed_ids_are_valid(value: str) -> None:
    assert is_valid_request_id(value)


@pytest.mark.parametrize("value", [
    None, "", "short", "abcdefg", "A" * 129, "has space here", "line\r\nbreak", "quote\"here12", "pct%0d%0aid1",
    "slash/abcdefg", "-leadinghyphen", "ünïcödé-value", "semi;colon;12"])
def test_malformed_ids_are_invalid(value: object) -> None:
    assert not is_valid_request_id(value)


# --- Every response carries the id -----------------------------------------------------------------------------


@pytest.mark.parametrize(("path", "status"), [
    ("/health", 200),
    ("/api/v1/worker/jobs", 401),           # no bearer token
    ("/no-such-route", 404),
    ("/__test/conflict", 409),               # ApiError handler
    ("/__test/validate?n=x", 422),           # RequestValidationError handler
    ("/__test/boom", 500),                   # unhandled: ServerErrorMiddleware, outside user middleware
])
def test_every_status_carries_a_generated_request_id(client: TestClient, path: str, status: int) -> None:
    response = client.get(path)
    assert response.status_code == status
    assert HEX32.fullmatch(response.headers[REQUEST_ID_HEADER]), response.headers


def test_405_also_carries_the_id(client: TestClient) -> None:
    response = client.post("/health")
    assert response.status_code == 405 and HEX32.fullmatch(response.headers[REQUEST_ID_HEADER])


@pytest.mark.parametrize("supplied", [
    "6f1c2b9e-3a4d-4c5e-8f7a-1b2c3d4e5f60", "0123456789abcdef0123456789abcdef", "Z" * 128, "envoy.req:42-abc"])
@pytest.mark.parametrize("path", ["/health", "/no-such-route", "/__test/boom", "/__test/validate?n=x"])
def test_a_well_formed_supplied_id_is_echoed(client: TestClient, supplied: str, path: str) -> None:
    assert client.get(path, headers={REQUEST_ID_HEADER: supplied}).headers[REQUEST_ID_HEADER] == supplied


@pytest.mark.parametrize("supplied", [
    "short", "Z" * 129, "has space here", "pct%0d%0ainjected", "quote\"injected", "-leading-hyphen-id",
    "slash/abcdefgh", "comma,abcdefgh"])
def test_a_malformed_supplied_id_is_replaced_and_never_logged(client: TestClient, supplied: str,
                                                               caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    response = client.get("/__test/log", headers={REQUEST_ID_HEADER: supplied})
    returned = response.headers[REQUEST_ID_HEADER]
    assert returned != supplied and HEX32.fullmatch(returned)
    assert response.json() == {"seen": returned}
    assert all(supplied not in record.getMessage() for record in caplog.records)
    assert supplied not in caplog.text


def test_only_the_first_of_several_headers_is_considered(client: TestClient) -> None:
    response = client.get("/health", headers=[(REQUEST_ID_HEADER, "first-valid-id-1"),
                                              (REQUEST_ID_HEADER, "second-valid-id-2")])
    assert response.headers[REQUEST_ID_HEADER] == "first-valid-id-1"


def test_each_request_gets_its_own_id(client: TestClient) -> None:
    ids = {client.get("/health").headers[REQUEST_ID_HEADER] for _ in range(20)}
    assert len(ids) == 20


# --- Bodies unchanged (O-WS3-1) --------------------------------------------------------------------------------


def test_error_bodies_are_unchanged(client: TestClient) -> None:
    assert client.get("/__test/boom").json() == {
        "error": {"code": "internal", "message": "An unexpected error occurred.", "details": None}}
    assert client.get("/no-such-route").json() == {"error": {"code": "not_found", "message": "Not Found",
                                                             "details": None}}
    assert client.get("/__test/conflict").json() == {"error": {"code": "conflict", "message": "Already done.",
                                                               "details": None}}
    body = client.get("/__test/validate?n=x").json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message", "details"}
    assert "request_id" not in client.get("/api/v1/worker/jobs").text


# --- Logs carry the same id ------------------------------------------------------------------------------------


def test_every_log_record_of_a_request_carries_its_id(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    response = client.get("/__test/log", headers={REQUEST_ID_HEADER: "trace-0001-abcd"})
    assert response.headers[REQUEST_ID_HEADER] == "trace-0001-abcd" == response.json()["seen"]
    inside = [r for r in caplog.records if r.getMessage() == "inside the request"]
    assert inside and all(r.request_id == "trace-0001-abcd" for r in inside)  # type: ignore[attr-defined]
    assert request_id_var.get() is None  # nothing leaks out of the request


def test_the_unhandled_error_log_carries_the_request_id(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    response = client.get("/__test/boom", headers={REQUEST_ID_HEADER: "trace-0500-abcd"})
    assert response.status_code == 500 and response.headers[REQUEST_ID_HEADER] == "trace-0500-abcd"
    unhandled = [r for r in caplog.records if r.getMessage() == "Unhandled error"]
    before = [r for r in caplog.records if r.getMessage() == "about to fail"]
    assert unhandled and unhandled[0].request_id == "trace-0500-abcd"  # type: ignore[attr-defined]
    assert before and before[0].request_id == "trace-0500-abcd"  # type: ignore[attr-defined]


def test_role_denied_access_log_carries_the_request_id(caplog: pytest.LogCaptureFixture) -> None:
    from app.auth.dev_actors import DevActorAuthProvider

    app = create_app(make_settings(), database=StubDatabase(), auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    caplog.set_level(logging.WARNING, logger="app.auth.access")
    with TestClient(app, raise_server_exceptions=False) as client:
        # An Operations-only route called by a Quality Reviewer: 403 plus a "Role denied" access-log line.
        response = client.put("/api/v1/dev/operations/workers/w-1001/capacity", json={"max_capacity": 9},
                              headers={"Authorization": "Bearer dev-quality:qa-1", REQUEST_ID_HEADER: "trace-0403-abcd"})
    assert response.status_code == 403 and response.headers[REQUEST_ID_HEADER] == "trace-0403-abcd"
    denied = [r for r in caplog.records if r.name == "app.auth.access"]
    assert denied and all(r.request_id == "trace-0403-abcd" for r in denied)  # type: ignore[attr-defined]
    assert all("dev-quality:qa-1" not in r.getMessage() for r in denied)  # never the token


# --- Concurrency -----------------------------------------------------------------------------------------------


def test_concurrent_requests_never_share_or_leak_ids(caplog: pytest.LogCaptureFixture) -> None:
    app = _app()
    caplog.set_level(logging.INFO)

    async def main() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            requests = [http.get(f"/__test/slow?delay={0.05 * (i % 5)}",
                                 headers={REQUEST_ID_HEADER: f"concurrent-{i:04d}"} if i % 2 else {})
                        for i in range(40)]
            return list(await asyncio.gather(*requests))

    responses = asyncio.run(main())
    ids = [r.headers[REQUEST_ID_HEADER] for r in responses]
    assert len(set(ids)) == 40
    for i, response in enumerate(responses):
        body = response.json()
        assert body["before"] == body["after"] == body["state"] == ids[i]
        if i % 2:
            assert ids[i] == f"concurrent-{i:04d}"
    done = [r for r in caplog.records if r.getMessage() == "slow request done"]
    assert sorted(r.request_id for r in done) == sorted(ids)  # type: ignore[attr-defined]
    assert request_id_var.get() is None


# --- CORS and HSTS ---------------------------------------------------------------------------------------------


def test_cors_lets_browsers_send_and_read_the_id() -> None:
    with TestClient(_app(cors_allowed_origins=ADMIN)) as client:
        preflight = client.options("/api/v1/operations/jobs", headers={
            "Origin": ADMIN, "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization,x-request-id"})
        assert preflight.status_code == 200
        assert "x-request-id" in preflight.headers["access-control-allow-headers"].lower()
        assert HEX32.fullmatch(preflight.headers[REQUEST_ID_HEADER])
        response = client.get("/health", headers={"Origin": ADMIN, REQUEST_ID_HEADER: "browser-trace-1"})
        assert response.headers[REQUEST_ID_HEADER] == "browser-trace-1"
        assert "x-request-id" in response.headers["access-control-expose-headers"].lower()


def test_no_cors_headers_without_an_allowlist_even_with_the_id(client: TestClient) -> None:
    response = client.get("/health", headers={"Origin": ADMIN, REQUEST_ID_HEADER: "browser-trace-2"})
    assert "access-control-allow-origin" not in response.headers
    assert "access-control-expose-headers" not in response.headers


def test_hsts_and_the_id_reach_every_response_including_the_unhandled_500() -> None:
    app = _with_test_routes(create_production_app(StubDatabase(), settings={"hsts_max_age_seconds": 300}))
    with TestClient(app, raise_server_exceptions=False) as client:
        for path, status in (("/health", 200), ("/api/v1/customer/jobs", 401), ("/no-such-route", 404),
                             ("/__test/validate?n=x", 422), ("/__test/boom", 500)):
            response = client.get(path, headers={REQUEST_ID_HEADER: "prod-trace-0001"})
            assert response.status_code == status, path
            assert response.headers["strict-transport-security"] == "max-age=300", path
            assert response.headers[REQUEST_ID_HEADER] == "prod-trace-0001", path


def test_no_hsts_on_the_500_when_hsts_is_not_configured(client: TestClient) -> None:
    response = client.get("/__test/boom")
    assert response.status_code == 500 and "strict-transport-security" not in response.headers
