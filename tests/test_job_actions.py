from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.auth.identity import AuthenticatedWorker, WorkforceType
from app.core.clock import get_now
from app.core.errors import ApiError, ErrorCode
from app.db.session import Database
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.jobs.transitions import transition_job
from tests.conftest import EMPLOYEE, VENDOR

# Module 39: accepting the seeded pre-assigned jobs needs a covering schedule.
pytestmark = pytest.mark.usefixtures("scheduled_seed_workers")

JOBS = "/api/v1/worker/jobs"
# job-1001's seeded location (Koramangala).
AT_JOB = {"latitude": 12.9352, "longitude": 77.6245, "accuracy_meters": 12.0}


def _status(db: Database, job_id: str = "job-1001") -> str:
    with db.session_factory() as session:
        return session.get(Job, job_id).status  # type: ignore[union-attr]


def _set_status(db: Database, status: JobStatus, job_id: str = "job-1001") -> None:
    with db.session_factory() as session, session.begin():
        session.get(Job, job_id).status = status.value  # type: ignore[union-attr]


def _code(response) -> str:  # type: ignore[no-untyped-def]
    return response.json()["error"]["code"]


def test_full_worker_lifecycle_accept_to_in_progress(api: TestClient, seeded_database: Database) -> None:
    fixed = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    api.app.dependency_overrides[get_now] = lambda: fixed  # type: ignore[attr-defined]

    steps = [
        ("accept", None, "accepted"),
        ("start-journey", None, "en_route"),
        ("arrive", AT_JOB, "arrived"),
        ("confirm-scope", None, "scope_confirmed"),
        ("start", None, "in_progress"),
    ]
    for action, body, expected in steps:
        response = api.post(f"{JOBS}/job-1001/{action}", headers=VENDOR, json=body)
        assert response.status_code == 200, (action, response.text)
        assert response.json()["status"] == expected
        assert datetime.fromisoformat(response.json()["updated_at"]) == fixed

    with seeded_database.session_factory() as session:
        job = session.get(Job, "job-1001")
        assert job is not None
        assert job.status == "in_progress"
        assert job.assigned_worker_id == "w-1001"
        assert (job.arrival_latitude, job.arrival_longitude, job.arrival_accuracy_meters) == (
            12.9352, 77.6245, 12.0,
        )
        assert job.arrived_at is not None and job.scope_confirmed_at is not None


@pytest.mark.parametrize(
    ("current", "action", "body"),
    [
        (JobStatus.OFFERED, "start-journey", None),
        (JobStatus.OFFERED, "start", None),
        (JobStatus.ACCEPTED, "accept", None),  # no double accept
        (JobStatus.ACCEPTED, "arrive", AT_JOB),  # must start the journey first
        (JobStatus.EN_ROUTE, "confirm-scope", None),
        (JobStatus.ARRIVED, "start", None),  # scope must be confirmed first
        (JobStatus.IN_PROGRESS, "accept", None),
        (JobStatus.COMPLETED, "start-journey", None),
    ],
)
def test_invalid_transitions_are_409_and_change_nothing(
    api: TestClient, seeded_database: Database, current: JobStatus, action: str, body: object
) -> None:
    _set_status(seeded_database, current)
    response = api.post(f"{JOBS}/job-1001/{action}", headers=VENDOR, json=body)
    assert response.status_code == 409
    assert _code(response) == "conflict"
    assert response.json()["error"]["details"]["current_status"] == current.value
    assert _status(seeded_database) == current.value


def test_worker_cannot_move_another_workers_job(api: TestClient, seeded_database: Database) -> None:
    # Employee tries the vendor's job; a client-supplied worker_id is ignored.
    response = api.post(f"{JOBS}/job-1001/accept", headers=EMPLOYEE, json={"worker_id": "w-1001"})
    assert response.status_code == 403
    assert _code(response) == "forbidden"
    assert _status(seeded_database) == "offered"


def test_unknown_job_is_404(api: TestClient) -> None:
    response = api.post(f"{JOBS}/job-nope/accept", headers=VENDOR)
    assert response.status_code == 404


