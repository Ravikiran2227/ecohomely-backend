"""Phase 2.6: refused evidence reads are audited, and nothing else changes.

On a PRODUCTION-configured app (Azure adapter on the fake SDK, Firebase
workers, Entra staff), as in `test_evidence_access_production.py`:

- a read refused to an authenticated principal of the route's role is one
  `signed_read_denied` row on the PATH's job (reason + status only), written
  even though the request's own transaction is rolled back;
- evidence of another job leaves no trace of that other job (no evidence id,
  no row on the other job);
- an unknown job and a missing role grant are logged, not job audit rows;
- missing credentials leave no audit row;
- the responses (status, body) are exactly those of the access rules;
- a failure to write the denial audit never changes the refusal, and a
  failure to write an ISSUED read's audit never returns a link."""

import logging
from typing import Any

import pytest
from sqlalchemy import select

from app.evidence import service
from app.evidence.models import EvidenceAccessLog
from tests.production_auth import OPS_ID, QUALITY_ID, ops, quality
from tests.test_evidence_access_production import (  # noqa: F401 - `prod` and `database` are fixtures
    A, B, CUSTOMER, _access, _submitted_job, _to_review, database, prod,
)
from tests.test_evidence_lifecycle import OTHER_WORKER_ID, WORKER_ID, add_job, audit


def _denials(db: Any, job_id: str) -> list[tuple[str, str, str | None, dict[str, Any]]]:
    with db.session_factory() as session:
        return [tuple(r) for r in session.execute(  # type: ignore[misc]
            select(EvidenceAccessLog.actor_type, EvidenceAccessLog.actor_id, EvidenceAccessLog.evidence_id,
                   EvidenceAccessLog.details)
            .where(EvidenceAccessLog.job_id == job_id, EvidenceAccessLog.action == "signed_read_denied")
            .order_by(EvidenceAccessLog.id)).all()]


def test_another_workers_job_is_refused_as_before_and_audited(prod: Any) -> None:
    client, azure, db = prod
    evidence = _submitted_job(client, azure, db, "job-a")
    response = _access(client, f"/worker/jobs/job-a/evidence/{evidence[0]}/access", B)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
    assert _denials(db, "job-a") == [("worker", OTHER_WORKER_ID, None, {"reason": "not_assigned_worker",
                                                                        "status": 403})]
    assert "signed_read_issued" not in [a for a, _, _ in audit(db, "job-a")]


def test_a_reviewer_outside_the_review_scope_is_audited(prod: Any) -> None:
    client, azure, db = prod
    evidence = _submitted_job(client, azure, db, "job-a")
    response = _access(client, f"/quality/jobs/job-a/evidence/{evidence[0]}/access", quality())
    assert response.status_code == 404  # unchanged: the job is not disclosed
    assert _denials(db, "job-a") == [("quality_reviewer", QUALITY_ID, None,
                                      {"reason": "outside_review_scope", "status": 404})]


def test_evidence_of_another_job_leaves_no_trace_of_that_job(prod: Any) -> None:
    client, azure, db = prod
    evidence_a = _submitted_job(client, azure, db, "job-a")
    add_job(db, "job-b", worker_id=OTHER_WORKER_ID)
    _to_review(db, "job-b")
    before_a = audit(db, "job-a")
    for path, headers, actor in ((f"/operations/jobs/job-b/evidence/{evidence_a[0]}/access", ops(),
                                  ("operations", OPS_ID)),
                                 (f"/quality/jobs/job-b/evidence/{evidence_a[0]}/access", quality(),
                                  ("quality_reviewer", QUALITY_ID))):
        response = _access(client, path, headers)
        assert response.status_code == 404 and "job-a" not in response.text
    assert _denials(db, "job-b") == [(*actor, None, {"reason": "evidence_not_found", "status": 404})
                                     for actor in (("operations", OPS_ID), ("quality_reviewer", QUALITY_ID))]
    assert audit(db, "job-a") == before_a  # nothing recorded against the other job


def test_evidence_without_a_stored_photo_is_audited_with_its_own_id(prod: Any) -> None:
    client, azure, db = prod
    from datetime import UTC, datetime

    from app.jobs.completion_models import JobEvidence

    add_job(db, "job-m", status="evidence_submitted")
    with db.session_factory() as session, session.begin():
        session.add(JobEvidence(id="evd-mock", job_id="job-m", worker_id=WORKER_ID, evidence_type="after",
                                reference="mock://after-1", captured_at=datetime(2030, 1, 3, tzinfo=UTC)))
    response = _access(client, "/operations/jobs/job-m/evidence/evd-mock/access", ops())
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"reason": "evidence_not_viewable"}
    assert _denials(db, "job-m") == [("operations", OPS_ID, "evd-mock",
                                      {"reason": "evidence_not_viewable", "status": 409})]


