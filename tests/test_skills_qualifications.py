"""Module 27: worker skills & qualifications. Workers read their own records
and the derived eligibility; only operations (dev-only) writes them; dispatch
reads the same persisted rows. Seed: w-1001 has active skills + approved
qualifications for cleaning and ac servicing; w-2002 for electrical and
plumbing. job-1005 is a ready-for-dispatch Cleaning job."""

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.clock import get_now
from app.db.session import Database
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.workers.models import Worker
from tests.conftest import EMPLOYEE, VENDOR, bearer, schedule_every_day

SKILLS = "/api/v1/worker/skills"
QUALIFICATIONS = "/api/v1/worker/qualifications"
ELIGIBILITY = "/api/v1/worker/eligibility"
OPS = bearer("dev-operations:ops-1")
PREVIEW = "/api/v1/dev/dispatch/jobs/job-1005/preview"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
CATALOG = ["cleaning", "electrical", "ac servicing", "plumbing"]


@pytest.fixture(autouse=True)
def _clock(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    schedule_every_day(seeded_database, "w-1001", "w-2002")


def _skill_url(worker_id: str = "w-1001", service_id: str = "cleaning") -> str:
    return f"/api/v1/dev/operations/workers/{worker_id}/skills/{quote(service_id)}"


def _qual_url(worker_id: str = "w-1001", service_id: str = "cleaning") -> str:
    return f"/api/v1/dev/operations/workers/{worker_id}/qualifications/{quote(service_id)}"


def _eligibility(api: TestClient, service_id: str = "cleaning", headers: dict[str, str] = VENDOR) -> dict[str, Any]:
    response = api.get(f"{ELIGIBILITY}/{quote(service_id)}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _clear(db: Database, worker_id: str = "w-1001", service_id: str = "cleaning") -> None:
    with db.session_factory() as session, session.begin():
        for model in (WorkerSkill, WorkerQualification):
            session.execute(delete(model).where(model.worker_id == worker_id, model.service_id == service_id))


def _candidate(api: TestClient, worker_id: str) -> dict[str, Any]:
    return {c["worker_id"]: c for c in api.post(PREVIEW, headers=OPS).json()["candidates"]}[worker_id]


# --- Authentication ---------------------------------------------------------------


@pytest.mark.parametrize("path", [SKILLS, QUALIFICATIONS, ELIGIBILITY, f"{ELIGIBILITY}/cleaning"])
def test_worker_reads_require_a_token(api: TestClient, path: str) -> None:
    assert api.get(path).status_code == 401


@pytest.mark.parametrize("token", ["dev-operations:ops-1", "dev-customer:job-1001", "dev-quality:qa-1",
                                   "dev:w-9999:employee", "dev:w-1001:employee", "garbage"])
@pytest.mark.parametrize("path", [SKILLS, QUALIFICATIONS, ELIGIBILITY])
def test_non_worker_or_mismatched_identities_are_rejected(api: TestClient, path: str, token: str) -> None:
    assert api.get(path, headers=bearer(token)).status_code == 401


@pytest.mark.parametrize("path", [SKILLS, QUALIFICATIONS, ELIGIBILITY])
def test_inactive_worker_cannot_read(api: TestClient, seeded_database: Database, path: str) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, "w-1001").active = False  # type: ignore[union-attr]
    response = api.get(path, headers=VENDOR)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "forbidden")


# --- Ownership / read-only --------------------------------------------------------


def test_each_worker_reads_only_their_own_skills(api: TestClient) -> None:
    vendor = api.get(SKILLS, headers=VENDOR).json()["items"]
    employee = api.get(SKILLS, headers=EMPLOYEE).json()["items"]
    assert {(s["worker_id"], s["service_id"]) for s in vendor} == {("w-1001", "ac servicing"), ("w-1001", "cleaning")}
    assert {(s["worker_id"], s["service_id"]) for s in employee} == {("w-2002", "electrical"), ("w-2002", "plumbing")}


def test_each_worker_reads_only_their_own_qualifications(api: TestClient) -> None:
    vendor = api.get(QUALIFICATIONS, headers=VENDOR).json()["items"]
    assert {q["worker_id"] for q in vendor} == {"w-1001"}
    assert {q["service_id"] for q in api.get(QUALIFICATIONS, headers=EMPLOYEE).json()["items"]} == {
        "electrical", "plumbing"}


