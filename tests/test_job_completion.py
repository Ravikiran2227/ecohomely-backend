"""Module 23: the completion flow, backend-authoritative.

IN_PROGRESS -> CHECKLIST_COMPLETED -> EVIDENCE_SUBMITTED -> (customer)
CUSTOMER_CONFIRMATION -> QUALITY_REVIEW -> (quality) COMPLETED | RE_CLEAN_REQUIRED
"""

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.core.clock import get_now
from app.db.session import Database
from app.jobs import completion
from app.jobs.completion_models import (
    CustomerConfirmation, JobChecklistItem, JobEvidence, QualityIssue, QualityReview,
)
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from tests.conftest import EMPLOYEE, VENDOR, bearer

JOBS = "/api/v1/worker/jobs"
JOB = "job-1001"  # Cleaning, assigned to the vendor w-1001
CUSTOMER = bearer(f"dev-customer:{JOB}")
QUALITY = bearer("dev-quality:qa-1")
CONFIRM_URL = f"/api/v1/dev/customer/jobs/{JOB}/confirmation"
REVIEW_URL = f"/api/v1/dev/quality/jobs/{JOB}/review"

# The server's Cleaning catalog: clean-1..4 required, clean-5 optional.
REQUIRED = ["clean-1", "clean-2", "clean-3", "clean-4"]
FULL_CHECKLIST = {"items": [{"item_id": i, "completed": True} for i in REQUIRED]}
EVIDENCE = {"items": [
    {"type": "before", "reference": f"mock://evidence/{JOB}/1.jpg"},
    {"type": "after", "reference": f"mock://evidence/{JOB}/2.jpg", "note": "Kitchen done"},
]}


def _set_status(db: Database, status: JobStatus, job_id: str = JOB) -> None:
    with db.session_factory() as session, session.begin():
        session.get(Job, job_id).status = status.value  # type: ignore[union-attr]


def _job(db: Database, job_id: str = JOB) -> Job:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        return job


def _rows(db: Database, model: Any) -> list[Any]:
    with db.session_factory() as session:
        return list(session.scalars(select(model).where(model.job_id == JOB)).all())


def _code(response) -> str:  # type: ignore[no-untyped-def]
    return response.json()["error"]["code"]


def _to_evidence_submitted(api: TestClient, db: Database) -> None:
    _set_status(db, JobStatus.IN_PROGRESS)
    assert api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json=FULL_CHECKLIST).status_code == 200
    assert api.post(f"{JOBS}/{JOB}/evidence", headers=VENDOR, json=EVIDENCE).status_code == 200


def _to_quality_review(api: TestClient, db: Database) -> None:
    _to_evidence_submitted(api, db)
    assert api.post(CONFIRM_URL, headers=CUSTOMER, json={"decision": "confirmed"}).status_code == 200


# --- Happy paths ------------------------------------------------------------


