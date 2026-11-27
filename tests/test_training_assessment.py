"""Module 28: training -> assessment -> qualification approval.

Seed: w-1001 (vendor) has `course-electrical-safety` NOT_STARTED and no
electrical skill/qualification; w-2002 (employee) has `course-cleaning-sop`
NOT_STARTED and no cleaning skill/qualification. w-1001 already holds an
approved cleaning qualification. job-1005 is a ready-for-dispatch Cleaning
job."""

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.clock import get_now
from app.db.session import Database
from app.eligibility.models import WorkerQualification
from app.training.models import TrainingAssessment, WorkerTrainingAssignment
from app.workers.models import Worker
from tests.conftest import EMPLOYEE, VENDOR, bearer, schedule_every_day

TRAINING = "/api/v1/worker/training"
OPS = bearer("dev-operations:ops-1")
A1 = "training-w-1001-course-electrical-safety"  # w-1001
A2 = "training-w-2002-course-cleaning-sop"  # w-2002
PREVIEW = "/api/v1/dev/dispatch/jobs/job-1005/preview"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clock(api: TestClient, seeded_database: Database) -> None:
    _at(api, NOW)
    schedule_every_day(seeded_database, "w-1001", "w-2002")


def _at(api: TestClient, when: datetime) -> None:
    api.app.dependency_overrides[get_now] = lambda: when  # type: ignore[attr-defined]


def _assess(api: TestClient, assignment_id: str, result: str, headers: dict[str, str] = OPS,
            **extra: Any) -> Any:
    return api.post(f"/api/v1/dev/operations/training/{assignment_id}/assessment", headers=headers,
                    json={"result": result, **extra})


def _assign(api: TestClient, worker_id: str, course_id: str, headers: dict[str, str] = OPS) -> Any:
    return api.post(f"/api/v1/dev/operations/workers/{worker_id}/training", headers=headers,
                    json={"course_id": course_id})


def _train(api: TestClient, assignment_id: str, headers: dict[str, str] = VENDOR) -> dict[str, Any]:
    """The worker's whole legitimate path: start, progress to 100, complete."""
    assert api.post(f"{TRAINING}/{assignment_id}/start", headers=headers).status_code == 200
    assert api.put(f"{TRAINING}/{assignment_id}/progress", headers=headers,
                   json={"progress_percent": 100}).status_code == 200
    response = api.post(f"{TRAINING}/{assignment_id}/complete", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _grant_skill(api: TestClient, worker_id: str, service_id: str) -> None:
    response = api.put(f"/api/v1/dev/operations/workers/{worker_id}/skills/{quote(service_id)}", headers=OPS,
                       json={"level": "basic", "status": "active"})
    assert response.status_code == 200, response.text


def _eligibility(api: TestClient, service_id: str, headers: dict[str, str] = VENDOR) -> dict[str, Any]:
    return api.get(f"/api/v1/worker/eligibility/{quote(service_id)}", headers=headers).json()


def _qualification(db: Database, worker_id: str, service_id: str) -> WorkerQualification | None:
    with db.session_factory() as session:
        return session.scalar(select(WorkerQualification).where(
            WorkerQualification.worker_id == worker_id, WorkerQualification.service_id == service_id))


def _assignment(db: Database, assignment_id: str) -> WorkerTrainingAssignment:
    with db.session_factory() as session:
        row = session.get(WorkerTrainingAssignment, assignment_id)
        assert row is not None
        return row


def _assessment_count(db: Database) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(TrainingAssessment)) or 0


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.replace(tzinfo=value.tzinfo or UTC)


# --- Authentication / ownership ----------------------------------------------------------

WORKER_CALLS = [
    ("get", TRAINING, None),
    ("get", f"{TRAINING}/{A1}", None),
    ("post", f"{TRAINING}/{A1}/start", None),
    ("put", f"{TRAINING}/{A1}/progress", {"progress_percent": 10}),
    ("post", f"{TRAINING}/{A1}/complete", None),
]


@pytest.mark.parametrize(("method", "path", "body"), WORKER_CALLS)
@pytest.mark.parametrize("token", [None, "dev-operations:ops-1", "dev-customer:job-1001", "dev-quality:qa-1",
                                   "dev:w-1001:employee"])