def test_another_workers_id_cannot_be_supplied(api: TestClient) -> None:
    for path in (SKILLS, QUALIFICATIONS, ELIGIBILITY):
        items = api.get(path, headers=VENDOR, params={"worker_id": "w-2002"}).json()["items"]
        assert {i["worker_id"] for i in items} == {"w-1001"}
    assert api.get("/api/v1/worker/w-2002/skills", headers=VENDOR).status_code == 404


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
@pytest.mark.parametrize("path", [SKILLS, QUALIFICATIONS, ELIGIBILITY, f"{ELIGIBILITY}/cleaning"])
def test_worker_routes_are_read_only(api: TestClient, seeded_database: Database, method: str, path: str) -> None:
    kwargs = {} if method == "delete" else {"json": {"status": "approved", "service_id": "plumbing"}}
    assert getattr(api, method)(path, headers=VENDOR, **kwargs).status_code == 405
    assert _eligibility(api, "plumbing")["status"] == "not_eligible"


@pytest.mark.parametrize("token", ["dev:w-1001:vendor_worker", "dev-customer:job-1001", "dev-quality:qa-1"])
def test_only_operations_may_write(api: TestClient, seeded_database: Database, token: str) -> None:
    """A worker cannot grant, activate or approve — not even for themselves."""
    headers = bearer(token)
    assert api.put(_skill_url(service_id="plumbing"), headers=headers,
                   json={"level": "advanced", "status": "active"}).status_code == 403
    assert api.put(_qual_url(service_id="plumbing"), headers=headers, json={"status": "approved"}).status_code == 403
    assert api.put(_skill_url(), headers=headers, json={"status": "inactive"}).status_code == 403
    assert _eligibility(api, "plumbing")["status"] == "not_eligible"
    assert _eligibility(api, "cleaning")["status"] == "eligible"


def test_operations_writes_require_a_token(api: TestClient) -> None:
    assert api.put(_skill_url(), json={"status": "inactive"}).status_code == 401
    assert api.put(_qual_url(), json={"status": "approved"}).status_code == 401


# --- Skills ----------------------------------------------------------------------------


def test_skill_response_shape(api: TestClient) -> None:
    skill = {s["service_id"]: s for s in api.get(SKILLS, headers=VENDOR).json()["items"]}["ac servicing"]
    assert (skill["service_name"], skill["level"], skill["status"]) == ("AC Servicing", "intermediate", "active")
    assert skill["id"] and skill["created_at"] and skill["updated_at"]


def test_operations_creates_a_skill(api: TestClient, seeded_database: Database) -> None:
    response = api.put(_skill_url(service_id="plumbing"), headers=OPS, json={"level": "basic", "status": "active"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["worker_id"], body["service_id"], body["level"], body["status"]) == (
        "w-1001", "plumbing", "basic", "active")
    assert datetime.fromisoformat(body["created_at"]) == NOW
    assert "plumbing" in {s["service_id"] for s in api.get(SKILLS, headers=VENDOR).json()["items"]}


def test_operations_deactivates_and_reactivates_a_skill(api: TestClient) -> None:
    deactivated = api.put(_skill_url(), headers=OPS, json={"status": "inactive"}).json()
    assert (deactivated["status"], deactivated["level"]) == ("inactive", "intermediate")  # level untouched
    assert _eligibility(api)["status"] == "inactive"
    assert api.put(_skill_url(), headers=OPS, json={"status": "active"}).json()["status"] == "active"
    assert _eligibility(api)["status"] == "eligible"


def test_operations_updates_level_only(api: TestClient, seeded_database: Database) -> None:
    body = api.put(_skill_url(), headers=OPS, json={"level": "advanced"}).json()
    assert (body["level"], body["status"]) == ("advanced", "active")
    with seeded_database.session_factory() as session:
        assert len(list(session.scalars(select(WorkerSkill).where(
            WorkerSkill.worker_id == "w-1001", WorkerSkill.service_id == "cleaning")))) == 1  # no duplicate


@pytest.mark.parametrize("body", [
    {},
    {"level": "expert"},
    {"status": "suspended"},
    {"level": "basic", "status": "active", "worker_id": "w-2002"},
    {"level": None, "status": None},
])
def test_invalid_skill_updates_are_422(api: TestClient, body: dict[str, Any]) -> None:
    response = api.put(_skill_url(), headers=OPS, json=body)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "validation")