def test_full_completion_flow_to_completed(api: TestClient, seeded_database: Database) -> None:
    fixed = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    api.app.dependency_overrides[get_now] = lambda: fixed  # type: ignore[attr-defined]
    _set_status(seeded_database, JobStatus.IN_PROGRESS)

    before = api.get(f"{JOBS}/{JOB}/checklist", headers=VENDOR).json()
    assert before["submitted"] is False
    assert [i["id"] for i in before["items"]] == [*REQUIRED, "clean-5"]
    assert [i["is_required"] for i in before["items"]] == [True, True, True, True, False]

    body = {"items": [*FULL_CHECKLIST["items"], {"item_id": "clean-5", "completed": False, "notes": " n/a "}]}
    response = api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["job"]["status"] == "checklist_completed"
    checklist = response.json()["checklist"]
    assert checklist["submitted"] is True
    assert checklist["items"][-1] == {
        "id": "clean-5", "title": "Wipe down kitchen counters", "instruction": None, "is_required": False,
        "is_completed": False, "completed_at": None, "notes": "n/a",
    }
    assert api.get(f"{JOBS}/{JOB}/checklist", headers=VENDOR).json() == checklist

    response = api.post(f"{JOBS}/{JOB}/evidence", headers=VENDOR, json=EVIDENCE)
    assert response.status_code == 200, response.text
    assert response.json()["job"]["status"] == "evidence_submitted"
    assert {e["type"] for e in response.json()["evidence"]} == {"before", "after"}
    assert all(e["worker_id"] == "w-1001" for e in response.json()["evidence"])
    assert len(api.get(f"{JOBS}/{JOB}/evidence", headers=VENDOR).json()["items"]) == 2
    pending = api.get(f"{JOBS}/{JOB}/customer-confirmation", headers=VENDOR).json()["confirmation"]
    assert pending["status"] == "pending" and pending["customer_name"] == "Priya Verma"

    response = api.post(CONFIRM_URL, headers=CUSTOMER, json={"decision": "confirmed"})
    assert response.status_code == 200, response.text
    # Entering review is the automatic system step after confirmation.
    assert response.json()["job"]["status"] == "quality_review"
    assert response.json()["confirmation"]["status"] == "confirmed"
    review = api.get(f"{JOBS}/{JOB}/quality-review", headers=VENDOR).json()
    assert review["review"]["status"] == "pending" and review["issues"] == []

    response = api.post(REVIEW_URL, headers=QUALITY, json={"result": "passed", "reason": "Spotless"})
    assert response.status_code == 200, response.text
    assert response.json()["job"]["status"] == "completed"
    assert response.json()["review"]["status"] == "passed"
    assert response.json()["review"]["reviewer_id"] == "qa-1"
    assert response.json()["issue"] is None

    job = _job(seeded_database)
    assert job.status == "completed"
    assert job.checklist_completed_at is not None and job.evidence_submitted_at is not None
    [stored] = _rows(seeded_database, QualityReview)
    assert stored.status == "passed" and stored.reviewed_at is not None
    assert len(_rows(seeded_database, JobChecklistItem)) == 5
    assert len(_rows(seeded_database, JobEvidence)) == 2