def test_worker_training_routes_need_a_worker_token(api: TestClient, method: str, path: str, body: Any,
                                                    token: str | None) -> None:
    headers = bearer(token) if token else {}
    kwargs = {"json": body} if body is not None else {}
    assert getattr(api, method)(path, headers=headers, **kwargs).status_code == 401


@pytest.mark.parametrize(("method", "path", "body"), WORKER_CALLS)
def test_an_inactive_worker_can_still_do_their_training(api: TestClient, seeded_database: Database, method: str,
                                                    path: str, body: Any) -> None:
    """T-M2b (contract S1): training is gate 5 and comes BEFORE activation (gate 6), so the training routes must serve a
    partner who is not active yet (they used to answer 403 `worker_inactive`). Every other worker route still does
    (`tests/test_t_m2b_gates.py`, the other worker route tests)."""
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, "w-1001").active = False  # type: ignore[union-attr]
    kwargs = {"json": body} if body is not None else {}
    status = getattr(api, method)(path, headers=VENDOR, **kwargs).status_code
    assert status not in (401, 403), (method, path, status)  # reachable (a 409 for a step out of order is fine)


def test_worker_lists_only_their_own_assignments(api: TestClient) -> None:
    [mine] = api.get(TRAINING, headers=VENDOR).json()["items"]
    assert (mine["id"], mine["worker_id"], mine["course_id"], mine["service_id"], mine["status"],
            mine["progress_percent"], mine["assessment_required"], mine["latest_assessment"]) == (
        A1, "w-1001", "course-electrical-safety", "electrical", "not_started", 0, True, None)
    assert [a["id"] for a in api.get(TRAINING, headers=EMPLOYEE).json()["items"]] == [A2]
    assert api.get(TRAINING, headers=VENDOR, params={"worker_id": "w-2002"}).json()["items"][0]["id"] == A1


def test_worker_gets_their_own_assignment(api: TestClient) -> None:
    body = api.get(f"{TRAINING}/{A1}", headers=VENDOR).json()
    assert (body["id"], body["status"], body["started_at"], body["completed_at"]) == (A1, "not_started", None, None)


@pytest.mark.parametrize(("method", "suffix", "body"), [
    ("get", "", None), ("post", "/start", None), ("put", "/progress", {"progress_percent": 50}),
    ("post", "/complete", None)])
def test_another_workers_assignment_is_forbidden(api: TestClient, seeded_database: Database, method: str,
                                                 suffix: str, body: Any) -> None:
    kwargs = {"json": body} if body is not None else {}
    response = getattr(api, method)(f"{TRAINING}/{A2}{suffix}", headers=VENDOR, **kwargs)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "forbidden")
    assert _assignment(seeded_database, A2).status == "not_started"


@pytest.mark.parametrize(("method", "suffix", "body"), [
    ("get", "", None), ("post", "/start", None), ("put", "/progress", {"progress_percent": 50}),
    ("post", "/complete", None)])
def test_unknown_assignment_is_404(api: TestClient, method: str, suffix: str, body: Any) -> None:
    kwargs = {"json": body} if body is not None else {}
    assert getattr(api, method)(f"{TRAINING}/nope{suffix}", headers=VENDOR, **kwargs).status_code == 404


# --- Worker lifecycle -------------------------------------------------------------------------


def test_valid_worker_lifecycle(api: TestClient, seeded_database: Database) -> None:
    started = api.post(f"{TRAINING}/{A1}/start", headers=VENDOR).json()
    assert (started["status"], datetime.fromisoformat(started["started_at"])) == ("in_progress", NOW)
    for progress in (40, 20, 100):  # the worker owns their progress value
        body = api.put(f"{TRAINING}/{A1}/progress", headers=VENDOR, json={"progress_percent": progress}).json()
        assert (body["status"], body["progress_percent"]) == ("in_progress", progress)
    _at(api, NOW + timedelta(hours=1))
    done = api.post(f"{TRAINING}/{A1}/complete", headers=VENDOR).json()
    assert done["status"] == "assessment_required"
    assert datetime.fromisoformat(done["completed_at"]) == NOW + timedelta(hours=1)
    assert datetime.fromisoformat(done["assessment_ready_at"]) == NOW + timedelta(hours=1)
    assert _assignment(seeded_database, A1).status == "assessment_required"