@pytest.mark.parametrize("body", [{"level": "basic"}, {"status": "active"}])
def test_a_new_skill_needs_level_and_status(api: TestClient, body: dict[str, Any]) -> None:
    assert api.put(_skill_url(service_id="plumbing"), headers=OPS, json=body).status_code == 422
    assert "plumbing" not in {s["service_id"] for s in api.get(SKILLS, headers=VENDOR).json()["items"]}


@pytest.mark.parametrize(("worker_id", "service_id"), [("w-9999", "cleaning"), ("w-1001", "gardening"),
                                                       ("w-1001", "Cleaning")])
def test_unknown_worker_or_service_is_404_for_skills(api: TestClient, worker_id: str, service_id: str) -> None:
    response = api.put(_skill_url(worker_id, service_id), headers=OPS, json={"level": "basic", "status": "active"})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "not_found")


# --- Qualifications --------------------------------------------------------------------


def test_operations_approves_a_qualification_with_server_time(api: TestClient, seeded_database: Database) -> None:
    _clear(seeded_database, service_id="plumbing")
    pending = api.put(_qual_url(service_id="plumbing"), headers=OPS, json={"status": "in_progress"}).json()
    assert (pending["status"], pending["approved_at"]) == ("in_progress", None)
    approved = api.put(_qual_url(service_id="plumbing"), headers=OPS, json={"status": "approved"}).json()
    assert approved["status"] == "approved"
    assert datetime.fromisoformat(approved["approved_at"]) == NOW
    assert approved["id"] == pending["id"]  # one record per worker+service


def test_reapproval_keeps_the_original_approval_time(api: TestClient) -> None:
    api.put(_qual_url(service_id="plumbing"), headers=OPS, json={"status": "approved"})
    api.app.dependency_overrides[get_now] = lambda: NOW + timedelta(days=1)  # type: ignore[attr-defined]
    again = api.put(_qual_url(service_id="plumbing"), headers=OPS, json={"status": "approved"}).json()
    assert datetime.fromisoformat(again["approved_at"]) == NOW


@pytest.mark.parametrize("status", ["retraining_required", "assessment_required", "not_started"])
def test_revoking_an_approval_clears_it(api: TestClient, seeded_database: Database, status: str) -> None:
    body = api.put(_qual_url(), headers=OPS, json={"status": status}).json()
    assert (body["status"], body["approved_at"]) == (status, None)
    stored = {q["service_id"]: q for q in api.get(QUALIFICATIONS, headers=VENDOR).json()["items"]}["cleaning"]
    assert (stored["status"], stored["approved_at"]) == (status, None)
    assert _eligibility(api)["status"] == "training_required"


def test_missing_qualification_is_absent_from_the_list(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.execute(delete(WorkerQualification).where(WorkerQualification.worker_id == "w-1001",
                                                          WorkerQualification.service_id == "cleaning"))
    assert {q["service_id"] for q in api.get(QUALIFICATIONS, headers=VENDOR).json()["items"]} == {"ac servicing"}


@pytest.mark.parametrize("body", [{}, {"status": "APPROVED"}, {"status": "certified"},
                                  {"status": "approved", "approved_at": "2020-01-01T00:00:00Z"}])
def test_invalid_qualification_updates_are_422(api: TestClient, body: dict[str, Any]) -> None:
    response = api.put(_qual_url(), headers=OPS, json=body)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "validation")


@pytest.mark.parametrize(("worker_id", "service_id"), [("w-9999", "cleaning"), ("w-1001", "gardening")])
def test_unknown_worker_or_service_is_404_for_qualifications(api: TestClient, worker_id: str,
                                                             service_id: str) -> None:
    response = api.put(_qual_url(worker_id, service_id), headers=OPS, json={"status": "approved"})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "not_found")


# --- Eligibility (Module 12 rule) ------------------------------------------------------


def test_eligibility_lists_every_catalog_service(api: TestClient) -> None:
    items = api.get(ELIGIBILITY, headers=VENDOR).json()["items"]
    assert [i["service_id"] for i in items] == CATALOG
    assert {i["service_id"]: i["status"] for i in items} == {
        "cleaning": "eligible", "electrical": "not_eligible", "ac servicing": "eligible",
        "plumbing": "not_eligible"}
    ac = items[2]
    assert (ac["service_name"], ac["skill_level"], ac["qualification_status"]) == (
        "AC Servicing", "intermediate", "approved")