def test_quality_failure_requires_a_reason_and_raises_a_linked_issue(
    api: TestClient, seeded_database: Database
) -> None:
    _to_quality_review(api, seeded_database)

    for body in ({"result": "failed"}, {"result": "failed", "reason": "   "}):
        response = api.post(REVIEW_URL, headers=QUALITY, json=body)
        assert response.status_code == 422 and _code(response) == "validation"
    assert _job(seeded_database).status == "quality_review"

    response = api.post(REVIEW_URL, headers=QUALITY,
                        json={"result": "failed", "reason": "Streaks left on kitchen windows"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["job"]["status"] == "re_clean_required"
    assert data["issue"]["issue_type"] == "re_clean_required"
    assert data["issue"]["status"] == "open"
    assert data["issue"]["description"] == "Streaks left on kitchen windows"
    assert data["review"]["status"] == "failed"
    assert data["review"]["issue_id"] == data["issue"]["id"]
    assert data["review"]["note"] == "Streaks left on kitchen windows"

    seen = api.get(f"{JOBS}/{JOB}/quality-review", headers=VENDOR).json()
    assert seen["review"]["status"] == "failed"
    assert [i["id"] for i in seen["issues"]] == [data["issue"]["id"]]


def test_customer_decline_keeps_the_job_and_requires_a_reason(api: TestClient, seeded_database: Database) -> None:
    _to_evidence_submitted(api, seeded_database)

    for body in ({"decision": "declined"}, {"decision": "declined", "reason": "  "}):
        response = api.post(CONFIRM_URL, headers=CUSTOMER, json=body)
        assert response.status_code == 422

    response = api.post(CONFIRM_URL, headers=CUSTOMER,
                        json={"decision": "declined", "reason": "Missed the balcony window"})
    assert response.status_code == 200, response.text
    assert response.json()["job"]["status"] == "evidence_submitted"
    assert response.json()["confirmation"]["status"] == "declined"
    assert response.json()["confirmation"]["note"] == "Missed the balcony window"
    assert _rows(seeded_database, QualityReview) == []

    # As in the app, the customer may still confirm afterwards.
    response = api.post(CONFIRM_URL, headers=CUSTOMER, json={"decision": "confirmed"})
    assert response.status_code == 200
    assert response.json()["job"]["status"] == "quality_review"


def test_reads_never_change_state(api: TestClient, seeded_database: Database) -> None:
    """Opening Job Details only reads: no transition, no review requested."""
    _to_evidence_submitted(api, seeded_database)
    before = _job(seeded_database)
    for path in ("", "/checklist", "/evidence", "/customer-confirmation", "/quality-review"):
        assert api.get(f"{JOBS}/{JOB}{path}", headers=VENDOR).status_code == 200
    after = _job(seeded_database)
    assert (after.status, after.updated_at) == (before.status, before.updated_at)
    assert _rows(seeded_database, QualityReview) == []


def test_reads_before_anything_is_submitted(api: TestClient) -> None:
    assert api.get(f"{JOBS}/{JOB}/evidence", headers=VENDOR).json() == {"items": []}
    assert api.get(f"{JOBS}/{JOB}/customer-confirmation", headers=VENDOR).json() == {"confirmation": None}
    assert api.get(f"{JOBS}/{JOB}/quality-review", headers=VENDOR).json() == {"review": None, "issues": []}


# --- Checklist validation -----------------------------------------------------


@pytest.mark.parametrize(
    ("items", "problem", "expected"),
    [
        ([{"item_id": i, "completed": True} for i in REQUIRED[:3]], "incomplete_required_items", ["clean-4"]),
        ([*({"item_id": i, "completed": True} for i in REQUIRED[:3]), {"item_id": "clean-4", "completed": False}],
         "incomplete_required_items", ["clean-4"]),
        ([*FULL_CHECKLIST["items"], {"item_id": "elec-1", "completed": True}], "unknown_items", ["elec-1"]),
        ([*FULL_CHECKLIST["items"], {"item_id": "clean-1", "completed": True}], "duplicate_items", ["clean-1"]),
    ],
)
def test_checklist_is_validated_against_the_server_catalog(
    api: TestClient, seeded_database: Database, items: list[dict[str, Any]], problem: str, expected: list[str]
) -> None:
    _set_status(seeded_database, JobStatus.IN_PROGRESS)
    response = api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json={"items": items})
    assert response.status_code == 422 and _code(response) == "validation"
    assert response.json()["error"]["details"][problem] == expected
    assert _job(seeded_database).status == "in_progress"
    assert _rows(seeded_database, JobChecklistItem) == []


@pytest.mark.parametrize(
    "body",
    [None, {}, {"items": []}, {"all_complete": True}, {"items": [{"item_id": "clean-1"}]},
     {"items": FULL_CHECKLIST["items"], "all_complete": True}],
)
def test_malformed_checklist_payload_is_422(api: TestClient, seeded_database: Database, body: object) -> None:
    """There is no client "all complete" flag to trust."""
    _set_status(seeded_database, JobStatus.IN_PROGRESS)
    response = api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json=body)
    assert response.status_code == 422
    assert _job(seeded_database).status == "in_progress"


# --- Evidence validation ------------------------------------------------------


@pytest.mark.parametrize(
    ("types", "missing"),
    [(["after"], ["before"]), (["before", "other"], ["after"]), (["other"], ["before", "after"])],
)
def test_evidence_needs_before_and_after(
    api: TestClient, seeded_database: Database, types: list[str], missing: list[str]
) -> None:
    _set_status(seeded_database, JobStatus.IN_PROGRESS)
    api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json=FULL_CHECKLIST)
    body = {"items": [{"type": t, "reference": f"mock://{t}"} for t in types]}
    response = api.post(f"{JOBS}/{JOB}/evidence", headers=VENDOR, json=body)
    assert response.status_code == 422
    assert response.json()["error"]["details"] == {"missing_evidence": missing}
    assert _job(seeded_database).status == "checklist_completed"
    assert _rows(seeded_database, JobEvidence) == []
    assert _rows(seeded_database, CustomerConfirmation) == []


