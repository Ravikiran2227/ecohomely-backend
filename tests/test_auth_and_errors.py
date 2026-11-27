from typing import Annotated

import pytest
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.auth.dependencies import ensure_worker_owns, require_workforce_type
from app.auth.dev_provider import DevTokenAuthProvider
from app.auth.identity import AuthenticatedWorker, WorkforceType
from app.core.errors import ApiError, ErrorCode
from app.main import create_app
from tests.conftest import StubDatabase, bearer, make_settings

ME = "/api/v1/auth/me"


def _assert_error(response, status: int, code: str) -> None:  # type: ignore[no-untyped-def]
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]


# --- authentication dependency -------------------------------------------


def test_me_returns_authenticated_worker(client: TestClient) -> None:
    response = client.get(ME, headers=bearer("dev:w-1001:vendor_worker"))
    assert response.status_code == 200
    assert response.json() == {"worker_id": "w-1001", "workforce_type": "vendor_worker"}


def test_missing_token_is_unauthorized_with_challenge(client: TestClient) -> None:
    response = client.get(ME)
    _assert_error(response, 401, "unauthorized")
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("token", ["garbage", "dev:w-1:contractor", "dev::employee", "dev:w 1:employee"])
def test_invalid_token_is_unauthorized(client: TestClient, token: str) -> None:
    _assert_error(client.get(ME, headers=bearer(token)), 401, "unauthorized")


def test_no_auth_provider_returns_unavailable() -> None:
    app = create_app(make_settings(enable_dev_auth=False), database=StubDatabase())
    assert app.state.auth_provider is None
    with TestClient(app) as client:
        _assert_error(client.get(ME, headers=bearer("dev:w-1:employee")), 503, "unavailable")


def test_dev_provider_is_wired_only_when_enabled() -> None:
    enabled = create_app(make_settings(enable_dev_auth=True), database=StubDatabase())
    assert isinstance(enabled.state.auth_provider, DevTokenAuthProvider)


# --- forbidden handling --------------------------------------------------


class _Probe(BaseModel):
    worker_id: str


def _app_with_probe_routes() -> TestClient:
    app = create_app(make_settings(), database=StubDatabase(), auth_provider=DevTokenAuthProvider())
    router = APIRouter(prefix="/probe")

    @router.get("/employees-only")
    def employees_only(
        worker: Annotated[AuthenticatedWorker, Depends(require_workforce_type(WorkforceType.EMPLOYEE))],
    ) -> _Probe:
        return _Probe(worker_id=worker.worker_id)

    @router.get("/owned-by/{owner_id}")
    def owned(
        owner_id: str,
        worker: Annotated[AuthenticatedWorker, Depends(require_workforce_type(*WorkforceType))],
    ) -> _Probe:
        ensure_worker_owns(worker, owner_id)
        return _Probe(worker_id=worker.worker_id)

    @router.get("/conflict")
    def conflict() -> None:
        raise ApiError(ErrorCode.CONFLICT, "Invalid state transition.", details={"from": "a"})

    @router.get("/not-found")
    def not_found() -> None:
        raise ApiError(ErrorCode.NOT_FOUND, "Missing.")

    @router.get("/crash")
    def crash() -> None:
        raise RuntimeError("secret internal detail")

    @router.get("/typed")
    def typed(count: int) -> _Probe:
        return _Probe(worker_id=str(count))

    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def test_wrong_workforce_type_is_forbidden() -> None:
    client = _app_with_probe_routes()
    _assert_error(
        client.get("/probe/employees-only", headers=bearer("dev:w-1:vendor_worker")), 403, "forbidden"
    )
    assert client.get("/probe/employees-only", headers=bearer("dev:w-1:employee")).status_code == 200


def test_other_workers_resource_is_forbidden() -> None:
    client = _app_with_probe_routes()
    headers = bearer("dev:w-1:employee")
    assert client.get("/probe/owned-by/w-1", headers=headers).status_code == 200
    _assert_error(client.get("/probe/owned-by/w-2", headers=headers), 403, "forbidden")


# --- error format ----------------------------------------------------------


def test_api_error_codes_and_details() -> None:
    client = _app_with_probe_routes()
    response = client.get("/probe/conflict")
    _assert_error(response, 409, "conflict")
    assert response.json()["error"]["details"] == {"from": "a"}
    _assert_error(client.get("/probe/not-found"), 404, "not_found")


def test_request_validation_uses_error_format() -> None:
    response = _app_with_probe_routes().get("/probe/typed", params={"count": "abc"})
    _assert_error(response, 422, "validation")
    assert response.json()["error"]["details"][0]["loc"] == ["query", "count"]


def test_unknown_route_uses_error_format(client: TestClient) -> None:
    _assert_error(client.get("/api/v1/does-not-exist"), 404, "not_found")


def test_unhandled_exception_is_internal_and_hides_details() -> None:
    response = _app_with_probe_routes().get("/probe/crash")
    _assert_error(response, 500, "internal")
    assert "secret" not in response.text


def test_every_error_code_has_a_status() -> None:
    expected = {
        "unauthorized": 401,
        "forbidden": 403,
        "not_found": 404,
        "validation": 422,
        "conflict": 409,
        "rate_limited": 429,  # T-M1a
        "unavailable": 503,
        "internal": 500,
    }
    assert {code.value: ApiError(code, "x").status_code for code in ErrorCode} == expected