def test_no_skill_is_not_eligible(api: TestClient, seeded_database: Database) -> None:
    _clear(seeded_database)
    body = _eligibility(api)
    assert (body["status"], body["skill_level"], body["qualification_status"]) == ("not_eligible", None, None)
    assert body["reason"] == "No Cleaning skill on file."


def test_inactive_skill_is_inactive_even_when_approved(api: TestClient) -> None:
    api.put(_skill_url(), headers=OPS, json={"status": "inactive"})
    body = _eligibility(api)
    assert (body["status"], body["reason"]) == ("inactive", "Cleaning skill is currently inactive.")


def test_active_skill_without_qualification_requires_training(api: TestClient, seeded_database: Database) -> None:
    _clear(seeded_database, service_id="plumbing")
    api.put(_skill_url(service_id="plumbing"), headers=OPS, json={"level": "basic", "status": "active"})
    body = _eligibility(api, "plumbing")
    assert (body["status"], body["qualification_status"]) == ("training_required", None)


@pytest.mark.parametrize("status", ["not_started", "in_progress", "completed", "assessment_required",
                                    "retraining_required"])
def test_active_skill_with_unapproved_qualification_requires_training(api: TestClient, status: str) -> None:
    """COMPLETED training is not approval — only operations approves."""
    api.put(_qual_url(), headers=OPS, json={"status": status})
    body = _eligibility(api)
    assert (body["status"], body["qualification_status"]) == ("training_required", status)


def test_active_skill_with_approved_qualification_is_eligible(api: TestClient) -> None:
    api.put(_skill_url(service_id="plumbing"), headers=OPS, json={"level": "basic", "status": "active"})
    assert _eligibility(api, "plumbing")["status"] == "training_required"
    api.put(_qual_url(service_id="plumbing"), headers=OPS, json={"status": "approved"})
    body = _eligibility(api, "plumbing")
    assert (body["status"], body["reason"]) == ("eligible", "Active skill and approved qualification on file.")


def test_eligibility_ignores_availability_and_capacity(api: TestClient) -> None:
    api.put("/api/v1/worker/availability", headers=VENDOR, json={"status": "unavailable"})
    assert _eligibility(api)["status"] == "eligible"


def test_unknown_service_eligibility_is_404(api: TestClient) -> None:
    assert api.get(f"{ELIGIBILITY}/gardening", headers=VENDOR).status_code == 404


# --- Dispatch reads the same persisted records ------------------------------------------


def test_dispatch_follows_operations_changes(api: TestClient) -> None:
    assert _candidate(api, "w-1001")["exclusion_reasons"] == []

    api.put(_qual_url(), headers=OPS, json={"status": "retraining_required"})
    assert _candidate(api, "w-1001")["exclusion_reasons"] == ["training_required"]

    api.put(_skill_url(), headers=OPS, json={"status": "inactive"})
    assert _candidate(api, "w-1001")["exclusion_reasons"] == ["skill_inactive"]

    api.put(_skill_url(), headers=OPS, json={"status": "active"})
    api.put(_qual_url(), headers=OPS, json={"status": "approved"})
    assert _candidate(api, "w-1001")["exclusion_reasons"] == []


def test_granting_a_skill_makes_a_worker_dispatchable_without_touching_readiness(api: TestClient) -> None:
    before = _candidate(api, "w-2002")
    assert before["exclusion_reasons"] == ["not_eligible"]
    api.put(_skill_url("w-2002"), headers=OPS, json={"level": "basic", "status": "active"})
    assert _candidate(api, "w-2002")["exclusion_reasons"] == ["training_required"]
    api.put(_qual_url("w-2002"), headers=OPS, json={"status": "approved"})
    after = _candidate(api, "w-2002")
    assert (after["eligibility_status"], after["exclusion_reasons"]) == ("eligible", [])
    for key in ("availability_status", "is_available", "max_capacity", "current_workload", "has_capacity"):
        assert after[key] == before[key]  # Module 26 state untouched


def test_worker_and_dispatch_agree(api: TestClient) -> None:
    api.put(_qual_url(), headers=OPS, json={"status": "assessment_required"})
    candidate = _candidate(api, "w-1001")
    worker_view = _eligibility(api)
    assert (candidate["eligibility_status"], candidate["training_status"]) == (
        worker_view["status"], worker_view["qualification_status"])