@pytest.mark.parametrize(
    "items",
    [[], [{"type": "before", "reference": "  "}], [{"type": "selfie", "reference": "mock://x"}],
     [{"type": "before"}], [{"type": "before", "reference": "mock://x", "worker_id": "w-2002"}]],
)
def test_malformed_evidence_payload_is_422(api: TestClient, seeded_database: Database, items: object) -> None:
    _set_status(seeded_database, JobStatus.CHECKLIST_COMPLETED)
    response = api.post(f"{JOBS}/{JOB}/evidence", headers=VENDOR, json={"items": items})
    assert response.status_code == 422


def test_evidence_requires_a_completed_stored_checklist(api: TestClient, seeded_database: Database) -> None:
    """Even if the status says CHECKLIST_COMPLETED, the server re-checks the
    stored checklist rather than trusting the status alone."""
    _set_status(seeded_database, JobStatus.CHECKLIST_COMPLETED)
    response = api.post(f"{JOBS}/{JOB}/evidence", headers=VENDOR, json=EVIDENCE)
    assert response.status_code == 409
    assert _job(seeded_database).status == "checklist_completed"


# --- Transitions, auth and ownership -----------------------------------------


@pytest.mark.parametrize(
    ("current", "path", "body"),
    [
        (JobStatus.ACCEPTED, "checklist", FULL_CHECKLIST),
        (JobStatus.CHECKLIST_COMPLETED, "checklist", FULL_CHECKLIST),  # no resubmission
        (JobStatus.IN_PROGRESS, "evidence", EVIDENCE),  # checklist first
        (JobStatus.EVIDENCE_SUBMITTED, "evidence", EVIDENCE),
        (JobStatus.COMPLETED, "checklist", FULL_CHECKLIST),
    ],
)
def test_invalid_worker_transitions_are_409(
    api: TestClient, seeded_database: Database, current: JobStatus, path: str, body: object
) -> None:
    _set_status(seeded_database, current)
    response = api.post(f"{JOBS}/{JOB}/{path}", headers=VENDOR, json=body)
    assert response.status_code == 409 and _code(response) == "conflict"
    assert _job(seeded_database).status == current.value


@pytest.mark.parametrize(
    ("current", "url", "headers", "body"),
    [
        (JobStatus.IN_PROGRESS, CONFIRM_URL, CUSTOMER, {"decision": "confirmed"}),
        (JobStatus.QUALITY_REVIEW, CONFIRM_URL, CUSTOMER, {"decision": "confirmed"}),
        (JobStatus.EVIDENCE_SUBMITTED, REVIEW_URL, QUALITY, {"result": "passed"}),
        (JobStatus.CUSTOMER_CONFIRMATION, REVIEW_URL, QUALITY, {"result": "passed"}),
        (JobStatus.COMPLETED, REVIEW_URL, QUALITY, {"result": "failed", "reason": "x"}),
    ],
)
def test_invalid_decision_transitions_are_409(
    api: TestClient, seeded_database: Database, current: JobStatus, url: str, headers: dict[str, str],
    body: object,
) -> None:
    _set_status(seeded_database, current)
    response = api.post(url, headers=headers, json=body)
    assert response.status_code == 409
    assert _job(seeded_database).status == current.value


def test_decisions_cannot_be_made_twice(api: TestClient, seeded_database: Database) -> None:
    _to_quality_review(api, seeded_database)
    assert api.post(CONFIRM_URL, headers=CUSTOMER, json={"decision": "declined", "reason": "late"}).status_code == 409
    assert api.post(REVIEW_URL, headers=QUALITY, json={"result": "passed"}).status_code == 200
    response = api.post(REVIEW_URL, headers=QUALITY, json={"result": "failed", "reason": "changed my mind"})
    assert response.status_code == 409
    assert _job(seeded_database).status == "completed"
    assert _rows(seeded_database, QualityIssue) == []


WORKER_ENDPOINTS = [
    ("get", "checklist", None), ("post", "checklist", FULL_CHECKLIST),
    ("get", "evidence", None), ("post", "evidence", EVIDENCE),
    ("get", "customer-confirmation", None), ("get", "quality-review", None),
]


