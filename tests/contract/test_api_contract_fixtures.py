"""Phase 1: the backend side of the cross-repository API contract.

The fixtures in `tests/contract/fixtures/` are what the Customer, Worker and
Management Apps' contract tests parse. Here the scenario is re-run against
the current backend and every recorded payload must still have its fixture's
shape — a renamed, removed, added or re-typed field fails this test, and the
fixtures (and so the clients' copies) must be regenerated deliberately:

    python -m tests.contract.export --clients <directory holding the repositories>

With `ECOHOMELY_CONTRACT_CLIENTS=<that directory>`, the clients' copies must
also be identical to the backend's (they are separate repositories, so this
check is opt-in).

Phase 2.10 — release gate: with `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1` the
check can no longer be skipped. A missing `ECOHOMELY_CONTRACT_CLIENTS`, or a
client repository missing under it, FAILS. Release command (from the backend
repository, with the disposable PostgreSQL):

    ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1 \\
    ECOHOMELY_CONTRACT_CLIENTS=<directory holding the client repositories> \\
    ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e \\
    python -m pytest -q -p no:cacheprovider -rs

Without the variable (ordinary runs and CI) the check is skipped as before.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from app.db.session import Database
from tests.contract.export import CLIENT_FIXTURE_DIRS, dumps
from tests.contract.scenario import CLIENT_PREFIXES, FIXTURES, record, shape
from tests.disposable_db import disposable_postgres_url

# Phase 2.5D: request bodies that carry ids the server generated in that run
# (evidence upload ids) can only match by shape.
# Phase 2.8C: an incident report names its (server-generated) job id.
REQUESTS_WITH_SERVER_IDS = frozenset({
    "worker.evidence_submit_uploads.request", "worker.incident_report.request",
    # Instant Cycle 2: the provider order id (and its signature) belong to the recorded booking.
    "customer.payment_verify.request", "customer.payment_verify_capture_pending.request",
    "error.payment_signature_invalid.request",
    # Instant Cycle 3: the OTP is random per run.
    "worker.cycle3_otp_verify.request",
})

# Set only to a provably disposable database (`tests/disposable_db.py`).
PG_URL = disposable_postgres_url()


def _fixtures() -> dict[str, Any]:
    return {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in sorted(FIXTURES.glob("*.json"))}


@pytest.fixture(scope="module", params=["sqlite", "postgres"])
def live(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        database = Database(PG_URL)
    else:
        database = Database(f"sqlite:///{tmp_path_factory.mktemp('contract') / 'contract.db'}")
    try:
        return record(database)
    finally:
        database.dispose()


def test_every_fixture_is_still_produced(live: dict[str, Any]) -> None:
    fixtures = _fixtures()
    assert fixtures, "no fixtures: run `python -m tests.contract.export`"
    assert sorted(live) == sorted(fixtures)


def test_every_payload_keeps_its_fixture_shape(live: dict[str, Any]) -> None:
    mismatches = [name for name, payload in _fixtures().items() if shape(live[name]) != shape(payload)]
    assert not mismatches, (f"contract changed for {mismatches}; if intended, regenerate with "
                            "`python -m tests.contract.export --clients <dir>` and update every client")


def test_every_request_fixture_is_what_the_backend_accepted(live: dict[str, Any]) -> None:
    """Request fixtures are the clients' source of truth for what to send:
    the scenario sent exactly these bodies and the backend answered each with
    the status the scenario expects — success, or for `error.*` the
    documented refusal."""
    for name, payload in _fixtures().items():
        if name in REQUESTS_WITH_SERVER_IDS:
            assert shape(live[name]) == shape(payload), name
        elif name.endswith(".request"):
            assert live[name] == payload, name


def test_every_fixture_belongs_to_a_client() -> None:
    prefixes = tuple(p for group in CLIENT_PREFIXES.values() for p in group)
    assert all(name.startswith(prefixes) for name in _fixtures())


CLIENTS_VARIABLE = "ECOHOMELY_CONTRACT_CLIENTS"
REQUIRE_VARIABLE = "ECOHOMELY_REQUIRE_CONTRACT_CLIENTS"


def test_client_copies_are_identical() -> None:
    clients = os.environ.get(CLIENTS_VARIABLE)
    if not clients:
        if os.environ.get(REQUIRE_VARIABLE) == "1":
            pytest.fail(f"{REQUIRE_VARIABLE}=1 (release gate): set {CLIENTS_VARIABLE} to the directory "
                        "holding the client repositories; the cross-repository contract check may not be skipped.")
        pytest.skip(f"set {CLIENTS_VARIABLE} to the directory holding the client repositories")
    root = Path(clients)
    fixtures = _fixtures()
    for client, relative in CLIENT_FIXTURE_DIRS.items():
        expected = {n: p for n, p in fixtures.items() if n.startswith(CLIENT_PREFIXES[client])}
        directory = root / relative
        assert directory.is_dir(), f"{client}: fixture directory not found under {CLIENTS_VARIABLE}: {directory}"
        copies = {p.stem: p.read_text(encoding="utf-8") for p in directory.glob("*.json")}
        assert sorted(copies) == sorted(expected), client
        for name, payload in expected.items():
            assert copies[name] == dumps(payload), f"{client}: {name}"


# --- Phase 2.10: the release gate itself ---------------------------------------------------------

def test_without_the_gate_a_missing_clients_directory_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CLIENTS_VARIABLE, raising=False)
    monkeypatch.delenv(REQUIRE_VARIABLE, raising=False)
    with pytest.raises(pytest.skip.Exception):
        test_client_copies_are_identical()


def test_the_release_gate_fails_when_the_clients_directory_is_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CLIENTS_VARIABLE, raising=False)
    monkeypatch.setenv(REQUIRE_VARIABLE, "1")
    with pytest.raises(pytest.fail.Exception, match="release gate"):
        test_client_copies_are_identical()


def test_the_release_gate_fails_when_a_client_repository_is_missing(monkeypatch: pytest.MonkeyPatch,
                                                                    tmp_path: Path) -> None:
    monkeypatch.setenv(CLIENTS_VARIABLE, str(tmp_path))  # holds no client repository
    monkeypatch.setenv(REQUIRE_VARIABLE, "1")
    with pytest.raises(AssertionError, match="fixture directory not found"):
        test_client_copies_are_identical()