@pytest.mark.parametrize(("setup", "method", "suffix", "body"), [
    ([], "put", "/progress", {"progress_percent": 10}),  # not started
    ([], "post", "/complete", None),  # not started
    (["start"], "post", "/start", None),  # already started
    (["start"], "post", "/complete", None),  # progress < 100
    (["start", "full", "complete"], "post", "/complete", None),  # already completed
    (["start", "full", "complete"], "put", "/progress", {"progress_percent": 50}),
    (["start", "full", "complete"], "post", "/start", None),
])
def test_invalid_worker_transitions_are_409(api: TestClient, seeded_database: Database, setup: list[str],
                                            method: str, suffix: str, body: Any) -> None:
    steps = {"start": ("post", "/start", None), "full": ("put", "/progress", {"progress_percent": 100}),
             "complete": ("post", "/complete", None)}
    for step in setup:
        m, s, b = steps[step]
        assert getattr(api, m)(f"{TRAINING}/{A1}{s}", headers=VENDOR, **({"json": b} if b else {})).status_code == 200
    before = _assignment(seeded_database, A1).status
    kwargs = {"json": body} if body is not None else {}
    response = getattr(api, method)(f"{TRAINING}/{A1}{suffix}", headers=VENDOR, **kwargs)
    assert (response.status_code, response.json()["error"]["code"]) == (409, "conflict")
    assert response.json()["error"]["details"] == {"current_status": before}
    assert _assignment(seeded_database, A1).status == before


@pytest.mark.parametrize("body", [{}, {"progress_percent": 101}, {"progress_percent": -1},
                                  {"progress_percent": "lots"}, {"progress_percent": 50, "status": "approved"},
                                  {"progress_percent": 50, "worker_id": "w-2002"}])
def test_invalid_progress_is_422(api: TestClient, body: dict[str, Any]) -> None:
    api.post(f"{TRAINING}/{A1}/start", headers=VENDOR)
    assert api.put(f"{TRAINING}/{A1}/progress", headers=VENDOR, json=body).status_code == 422


@pytest.mark.parametrize(("method", "suffix"), [("post", "/approve"), ("post", "/assessment"),
                                                ("put", "/status"), ("patch", ""), ("delete", "")])
def test_workers_have_no_approval_route(api: TestClient, method: str, suffix: str) -> None:
    kwargs = {} if method == "delete" else {"json": {"status": "approved", "result": "pass"}}
    assert getattr(api, method)(f"{TRAINING}/{A1}{suffix}", headers=VENDOR, **kwargs).status_code in (404, 405)


# --- Completion gate --------------------------------------------------------------------------


def test_completion_does_not_approve_the_qualification(api: TestClient, seeded_database: Database) -> None:
    _grant_skill(api, "w-1001", "electrical")
    assert _eligibility(api, "electrical")["status"] == "training_required"
    done = _train(api, A1)
    assert done["status"] == "assessment_required"
    assert _qualification(seeded_database, "w-1001", "electrical") is None
    assert "electrical" not in {q["service_id"] for q in api.get("/api/v1/worker/qualifications",
                                                                 headers=VENDOR).json()["items"]}
    body = _eligibility(api, "electrical")
    assert (body["status"], body["qualification_status"]) == ("training_required", None)


def test_completion_leaves_an_existing_qualification_untouched(api: TestClient, seeded_database: Database) -> None:
    _grant_skill(api, "w-1001", "electrical")
    api.put("/api/v1/dev/operations/workers/w-1001/qualifications/electrical", headers=OPS,
            json={"status": "in_progress"})
    _train(api, A1)
    qualification = _qualification(seeded_database, "w-1001", "electrical")
    assert qualification is not None
    assert (qualification.status, qualification.approved_at) == ("in_progress", None)
    assert _eligibility(api, "electrical")["status"] == "training_required"


# --- Assessment access / validation -----------------------------------------------------------


@pytest.mark.parametrize("token", ["dev:w-1001:vendor_worker", "dev:w-2002:employee", "dev-customer:job-1001",
                                   "dev-quality:qa-1"])
def test_only_operations_can_assess(api: TestClient, seeded_database: Database, token: str) -> None:
    _train(api, A1)
    response = _assess(api, A1, "pass", headers=bearer(token))
    assert (response.status_code, response.json()["error"]["code"]) == (403, "forbidden")
    assert _assignment(seeded_database, A1).status == "assessment_required"
    assert _qualification(seeded_database, "w-1001", "electrical") is None
    assert _assessment_count(seeded_database) == 0