@pytest.mark.parametrize(("method", "path", "body"), WORKER_ENDPOINTS)
def test_worker_endpoints_require_authentication(api: TestClient, method: str, path: str, body: object) -> None:
    kwargs = {"json": body} if method == "post" else {}
    for headers in ({}, bearer("not-a-token"), CUSTOMER, QUALITY):
        response = getattr(api, method)(f"{JOBS}/{JOB}/{path}", headers=headers, **kwargs)
        assert response.status_code == 401, (headers, response.text)


@pytest.mark.parametrize(("method", "path", "body"), WORKER_ENDPOINTS)
def test_another_workers_job_is_403_and_unknown_job_is_404(
    api: TestClient, seeded_database: Database, method: str, path: str, body: object
) -> None:
    _set_status(seeded_database, JobStatus.IN_PROGRESS)
    kwargs = {"json": body} if method == "post" else {}
    response = getattr(api, method)(f"{JOBS}/{JOB}/{path}", headers=EMPLOYEE, **kwargs)
    assert response.status_code == 403 and _code(response) == "forbidden"
    assert getattr(api, method)(f"{JOBS}/job-9999/{path}", headers=VENDOR, **kwargs).status_code == 404
    assert _job(seeded_database).status == "in_progress"


def test_workers_cannot_confirm_or_review_even_their_own_job(api: TestClient, seeded_database: Database) -> None:
    _to_evidence_submitted(api, seeded_database)
    response = api.post(CONFIRM_URL, headers=VENDOR, json={"decision": "confirmed"})
    assert response.status_code == 403 and _code(response) == "forbidden"
    _set_status(seeded_database, JobStatus.QUALITY_REVIEW)
    response = api.post(REVIEW_URL, headers=VENDOR, json={"result": "passed"})
    assert response.status_code == 403
    assert _job(seeded_database).status == "quality_review"


def test_decision_principals_are_scoped(api: TestClient, seeded_database: Database) -> None:
    _to_evidence_submitted(api, seeded_database)
    # Another job's customer, and the quality reviewer, cannot confirm.
    assert api.post(CONFIRM_URL, headers=bearer("dev-customer:job-1003"),
                    json={"decision": "confirmed"}).status_code == 403
    assert api.post(CONFIRM_URL, headers=QUALITY, json={"decision": "confirmed"}).status_code == 403
    assert _job(seeded_database).status == "evidence_submitted"
    # The customer cannot decide quality.
    _set_status(seeded_database, JobStatus.QUALITY_REVIEW)
    assert api.post(REVIEW_URL, headers=CUSTOMER, json={"result": "passed"}).status_code == 403


@pytest.mark.parametrize(("url", "body"), [(CONFIRM_URL, {"decision": "confirmed"}), (REVIEW_URL, {"result": "passed"})])
def test_decision_endpoints_require_authentication(api: TestClient, url: str, body: object) -> None:
    assert api.post(url, json=body).status_code == 401
    assert api.post(url, headers=bearer("dev-customer:"), json=body).status_code == 401


def test_decisions_on_unknown_jobs_are_404(api: TestClient) -> None:
    response = api.post("/api/v1/dev/customer/jobs/job-9999/confirmation",
                        headers=bearer("dev-customer:job-9999"), json={"decision": "confirmed"})
    assert response.status_code == 404
    response = api.post("/api/v1/dev/quality/jobs/job-9999/review", headers=QUALITY, json={"result": "passed"})
    assert response.status_code == 404


@pytest.mark.parametrize("body", [None, {}, {"decision": "maybe"}, {"decision": "confirmed", "extra": 1}])
def test_malformed_customer_decision_is_422(api: TestClient, seeded_database: Database, body: object) -> None:
    _to_evidence_submitted(api, seeded_database)
    assert api.post(CONFIRM_URL, headers=CUSTOMER, json=body).status_code == 422