@pytest.mark.parametrize("action", ["accept", "start-journey", "arrive", "confirm-scope", "start"])
def test_actions_require_authentication(api: TestClient, seeded_database: Database, action: str) -> None:
    response = api.post(f"{JOBS}/job-1001/{action}", json=AT_JOB)
    assert response.status_code == 401
    assert _status(seeded_database) == "offered"


class TestArrival:
    @pytest.fixture(autouse=True)
    def _en_route(self, seeded_database: Database) -> None:
        _set_status(seeded_database, JobStatus.EN_ROUTE)

    def test_outside_radius_is_rejected_with_distance(self, api: TestClient, seeded_database: Database) -> None:
        far = {"latitude": 12.9719, "longitude": 77.6412}  # Indiranagar, ~4.5 km away
        response = api.post(f"{JOBS}/job-1001/arrive", headers=VENDOR, json=far)
        assert response.status_code == 422
        details = response.json()["error"]["details"]
        assert details["reason"] == "outside_radius"
        assert details["distance_meters"] > 1000
        assert _status(seeded_database) == "en_route"

    def test_just_inside_radius_is_accepted(self, api: TestClient) -> None:
        # ~110 m north of the job: inside the app's 150 m radius.
        near = {"latitude": 12.9352 + 0.001, "longitude": 77.6245}
        assert api.post(f"{JOBS}/job-1001/arrive", headers=VENDOR, json=near).status_code == 200

    def test_poor_accuracy_is_rejected(self, api: TestClient, seeded_database: Database) -> None:
        response = api.post(f"{JOBS}/job-1001/arrive", headers=VENDOR,
                            json={**AT_JOB, "accuracy_meters": 250})
        assert response.status_code == 422
        assert response.json()["error"]["details"]["reason"] == "insufficient_accuracy"
        assert _status(seeded_database) == "en_route"

    @pytest.mark.parametrize(
        "body",
        [None, {}, {"latitude": 91, "longitude": 0}, {"latitude": 0, "longitude": 181},
         {**AT_JOB, "accuracy_meters": -1}, {"latitude": "north", "longitude": 77.6}],
    )
    def test_invalid_location_payload_is_422(self, api: TestClient, seeded_database: Database,
                                             body: object) -> None:
        response = api.post(f"{JOBS}/job-1001/arrive", headers=VENDOR, json=body)
        assert response.status_code == 422
        assert _code(response) == "validation"
        assert _status(seeded_database) == "en_route"


def test_scope_confirmation_records_time(api: TestClient, seeded_database: Database) -> None:
    _set_status(seeded_database, JobStatus.ARRIVED)
    fixed = datetime(2030, 1, 1, 9, 30, tzinfo=UTC)
    api.app.dependency_overrides[get_now] = lambda: fixed  # type: ignore[attr-defined]
    assert api.post(f"{JOBS}/job-1001/confirm-scope", headers=VENDOR).json()["status"] == "scope_confirmed"
    with seeded_database.session_factory() as session:
        stored = session.get(Job, "job-1001").scope_confirmed_at  # type: ignore[union-attr]
    assert stored.replace(tzinfo=stored.tzinfo or UTC) == fixed


def test_concurrent_change_is_a_conflict_not_an_overwrite(seeded_database: Database) -> None:
    """Between the status check and the write, another request moves the job;
    the compare-and-set write must refuse rather than clobber it."""
    worker = AuthenticatedWorker(worker_id="w-1001", workforce_type=WorkforceType.VENDOR_WORKER)

    def someone_else_wins(_job: Job) -> dict[str, object]:
        _set_status(seeded_database, JobStatus.ACCEPTED)
        return {}

    with seeded_database.session_factory() as session:
        with pytest.raises(ApiError) as raised:
            transition_job(session, job_id="job-1001", worker=worker, target=JobStatus.ACCEPTED,
                           now=datetime.now(UTC) + timedelta(seconds=1), validate=someone_else_wins)
    assert raised.value.code == ErrorCode.CONFLICT
    assert _status(seeded_database) == "accepted"