def test_assessment_needs_a_token(api: TestClient) -> None:
    _train(api, A1)
    assert _assess(api, A1, "pass", headers={}).status_code == 401


def test_unknown_assignment_assessment_is_404(api: TestClient) -> None:
    response = _assess(api, "nope", "pass")
    assert (response.status_code, response.json()["error"]["code"]) == (404, "not_found")


@pytest.mark.parametrize("steps", [[], ["start"], ["start", "full"]])
def test_assessing_before_completion_is_422(api: TestClient, seeded_database: Database, steps: list[str]) -> None:
    if "start" in steps:
        api.post(f"{TRAINING}/{A1}/start", headers=VENDOR)
    if "full" in steps:
        api.put(f"{TRAINING}/{A1}/progress", headers=VENDOR, json={"progress_percent": 100})
    response = _assess(api, A1, "pass")
    assert (response.status_code, response.json()["error"]["code"]) == (422, "validation")
    assert _qualification(seeded_database, "w-1001", "electrical") is None
    assert _assessment_count(seeded_database) == 0


@pytest.mark.parametrize("first", ["pass", "fail"])
def test_an_assessed_training_cannot_be_assessed_again(api: TestClient, first: str) -> None:
    _train(api, A1)
    assert _assess(api, A1, first).status_code == 200
    for result in ("pass", "fail"):
        assert _assess(api, A1, result).status_code == 422


@pytest.mark.parametrize("body", [{}, {"result": "maybe"}, {"result": "PASS"}, {"result": "pass", "status": "approved"},
                                  {"result": "pass", "notes": "x" * 1001}])
def test_invalid_assessment_body_is_422(api: TestClient, seeded_database: Database, body: dict[str, Any]) -> None:
    _train(api, A1)
    response = api.post(f"/api/v1/dev/operations/training/{A1}/assessment", headers=OPS, json=body)
    assert response.status_code == 422
    assert _assignment(seeded_database, A1).status == "assessment_required"


# --- PASS ---------------------------------------------------------------------------------------


def test_pass_approves_training_and_qualification_together(api: TestClient, seeded_database: Database) -> None:
    _grant_skill(api, "w-1001", "electrical")
    _train(api, A1)
    _at(api, NOW + timedelta(days=1))
    response = _assess(api, A1, "pass", notes="  Practical assessment passed.  ")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["assignment"]["status"] == "approved"
    assert (body["assessment"]["result"], body["assessment"]["assessed_by"], body["assessment"]["notes"]) == (
        "pass", "ops-1", "Practical assessment passed.")
    assert (body["qualification"]["service_id"], body["qualification"]["status"]) == ("electrical", "approved")
    assert datetime.fromisoformat(body["qualification"]["approved_at"]) == NOW + timedelta(days=1)

    # Persisted together.
    assert _assignment(seeded_database, A1).status == "approved"
    qualification = _qualification(seeded_database, "w-1001", "electrical")
    assert qualification is not None and qualification.status == "approved"
    assert _utc(qualification.approved_at) == NOW + timedelta(days=1)

    # The worker sees the result (not who assessed) and is now eligible.
    seen = api.get(f"{TRAINING}/{A1}", headers=VENDOR).json()
    assert seen["status"] == "approved"
    assert seen["latest_assessment"]["result"] == "pass" and "assessed_by" not in seen["latest_assessment"]
    assert _eligibility(api, "electrical")["status"] == "eligible"


def test_pass_updates_an_existing_qualification_record(api: TestClient, seeded_database: Database) -> None:
    api.put("/api/v1/dev/operations/workers/w-1001/qualifications/electrical", headers=OPS,
            json={"status": "assessment_required"})
    before = _qualification(seeded_database, "w-1001", "electrical")
    _train(api, A1)
    _assess(api, A1, "pass")
    after = _qualification(seeded_database, "w-1001", "electrical")
    assert before is not None and after is not None
    assert (after.id, after.status) == (before.id, "approved")
    with seeded_database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(WorkerQualification).where(
            WorkerQualification.worker_id == "w-1001", WorkerQualification.service_id == "electrical")) == 1