@pytest.mark.parametrize("body", [None, {"result": "great"}, {"result": "failed", "reason": "x", "issue_type": "bad"}])
def test_malformed_quality_decision_is_422(api: TestClient, seeded_database: Database, body: object) -> None:
    _to_quality_review(api, seeded_database)
    assert api.post(REVIEW_URL, headers=QUALITY, json=body).status_code == 422


# --- Stale / concurrent requests ---------------------------------------------


def _external_status(db: Database, status: JobStatus) -> None:
    """Simulates another request committing between our read and our write."""
    with db.session_factory() as session, session.begin():
        session.execute(update(Job).where(Job.id == JOB).values(status=status.value))


def test_concurrent_evidence_submission_is_409_and_writes_nothing(
    api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status(seeded_database, JobStatus.IN_PROGRESS)
    api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json=FULL_CHECKLIST)
    real = completion.checklist_rows

    def racing(db, job_id):  # type: ignore[no-untyped-def]
        rows = real(db, job_id)
        _external_status(seeded_database, JobStatus.EVIDENCE_SUBMITTED)
        return rows

    monkeypatch.setattr(completion, "checklist_rows", racing)
    response = api.post(f"{JOBS}/{JOB}/evidence", headers=VENDOR, json=EVIDENCE)
    assert response.status_code == 409
    assert _rows(seeded_database, JobEvidence) == []
    assert _rows(seeded_database, CustomerConfirmation) == []


def test_concurrent_customer_decision_is_409_and_does_not_overwrite(
    api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _to_evidence_submitted(api, seeded_database)
    real = completion.confirmation_for

    def racing(db, job_id):  # type: ignore[no-untyped-def]
        row = real(db, job_id)
        with seeded_database.session_factory() as other, other.begin():
            other.execute(update(CustomerConfirmation).where(CustomerConfirmation.job_id == JOB).values(
                status="declined", note="Declined first", decided_at=datetime.now(UTC)))
        return row

    monkeypatch.setattr(completion, "confirmation_for", racing)
    response = api.post(CONFIRM_URL, headers=CUSTOMER, json={"decision": "confirmed"})
    assert response.status_code == 409
    [stored] = _rows(seeded_database, CustomerConfirmation)
    assert (stored.status, stored.note) == ("declined", "Declined first")
    assert _job(seeded_database).status == "evidence_submitted"
    assert _rows(seeded_database, QualityReview) == []


def test_stale_quality_decision_is_409_and_rolls_back_the_issue(
    api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _to_quality_review(api, seeded_database)
    real = completion.review_for

    def racing(db, job_id):  # type: ignore[no-untyped-def]
        row = real(db, job_id)
        with seeded_database.session_factory() as other, other.begin():
            other.execute(update(QualityReview).where(QualityReview.job_id == JOB).values(
                status="passed", reviewed_at=datetime.now(UTC)))
            other.execute(update(Job).where(Job.id == JOB).values(status="completed"))
        return row

    monkeypatch.setattr(completion, "review_for", racing)
    response = api.post(REVIEW_URL, headers=QUALITY, json={"result": "failed", "reason": "Too late"})
    assert response.status_code == 409
    assert _job(seeded_database).status == "completed"
    assert _rows(seeded_database, QualityIssue) == []
    [review] = _rows(seeded_database, QualityReview)
    assert review.status == "passed"


def test_server_checklist_catalog_matches_the_worker_app() -> None:
    """Pinned copy of the app's `ChecklistCatalog` ids/required flags; if
    the app's catalog changes, this and `checklist_catalog.py` change too."""
    from app.jobs.checklist_catalog import template_for

    def shape(category: str) -> list[tuple[str, bool]]:
        return [(item.id, item.is_required) for item in template_for(category)]

    assert shape(" cleaning ") == [*((i, True) for i in REQUIRED), ("clean-5", False)]
    assert shape("Electrical") == [("elec-1", True), ("elec-2", True), ("elec-3", True), ("elec-4", True),
                                   ("elec-5", False)]
    assert shape("AC Servicing") == [("ac-1", True), ("ac-2", True), ("ac-3", True), ("ac-4", True),
                                     ("ac-5", False)]
    assert shape("Plumbing") == [("generic-1", True), ("generic-2", True)]