def test_an_unknown_job_is_logged_but_has_no_audit_row(prod: Any, caplog: pytest.LogCaptureFixture) -> None:
    client, _, db = prod
    caplog.set_level(logging.WARNING, logger="app.evidence.access")
    response = _access(client, "/operations/jobs/no-such-job/evidence/evd-1/access", ops())
    assert response.status_code == 404
    with db.session_factory() as session:
        assert session.scalars(select(EvidenceAccessLog.id)).all() == []
    assert "reason=job_not_found" in caplog.text and f"operations:{OPS_ID}" in caplog.text


def test_role_separation_is_unchanged_and_logged_not_audited(prod: Any, caplog: pytest.LogCaptureFixture) -> None:
    client, azure, db = prod
    evidence = _submitted_job(client, azure, db, "job-a")
    _to_review(db, "job-a")
    caplog.set_level(logging.WARNING, logger="app.auth.access")
    before = audit(db, "job-a")
    assert _access(client, f"/quality/jobs/job-a/evidence/{evidence[0]}/access", ops()).status_code == 403
    assert _access(client, f"/operations/jobs/job-a/evidence/{evidence[0]}/access", quality()).status_code == 403
    for path in (f"/quality/jobs/job-a/evidence/{evidence[0]}/access",
                 f"/worker/jobs/job-a/evidence/{evidence[0]}/access"):
        assert _access(client, path, CUSTOMER).status_code == 401
        assert _access(client, path, {}).status_code == 401
    assert audit(db, "job-a") == before  # refused before any job is looked at: not job events
    assert f"principal=staff:{OPS_ID} required=quality" in caplog.text
    assert f"principal=staff:{QUALITY_ID} required=operations" in caplog.text
    assert "Bearer" not in caplog.text and "eyJ" not in caplog.text  # never a token


def test_a_failed_denial_audit_never_changes_the_refusal(prod: Any, monkeypatch: pytest.MonkeyPatch,
                                                        caplog: pytest.LogCaptureFixture) -> None:
    client, azure, db = prod
    evidence = _submitted_job(client, azure, db, "job-a")

    def broken_session(*_: Any, **__: Any) -> Any:
        raise RuntimeError("audit database unavailable")

    monkeypatch.setattr(service, "Session", broken_session)
    caplog.set_level(logging.WARNING, logger="app.evidence.access")
    response = _access(client, f"/worker/jobs/job-a/evidence/{evidence[0]}/access", B)
    assert response.status_code == 403 and response.json()["error"]["code"] == "forbidden"
    assert _denials(db, "job-a") == []
    assert "Could not record a denied signed read" in caplog.text
    # The assigned worker's own read is unaffected (its audit uses the request's transaction).
    assert _access(client, f"/worker/jobs/job-a/evidence/{evidence[0]}/access", A).status_code == 200