def test_pass_without_a_skill_is_still_not_eligible(api: TestClient) -> None:
    """The qualification is approved, but the Module 27 rule is unchanged:
    no skill -> NOT_ELIGIBLE."""
    _train(api, A1)
    _assess(api, A1, "pass")
    body = _eligibility(api, "electrical")
    assert (body["status"], body["qualification_status"]) == ("not_eligible", None)
    assert {q["service_id"]: q["status"] for q in api.get("/api/v1/worker/qualifications",
                                                          headers=VENDOR).json()["items"]}["electrical"] == "approved"


def test_pass_on_an_optional_course_does_not_approve_the_qualification(api: TestClient,
                                                                       seeded_database: Database) -> None:
    _grant_skill(api, "w-2002", "cleaning")
    assigned = _assign(api, "w-2002", "course-chemical-safety").json()
    _train(api, assigned["id"], headers=EMPLOYEE)
    body = _assess(api, assigned["id"], "pass").json()
    assert (body["assignment"]["status"], body["qualification"]) == ("approved", None)
    assert _qualification(seeded_database, "w-2002", "cleaning") is None
    assert _eligibility(api, "cleaning", headers=EMPLOYEE)["status"] == "training_required"


def test_pass_is_atomic(api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """If the qualification write fails, the training approval and the
    assessment row are rolled back with it."""
    import app.training.service as training_service

    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("qualification write failed")

    monkeypatch.setattr(training_service, "set_qualification", broken)
    _train(api, A1)
    response = _assess(api, A1, "pass")
    assert response.status_code == 500
    assert _assignment(seeded_database, A1).status == "assessment_required"
    assert _assessment_count(seeded_database) == 0
    assert _qualification(seeded_database, "w-1001", "electrical") is None


# --- FAIL ---------------------------------------------------------------------------------------


def test_fail_requires_retraining_and_approves_nothing(api: TestClient, seeded_database: Database) -> None:
    _grant_skill(api, "w-1001", "electrical")
    _train(api, A1)
    body = _assess(api, A1, "fail", notes="Unsafe isolation procedure.").json()
    assert (body["assignment"]["status"], body["assessment"]["result"], body["qualification"]) == (
        "retraining_required", "fail", None)
    assert _qualification(seeded_database, "w-1001", "electrical") is None
    assert _eligibility(api, "electrical")["status"] == "training_required"
    seen = api.get(f"{TRAINING}/{A1}", headers=VENDOR).json()
    assert (seen["status"], seen["latest_assessment"]["notes"]) == ("retraining_required", "Unsafe isolation procedure.")


def test_fail_preserves_a_previously_approved_qualification(api: TestClient, seeded_database: Database) -> None:
    """No revocation rule is invented: a failed retraining cycle leaves an
    existing approval as it is (operations can revoke via Module 27)."""
    before = _qualification(seeded_database, "w-1001", "cleaning")
    assert before is not None and before.status == "approved"
    assigned = _assign(api, "w-1001", "course-cleaning-sop").json()
    _train(api, assigned["id"])
    _assess(api, assigned["id"], "fail")
    after = _qualification(seeded_database, "w-1001", "cleaning")
    assert after is not None
    assert (after.status, _utc(after.approved_at)) == ("approved", _utc(before.approved_at))
    assert _eligibility(api, "cleaning")["status"] == "eligible"


# --- Retraining ---------------------------------------------------------------------------------


def test_retraining_cycle_can_end_in_approval(api: TestClient, seeded_database: Database) -> None:
    _grant_skill(api, "w-1001", "electrical")
    _train(api, A1)
    _assess(api, A1, "fail")

    # The worker cannot restart a retraining on their own.
    assert api.post(f"{TRAINING}/{A1}/start", headers=VENDOR).status_code == 409

    _at(api, NOW + timedelta(days=2))
    reassigned = _assign(api, "w-1001", "course-electrical-safety").json()
    assert reassigned["id"] == A1  # same assignment, new cycle
    assert (reassigned["status"], reassigned["progress_percent"], reassigned["started_at"],
            reassigned["completed_at"], reassigned["assessment_ready_at"]) == ("not_started", 0, None, None, None)
    assert datetime.fromisoformat(reassigned["assigned_at"]) == NOW + timedelta(days=2)

    assert _train(api, A1)["status"] == "assessment_required"
    assert _eligibility(api, "electrical")["status"] == "training_required"
    _at(api, NOW + timedelta(days=3))
    body = _assess(api, A1, "pass").json()
    assert (body["assignment"]["status"], body["qualification"]["status"]) == ("approved", "approved")
    assert _eligibility(api, "electrical")["status"] == "eligible"
    assert _assessment_count(seeded_database) == 2  # history kept
    assert api.get(f"{TRAINING}/{A1}", headers=VENDOR).json()["latest_assessment"]["result"] == "pass"


def test_retraining_can_fail_again(api: TestClient, seeded_database: Database) -> None:
    _train(api, A1)
    _assess(api, A1, "fail")
    _assign(api, "w-1001", "course-electrical-safety")
    _train(api, A1)
    assert _assess(api, A1, "fail").json()["assignment"]["status"] == "retraining_required"
    assert _qualification(seeded_database, "w-1001", "electrical") is None


# --- Assignment (operations) ---------------------------------------------------------------------


def test_operations_assigns_a_new_course(api: TestClient) -> None:
    response = _assign(api, "w-1001", "course-ac-servicing-sop")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["worker_id"], body["service_id"], body["status"], body["progress_percent"]) == (
        "w-1001", "ac servicing", "not_started", 0)
    assert body["id"] in {a["id"] for a in api.get(TRAINING, headers=VENDOR).json()["items"]}


