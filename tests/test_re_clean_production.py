"""Phase 2.4C: the re-clean workflow's production safety (D3, U9).

- `RE_CLEAN_WORKFLOW_ENABLED` is off by default.
- With APP_ENV=production and the flag on, startup fails closed unless the
  configured evidence verifier can verify real evidence. The default
  (`NoEvidenceStore`) cannot, so production can't enable the workflow today.
- The production routes: the create command exists only with the flag; both
  it and the unresolved-issue summary accept Operations staff only.

Entra tokens are signed with keys generated per test run
(`tests/production_auth.py`). File-backed SQLite only; no shared database."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.session import Database
from app.main import create_app
from app.reclean.evidence import NoEvidenceStore
from tests.conftest import make_settings
from tests.production_auth import create_production_app, ops, quality, seed_staff, verifier

API = "/api/v1"


class RealEvidenceVerifierStandIn:
    """TEST ONLY: models a future verifier backed by evidence storage."""

    verifies_real_evidence = True

    def is_verifiable(self, evidence: Any) -> bool:
        return False


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'production.db'}")
    Base.metadata.create_all(db.engine)
    seed_staff(db)
    yield db
    db.dispose()


def _production(database: Database, *, enabled: bool, evidence_verifier: Any = None, **settings: Any) -> Any:
    return create_production_app(database, settings={"re_clean_workflow_enabled": enabled, **settings},
                                 evidence_verifier=evidence_verifier)


def test_the_workflow_is_off_by_default() -> None:
    assert make_settings().re_clean_workflow_enabled is False


def test_production_refuses_to_start_the_workflow_without_a_verifier_of_real_evidence(database: Database) -> None:
    with pytest.raises(RuntimeError, match="RE_CLEAN_WORKFLOW_ENABLED needs an evidence verifier"):
        _production(database, enabled=True, evidence_verifier=NoEvidenceStore())
    # Phase 2.9A: with no evidence storage at all, production no longer even loads its settings.
    with pytest.raises(ValueError, match="EVIDENCE_STORAGE_PROVIDER must be a real provider"):
        _production(database, enabled=True, evidence_storage_provider="none", evidence_storage_required=False)


def test_development_and_test_may_enable_the_workflow_but_still_verify_nothing(database: Database) -> None:
    app = create_app(make_settings(app_env="test", re_clean_workflow_enabled=True), database=database)
    assert isinstance(app.state.evidence_verifier, NoEvidenceStore)


def test_production_without_the_flag_serves_only_the_summary(database: Database) -> None:
    with TestClient(_production(database, enabled=False), raise_server_exceptions=False) as client:
        create = client.post(f"{API}/operations/jobs/job-1/re-clean", headers=ops(),
                             json={"issue_id": "issue-1", "scheduled_at": "2030-01-04T10:00:00+05:30"})
        assert create.status_code == 404 and create.json()["error"]["message"] != "Job not found."
        assert client.get(f"{API}/operations/quality-issues/summary", headers=ops()).json() == {
            "open": 0, "in_progress": 0, "unresolved": 0}
        assert client.get(f"{API}/operations/quality-issues/summary", headers=quality()).status_code == 403
        assert client.get(f"{API}/operations/quality-issues/summary").status_code == 401
        assert client.get(f"{API}/dev/operations/quality-issues/summary", headers=ops()).status_code == 404


def test_production_with_a_real_evidence_verifier_serves_the_command_to_operations_only(
        database: Database) -> None:
    app = _production(database, enabled=True, evidence_verifier=RealEvidenceVerifierStandIn())
    body = {"issue_id": "issue-1", "scheduled_at": "2030-01-04T10:00:00+05:30"}
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post(f"{API}/operations/jobs/job-1/re-clean", json=body).status_code == 401
        assert client.post(f"{API}/operations/jobs/job-1/re-clean", headers=quality(), json=body).status_code == 403
        found = client.post(f"{API}/operations/jobs/job-1/re-clean", headers=ops(), json=body)
        assert found.status_code == 404 and found.json()["error"]["message"] == "Job not found."  # the route ran
        assert client.post(f"{API}/operations/jobs/job-1/re-clean", headers=ops(),
                           json={**body, "worker_id": "w-1"}).status_code == 422
        assert client.post(f"{API}/dev/operations/jobs/job-1/re-clean", headers=ops(), json=body).status_code == 404
