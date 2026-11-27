"""Project-head decision 19 Nov 2026 (guard-list item 2): the public app-config reads (`/app-config/versions/{app}`,
`/app-config/announcements`) stay anonymous ONLY because they are GET-only, return no personal data and no secret, and
are rate-limited. This module proves all three; the anonymous-route guards (`test_http_integration`,
`test_health_and_routing`) point here. SQLite; Entra-shaped staff tokens; synthetic data; no network."""

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from tests.gates_support import API, NOW, gates_app, who
from tests.test_t_c1_parity_b import OPS, db  # noqa: F401 - fixture

PUBLIC = {f"{API}/app-config/versions/{{app}}", f"{API}/app-config/announcements"}
# Anything that would identify a person or a staff member, or look like a secret.
FORBIDDEN = ("stf-", "oid-", "proposed_by", "decided_by", "published_by", "approved_by", "created_by", "actor",
             "phone", "email", "@", "token", "secret", "password", "key", "note", "reason")


def _seed(client: TestClient) -> None:
    body = {"app": "customer", "platform": "android", "min_version": "1.4.0", "latest_version": "1.5",
            "reason_code": "security_fix"}
    assert client.post(f"{OPS}/app-versions", headers=who("pa1"), json=body).status_code == 201
    assert client.post(f"{OPS}/app-versions/av-1/decide", headers=who("sa1"),
                       json={"decision": "approve", "note": "ok by sa1"}).status_code == 200
    made = client.post(f"{OPS}/announcements", headers=who("cs1"), json={
        "audience": "customers", "title": "Holiday hours", "body": "Bookings open as usual.",
        "starts_at": (NOW - timedelta(hours=1)).isoformat(), "ends_at": (NOW + timedelta(days=2)).isoformat()})
    assert made.status_code == 201, made.text
    assert client.post(f"{OPS}/announcements/an-1/decide", headers=who("dh9"),
                       json={"decision": "approve"}).status_code == 200


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:  # noqa: F811
    yield from gates_app(db, tmp_path / "kyc", now=lambda: NOW)


def test_get_only(client: TestClient) -> None:
    paths = client.app.openapi()["paths"]
    assert {p for p in paths if "/app-config" in p} == PUBLIC
    assert all(set(paths[p]) == {"get"} for p in PUBLIC)
    for url in (f"{API}/app-config/versions/customer", f"{API}/app-config/announcements"):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert client.request(method, url, json={}).status_code == 405, (method, url)


def test_no_personal_data_and_no_secret(client: TestClient) -> None:
    _seed(client)
    versions = client.get(f"{API}/app-config/versions/customer")
    announcements = client.get(f"{API}/app-config/announcements", params={"audience": "customers"})
    assert versions.status_code == 200 and announcements.status_code == 200
    assert set(versions.json()) == {"app", "platforms"}
    assert set(versions.json()["platforms"]["android"]) == {"min_version", "latest_version", "since"}
    [item] = announcements.json()["items"]
    assert set(item) == {"id", "title", "body", "starts_at", "ends_at"}
    text = (json.dumps(versions.json()) + json.dumps(announcements.json())).lower()
    assert not [word for word in FORBIDDEN if word in text]
    assert not [h for h in versions.headers if h.lower() in ("set-cookie", "authorization")]


def test_rate_limited(db: Database, tmp_path: Path) -> None:  # noqa: F811
    limited = next(gates_app(db, tmp_path / "kyc-rl", now=lambda: NOW, service_area_public_rate_limit_per_minute=3))
    urls = [f"{API}/app-config/versions/customer", f"{API}/app-config/announcements?audience=partners",
            f"{API}/app-config/versions/partner"]
    assert [limited.get(u).status_code for u in urls] == [200, 200, 200]
    refused = limited.get(urls[0])  # one window per client across both reads
    assert refused.status_code == 429 and refused.json()["error"]["details"]["reason"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) >= 1