@pytest.mark.parametrize("steps", [[], ["start"], ["start", "full", "complete"], ["start", "full", "complete", "pass"]])
def test_only_retraining_can_be_reassigned(api: TestClient, seeded_database: Database, steps: list[str]) -> None:
    if steps:
        api.post(f"{TRAINING}/{A1}/start", headers=VENDOR)
    if "full" in steps:
        api.put(f"{TRAINING}/{A1}/progress", headers=VENDOR, json={"progress_percent": 100})
        api.post(f"{TRAINING}/{A1}/complete", headers=VENDOR)
    if "pass" in steps:
        _assess(api, A1, "pass")
    before = _assignment(seeded_database, A1).status
    response = _assign(api, "w-1001", "course-electrical-safety")
    assert (response.status_code, response.json()["error"]["code"]) == (422, "validation")
    assert _assignment(seeded_database, A1).status == before


@pytest.mark.parametrize(("worker_id", "course_id"), [("w-9999", "course-cleaning-sop"), ("w-1001", "course-nope")])
def test_assigning_unknown_worker_or_course_is_404(api: TestClient, worker_id: str, course_id: str) -> None:
    assert _assign(api, worker_id, course_id).status_code == 404


@pytest.mark.parametrize("token", ["dev:w-1001:vendor_worker", "dev-customer:job-1001", "dev-quality:qa-1"])
def test_only_operations_can_assign(api: TestClient, token: str) -> None:
    assert _assign(api, "w-1001", "course-ac-servicing-sop", headers=bearer(token)).status_code == 403


@pytest.mark.parametrize("body", [{}, {"course_id": ""}, {"course_id": "course-ac-servicing-sop", "status": "approved"}])
def test_invalid_assign_body_is_422(api: TestClient, body: dict[str, Any]) -> None:
    assert api.post("/api/v1/dev/operations/workers/w-1001/training", headers=OPS, json=body).status_code == 422


# --- Dispatch reads the result; availability/capacity untouched --------------------------------


def _candidate(api: TestClient, worker_id: str) -> dict[str, Any]:
    return {c["worker_id"]: c for c in api.post(PREVIEW, headers=OPS).json()["candidates"]}[worker_id]


def test_dispatch_consumes_the_approved_qualification(api: TestClient) -> None:
    _grant_skill(api, "w-2002", "cleaning")
    before = _candidate(api, "w-2002")
    assert before["exclusion_reasons"] == ["training_required"]

    _train(api, A2, headers=EMPLOYEE)
    assert _candidate(api, "w-2002")["exclusion_reasons"] == ["training_required"]  # completion is not approval

    _assess(api, A2, "pass")
    after = _candidate(api, "w-2002")
    assert (after["eligibility_status"], after["training_status"], after["exclusion_reasons"]) == (
        "eligible", "approved", [])
    for key in ("availability_status", "is_available", "max_capacity", "current_workload", "has_capacity"):
        assert after[key] == before[key]  # Module 26 state untouched
