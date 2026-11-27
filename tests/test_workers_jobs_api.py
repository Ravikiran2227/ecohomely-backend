from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from app.jobs.enums import JobPriority, JobStatus
from app.jobs.models import Job
from app.workers.models import Worker
from tests.conftest import EMPLOYEE, VENDOR, bearer

ME = "/api/v1/worker/me"
JOBS = "/api/v1/worker/jobs"

JOB_FIELDS = {
    "id", "assigned_worker_id", "assigned_workforce_type", "customer_name",
    "service_category", "package_name", "instructions", "address", "area",
    "latitude", "longitude", "scheduled_at", "estimated_duration_minutes",
    "priority", "status", "created_at", "updated_at",
    # Phase 2.4C (additive): the job a follow-up re-clean re-cleans; null otherwise.
    "re_clean_of_job_id",
    # 18 Nov additions (T-89 / T-91, project head 19 Nov: additive, as in the re-recorded contract fixtures).
    "customer_first_name", "fee_minor", "payment_state",
}


def _error_code(response) -> str:  # type: ignore[no-untyped-def]
    return response.json()["error"]["code"]


# --- worker profile -------------------------------------------------------


def test_worker_profile_success(api: TestClient) -> None:
    response = api.get(ME, headers=VENDOR)
    assert response.status_code == 200
    assert response.json() == {
        "id": "w-1001",
        "name": "Ravi Kumar",
        "phone": "9876543210",
        "workforce_type": "vendor_worker",
        "service_category": "Cleaning",
        "active": True,
    }


def test_each_worker_only_ever_sees_their_own_profile(api: TestClient) -> None:
    assert api.get(ME, headers=EMPLOYEE).json()["id"] == "w-2002"
    # No way to ask for someone else: extra parameters are ignored.
    assert api.get(ME, params={"worker_id": "w-1001"}, headers=EMPLOYEE).json()["id"] == "w-2002"


@pytest.mark.parametrize(
    "token",
    ["dev:w-9999:employee", "dev:w-1001:employee"],  # unknown worker / wrong workforce type
)
def test_identity_without_matching_worker_is_unauthorized(api: TestClient, token: str) -> None:
    response = api.get(ME, headers=bearer(token))
    assert response.status_code == 401
    assert _error_code(response) == "unauthorized"


def test_inactive_worker_is_forbidden(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, "w-1001").active = False  # type: ignore[union-attr]
    response = api.get(ME, headers=VENDOR)
    assert response.status_code == 403
    assert _error_code(response) == "forbidden"
    assert api.get(JOBS, headers=VENDOR).status_code == 403


@pytest.mark.parametrize("path", [ME, JOBS, f"{JOBS}/job-1001"])
def test_authentication_required(api: TestClient, path: str) -> None:
    response = api.get(path)
    assert response.status_code == 401
    assert _error_code(response) == "unauthorized"


# --- jobs -----------------------------------------------------------------


def test_job_list_returns_only_my_jobs_in_schedule_order(api: TestClient) -> None:
    response = api.get(JOBS, headers=VENDOR)
    assert response.status_code == 200
    items = response.json()["items"]
    assert [job["id"] for job in items] == ["job-1001", "job-1003"]
    assert {job["assigned_worker_id"] for job in items} == {"w-1001"}

    employee_ids = [job["id"] for job in api.get(JOBS, headers=EMPLOYEE).json()["items"]]
    assert employee_ids == ["job-1002", "job-1004"]


def test_job_detail_success_and_contract(api: TestClient) -> None:
    response = api.get(f"{JOBS}/job-1001", headers=VENDOR)
    assert response.status_code == 200
    job = response.json()
    assert set(job) == JOB_FIELDS
    assert job["package_name"] == "Deep Home Cleaning"
    assert job["assigned_workforce_type"] == "vendor_worker"
    assert job["estimated_duration_minutes"] == 180
    assert job["status"] in {s.value for s in JobStatus}
    assert job["priority"] in {p.value for p in JobPriority}
    # Timestamps always carry an explicit UTC offset.
    for field in ("scheduled_at", "created_at", "updated_at"):
        assert datetime.fromisoformat(job[field]).utcoffset() is not None


def test_another_workers_job_is_forbidden_without_leaking_data(api: TestClient) -> None:
    response = api.get(f"{JOBS}/job-1002", headers=VENDOR)
    assert response.status_code == 403
    assert _error_code(response) == "forbidden"
    assert "Arjun" not in response.text
    assert "Indiranagar" not in response.text


def test_unassigned_job_is_forbidden(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.get(Job, "job-1001").assigned_worker_id = None  # type: ignore[union-attr]
    assert api.get(f"{JOBS}/job-1001", headers=VENDOR).status_code == 403
    assert [j["id"] for j in api.get(JOBS, headers=VENDOR).json()["items"]] == ["job-1003"]


def test_unknown_job_is_not_found(api: TestClient) -> None:
    response = api.get(f"{JOBS}/job-does-not-exist", headers=VENDOR)
    assert response.status_code == 404
    assert _error_code(response) == "not_found"


def test_no_job_mutation_endpoints(api: TestClient) -> None:
    for method in ("post", "put", "patch", "delete"):
        response = getattr(api, method)(f"{JOBS}/job-1001", headers=VENDOR)
        assert response.status_code == 405