def test_an_issued_read_whose_audit_fails_returns_no_link(prod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, azure, db = prod
    evidence = _submitted_job(client, azure, db, "job-a")
    original = service._audit

    def failing_audit(*args: Any, **kwargs: Any) -> None:
        if kwargs.get("action") is service.AuditAction.SIGNED_READ_ISSUED:
            raise RuntimeError("audit write failed")
        original(*args, **kwargs)

    monkeypatch.setattr(service, "_audit", failing_audit)
    response = _access(client, f"/worker/jobs/job-a/evidence/{evidence[0]}/access", A)
    assert response.status_code == 500
    assert "url" not in response.text and "sig=" not in response.text
    assert "signed_read_issued" not in [a for a, _, _ in audit(db, "job-a")]


# --- Phase 2.7: further security checks -------------------------------------------------------------------------

def test_a_staff_member_with_both_grants_may_use_both_routes_and_inactive_staff_none(prod: Any) -> None:
    from tests.production_auth import BOTH_ID, BOTH_OID, INACTIVE_OID, entra_token
    from tests.conftest import bearer

    client, azure, db = prod
    evidence = _submitted_job(client, azure, db, "job-a")
    _to_review(db, "job-a")
    both, inactive = bearer(entra_token(BOTH_OID)), bearer(entra_token(INACTIVE_OID))
    for route in ("operations", "quality"):
        path = f"/{route}/jobs/job-a/evidence/{evidence[0]}/access"
        assert _access(client, path, both).status_code == 200
        assert _access(client, path, inactive).status_code == 403
    issued = [(t, i) for a, t, i in audit(db, "job-a") if a == "signed_read_issued"]
    assert issued == [("operations", BOTH_ID), ("quality_reviewer", BOTH_ID)]  # each recorded under its route's role
    assert _denials(db, "job-a") == []  # inactive staff are refused before any job is read


def test_a_worker_cannot_reach_another_jobs_evidence_through_their_own_job(prod: Any) -> None:
    client, azure, db = prod
    evidence_a = _submitted_job(client, azure, db, "job-a")
    add_job(db, "job-own")  # also assigned to worker A
    response = _access(client, f"/worker/jobs/job-own/evidence/{evidence_a[0]}/access", A)
    assert response.status_code == 404 and "job-a" not in response.text
    assert _denials(db, "job-own") == [("worker", WORKER_ID, None, {"reason": "evidence_not_found", "status": 404})]


def test_links_are_read_only_short_lived_and_never_leak(prod: Any, caplog: pytest.LogCaptureFixture) -> None:
    from datetime import UTC, datetime
    from urllib.parse import parse_qs, urlsplit

    client, azure, db = prod
    caplog.set_level(logging.DEBUG)
    evidence = _submitted_job(client, azure, db, "job-a")
    _to_review(db, "job-a")
    bodies = []
    for path, headers in ((f"/worker/jobs/job-a/evidence/{evidence[0]}/access", A),
                          (f"/operations/jobs/job-a/evidence/{evidence[0]}/access", ops()),
                          (f"/quality/jobs/job-a/evidence/{evidence[0]}/access", quality())):
        response = _access(client, path, headers)
        assert response.status_code == 200
        body = response.json()
        query = parse_qs(urlsplit(body["url"]).query)
        assert query["sp"] == ["r"]  # read only: never write, delete or list
        expires = datetime.fromisoformat(body["expires_at"])
        assert 0 < (expires - datetime.now(UTC)).total_seconds() <= 15 * 60
        bodies.append(body)
    # Refusals: no link, no storage key, no token in the response.
    for path, headers in ((f"/worker/jobs/job-a/evidence/{evidence[0]}/access", B),
                          (f"/operations/jobs/job-a/evidence/nope/access", ops())):
        refused = _access(client, path, headers)
        assert refused.status_code in (403, 404)
        assert "sig=" not in refused.text and "evidence/job-a" not in refused.text and "Bearer" not in refused.text
    # Nothing secret in logs or in the audit details.
    for body in bodies:
        assert body["url"] not in caplog.text
    assert "sig=" not in caplog.text and "incoming/" not in caplog.text and "eyJ" not in caplog.text
    with db.session_factory() as session:
        details = session.scalars(select(EvidenceAccessLog.details).where(EvidenceAccessLog.job_id == "job-a")).all()
    assert not [d for d in details if d and any(k in str(d) for k in ("http", "sig=", "evidence/job-a", "Bearer"))]


def test_verified_evidence_has_no_delete_or_overwrite_route(prod: Any) -> None:
    client, azure, db = prod
    evidence = _submitted_job(client, azure, db, "job-a")
    stored_before = {k: v for k, v in azure.blobs.items() if "/evidence/" in k} if hasattr(azure, "blobs") else None
    for method in ("DELETE", "PUT", "PATCH"):
        for path, headers in ((f"/worker/jobs/job-a/evidence/{evidence[0]}/access", A),
                              (f"/operations/jobs/job-a/evidence/{evidence[0]}/access", ops()),
                              (f"/worker/jobs/job-a/evidence", A)):
            response = client.request(method, f"/api/v1{path}", headers=headers)
            assert response.status_code in (404, 405), (method, path, response.status_code)
    if stored_before is not None:
        assert {k: v for k, v in azure.blobs.items() if "/evidence/" in k} == stored_before
    # The evidence of a submitted job cannot be replaced by submitting again.
    again = client.post(f"/api/v1/worker/jobs/job-a/evidence", headers=A, json={"items": []})
    assert again.status_code in (409, 422)
