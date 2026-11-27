"""Module 30: service territories as an explicit dispatch constraint.

Setup (as in Module 29): job-1005 (Cleaning, READY_FOR_DISPATCH). Three
dispatchable cleaners w-3003, w-4004, w-5005 rank in that order; w-1001 is
made unavailable. Territories t-north / t-south are created through the
dev operations routes."""

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.territories.models import WorkerServiceTerritory
from app.workers.models import Worker
from tests.conftest import bearer, schedule_every_day

OPS = bearer("dev-operations:ops-1")
JOB = "job-1005"
OPS_ROOT = "/api/v1/dev/operations"
OFFER = f"/api/v1/dev/dispatch/jobs/{JOB}/offer"
PREVIEW = f"/api/v1/dev/dispatch/jobs/{JOB}/preview"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
W3, W4, W5 = "w-3003", "w-4004", "w-5005"
NORTH, SOUTH = "t-north", "t-south"


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    for worker_id in (W3, W4, W5):
        with seeded_database.session_factory() as session, session.begin():
            session.merge(Worker(id=worker_id, workforce_type="employee", name=worker_id, phone=f"p-{worker_id}",
                                 service_category="Cleaning", active=True))
        with seeded_database.session_factory() as session, session.begin():
            session.merge(WorkerAvailability(worker_id=worker_id, status="available"))
            session.merge(WorkerCapacity(worker_id=worker_id, max_capacity=3))
            session.merge(WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning",
                                      level="basic", status="active"))
            session.merge(WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning",
                                              status="approved", approved_at=NOW))
    with seeded_database.session_factory() as session, session.begin():
        session.merge(WorkerAvailability(worker_id="w-1001", status="unavailable"))
    schedule_every_day(seeded_database, W3, W4, W5, "w-1001", "w-2002")
    for territory_id, code in ((NORTH, "N"), (SOUTH, "S")):
        assert _territory(api, territory_id, name=f"{territory_id} zone", code=code).status_code == 200


def _territory(api: TestClient, territory_id: str, **body: Any) -> Any:
    return api.put(f"{OPS_ROOT}/territories/{territory_id}", headers=OPS, json=body)


def _assign(api: TestClient, worker_id: str, territory_id: str, active: bool = True) -> Any:
    return api.put(f"{OPS_ROOT}/workers/{worker_id}/territories/{territory_id}", headers=OPS,
                   json={"active": active})


def _job_territory(api: TestClient, territory_id: str | None, job_id: str = JOB) -> Any:
    return api.put(f"{OPS_ROOT}/jobs/{job_id}/territory", headers=OPS, json={"territory_id": territory_id})


def _preview(api: TestClient) -> dict[str, Any]:
    response = api.post(PREVIEW, headers=OPS)
    assert response.status_code == 200, response.text
    return response.json()


def _candidates(api: TestClient) -> dict[str, dict[str, Any]]:
    return {c["worker_id"]: c for c in _preview(api)["candidates"]}


def _dispatch(api: TestClient, **extra: Any) -> Any:
    return api.post(OFFER, headers=OPS, json={"valid_for_minutes": 30, **extra})


def _token(worker_id: str) -> dict[str, str]:
    return bearer(f"dev:{worker_id}:employee")


def _events(db: Database, job_id: str = JOB) -> list[tuple[str, str | None, str | None, Any]]:
    with db.session_factory() as session:
        return [(e.event_type, e.from_status, e.to_status, e.details) for e in session.scalars(
            select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]


# --- Territories and assignments ---------------------------------------------------------


def test_territory_is_created_and_updated(api: TestClient) -> None:
    created = _territory(api, "t-east", name="East", code="E").json()
    assert {k: created[k] for k in ("id", "name", "code", "active")} == {
        "id": "t-east", "name": "East", "code": "E", "active": True}
    updated = _territory(api, "t-east", active=False).json()
    assert (updated["name"], updated["code"], updated["active"]) == ("East", "E", False)


def test_territory_creation_needs_name_and_code_and_codes_are_unique(api: TestClient) -> None:
    assert _territory(api, "t-east", name="East").status_code == 422
    assert _territory(api, "t-east", name="East", code="N").status_code == 409  # NORTH's code
    assert _territory(api, NORTH, code="N").status_code == 200  # its own code is fine


def test_worker_is_assigned_and_sees_it_read_only(api: TestClient) -> None:
    body = _assign(api, W3, NORTH).json()
    assert (body["worker_id"], body["territory_id"], body["active"]) == (W3, NORTH, True)
    items = api.get("/api/v1/worker/territories", headers=_token(W3)).json()["items"]
    assert [(i["territory_id"], i["territory_code"], i["territory_active"], i["active"]) for i in items] == [
        (NORTH, "N", True, True)]
    assert api.get("/api/v1/worker/territories", headers=_token(W4)).json()["items"] == []


def test_repeat_assignment_updates_the_single_row(api: TestClient, seeded_database: Database) -> None:
    first = _assign(api, W3, NORTH).json()
    again = _assign(api, W3, NORTH).json()
    off = _assign(api, W3, NORTH, active=False).json()
    assert first["id"] == again["id"] == off["id"] and off["active"] is False
    with seeded_database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(WorkerServiceTerritory).where(
            WorkerServiceTerritory.worker_id == W3)) == 1


def test_assignment_to_unknown_worker_or_territory_is_404(api: TestClient) -> None:
    assert _assign(api, "w-nobody", NORTH).status_code == 404
    assert _assign(api, W3, "t-nowhere").status_code == 404
    assert _job_territory(api, "t-nowhere").status_code == 404


# --- Dispatch filter ------------------------------------------------------------------------


def test_job_without_territory_is_not_filtered(api: TestClient) -> None:
    """Backward compatible: legacy/dev jobs dispatch exactly as before."""
    preview = _preview(api)
    assert preview["territory_id"] is None
    assert {c["worker_id"]: c["territory_covered"] for c in preview["candidates"]}[W3] is None
    assert all("territory_not_covered" not in c["exclusion_reasons"] for c in preview["candidates"])
    assert _dispatch(api).json()["offer"]["worker_id"] == W3


def test_covering_worker_passes_the_territory_filter(api: TestClient) -> None:
    _assign(api, W3, NORTH)
    _job_territory(api, NORTH)
    w3 = _candidates(api)[W3]
    assert (w3["territory_covered"], w3["exclusion_reasons"]) == (True, [])


def test_preview_explains_a_worker_in_another_territory(api: TestClient) -> None:
    _assign(api, W3, SOUTH)
    _job_territory(api, NORTH)
    preview = _preview(api)
    assert preview["territory_id"] == NORTH
    w3 = {c["worker_id"]: c for c in preview["candidates"]}[W3]
    assert (w3["territory_covered"], w3["exclusion_reasons"]) == (False, ["territory_not_covered"])


def test_inactive_assignment_excludes_the_worker(api: TestClient) -> None:
    _assign(api, W3, NORTH, active=False)
    _job_territory(api, NORTH)
    assert _candidates(api)[W3]["exclusion_reasons"] == ["territory_not_covered"]


def test_inactive_territory_excludes_its_workers(api: TestClient) -> None:
    _assign(api, W3, NORTH)
    _job_territory(api, NORTH)
    _territory(api, NORTH, active=False)
    assert _candidates(api)[W3]["exclusion_reasons"] == ["territory_not_covered"]
    response = _dispatch(api)
    assert response.status_code == 409
    assert response.json()["error"]["details"]["reason"] == "no_candidate_available"


def test_worker_with_several_territories(api: TestClient) -> None:
    _assign(api, W3, NORTH)
    _assign(api, W3, SOUTH)
    _job_territory(api, SOUTH)
    assert _candidates(api)[W3]["territory_covered"] is True
    _assign(api, W3, SOUTH, active=False)  # only this assignment changes
    assert _candidates(api)[W3]["territory_covered"] is False
    _job_territory(api, NORTH)
    assert _candidates(api)[W3]["territory_covered"] is True


def test_job_with_territory_is_offered_only_to_covering_workers(api: TestClient) -> None:
    """W3 and W4 rank first but serve SOUTH; W5 covers NORTH and gets it."""
    _assign(api, W3, SOUTH)
    _assign(api, W4, SOUTH)
    _assign(api, W5, NORTH)
    _job_territory(api, NORTH)
    body = _dispatch(api).json()
    assert body["offer"]["worker_id"] == W5
    assert body["candidate"]["territory_covered"] is True
    assert _dispatch(api, worker_id=W3).status_code == 409  # the job is offered now


def test_explicitly_chosen_uncovered_worker_is_refused(api: TestClient) -> None:
    _assign(api, W5, NORTH)
    _job_territory(api, NORTH)
    response = _dispatch(api, worker_id=W3)
    assert response.status_code == 409
    assert response.json()["error"]["details"]["exclusion_reasons"] == ["territory_not_covered"]


# --- Existing rules stay authoritative ------------------------------------------------------


def test_territory_does_not_override_skill_or_qualification(api: TestClient, seeded_database: Database) -> None:
    for worker_id in (W3, W4):
        _assign(api, worker_id, NORTH)
    _job_territory(api, NORTH)
    with seeded_database.session_factory() as session, session.begin():
        session.get(WorkerSkill, f"s-{W3}").status = "inactive"  # type: ignore[union-attr]
        session.get(WorkerQualification, f"q-{W4}").status = "in_progress"  # type: ignore[union-attr]
        session.get(WorkerQualification, f"q-{W4}").approved_at = None  # type: ignore[union-attr]
    candidates = _candidates(api)
    assert candidates[W3]["territory_covered"] is True
    assert candidates[W3]["exclusion_reasons"] == ["skill_inactive"]
    assert candidates[W4]["territory_covered"] is True
    assert candidates[W4]["exclusion_reasons"] == ["training_required"]


def test_territory_does_not_override_availability(api: TestClient, seeded_database: Database) -> None:
    _assign(api, W3, NORTH)
    _job_territory(api, NORTH)
    with seeded_database.session_factory() as session, session.begin():
        session.merge(WorkerAvailability(worker_id=W3, status="on_break"))
    assert _candidates(api)[W3]["exclusion_reasons"] == ["unavailable"]


def test_territory_does_not_override_capacity(api: TestClient, seeded_database: Database) -> None:
    _assign(api, W3, NORTH)
    _job_territory(api, NORTH)
    with seeded_database.session_factory() as session, session.begin():
        session.execute(delete(WorkerCapacity).where(WorkerCapacity.worker_id == W3))
    assert _candidates(api)[W3]["exclusion_reasons"] == ["capacity_not_set"]


def test_territory_does_not_change_ranking(api: TestClient) -> None:
    before = [(c["worker_id"], c["rank"]) for c in _preview(api)["candidates"]]
    for worker_id in (W3, W4, W5, "w-1001", "w-2002"):
        _assign(api, worker_id, NORTH)
    _job_territory(api, NORTH)
    assert [(c["worker_id"], c["rank"]) for c in _preview(api)["candidates"]] == before
    _assign(api, W3, NORTH, active=False)  # excluded, but keeps its place
    after = _preview(api)["candidates"]
    assert [(c["worker_id"], c["rank"]) for c in after] == before
    assert _dispatch(api).json()["offer"]["worker_id"] == W4


# --- Module 29 and history ------------------------------------------------------------------


def test_rejection_reassigns_only_within_the_territory(api: TestClient) -> None:
    for worker_id in (W3, W5):
        _assign(api, worker_id, NORTH)
    _assign(api, W4, SOUTH)
    _job_territory(api, NORTH)
    first = _dispatch(api).json()["offer"]
    assert first["worker_id"] == W3
    api.post(f"/api/v1/worker/offers/{first['id']}/reject", headers=_token(W3), json={"reason": "Busy"})
    assert _dispatch(api).json()["offer"]["worker_id"] == W5  # W4 is not in NORTH


def test_exhaustion_reports_previous_and_territory_exclusions(api: TestClient) -> None:
    _assign(api, W3, NORTH)
    _job_territory(api, NORTH)
    offer = _dispatch(api).json()["offer"]
    api.post(f"/api/v1/worker/offers/{offer['id']}/reject", headers=_token(W3), json={"reason": "Busy"})
    candidates = _candidates(api)
    assert candidates[W3]["exclusion_reasons"] == ["previously_offered"]
    assert candidates[W4]["exclusion_reasons"] == ["territory_not_covered"]
    error = _dispatch(api).json()["error"]
    assert error["details"] == {"reason": "no_candidate_available", "previously_offered": [W3]}


def test_territory_changes_write_no_job_events(api: TestClient, seeded_database: Database) -> None:
    _assign(api, W3, NORTH)
    _job_territory(api, NORTH)
    _job_territory(api, None)
    _territory(api, NORTH, active=False)
    assert _events(seeded_database) == []


def test_dispatch_events_are_unchanged_by_territory(api: TestClient, seeded_database: Database) -> None:
    _assign(api, W3, NORTH)
    _job_territory(api, NORTH)
    offer = _dispatch(api).json()["offer"]
    assert _events(seeded_database) == [
        ("offered", "ready_for_dispatch", "offered",
         {"offer_id": offer["id"], "worker_id": W3, "requested_by": "ops-1"})]


def test_deactivating_an_assignment_keeps_job_offer_and_event_history(api: TestClient,
                                                                       seeded_database: Database) -> None:
    _assign(api, W3, NORTH)
    _job_territory(api, NORTH)
    offer = _dispatch(api).json()["offer"]
    api.post(f"/api/v1/worker/offers/{offer['id']}/accept", headers=_token(W3))
    events = _events(seeded_database)
    _assign(api, W3, NORTH, active=False)
    _territory(api, NORTH, active=False)
    with seeded_database.session_factory() as session:
        job = session.get(Job, JOB)
        assert job is not None
        assert (job.status, job.assigned_worker_id, job.territory_id) == ("accepted", W3, NORTH)
        assert session.get(JobOffer, offer["id"]).status == "accepted"  # type: ignore[union-attr]
    assert _events(seeded_database) == events
    assert api.get(f"/api/v1/worker/jobs/{JOB}", headers=_token(W3)).status_code == 200


def test_job_territory_is_fixed_once_offered(api: TestClient) -> None:
    _assign(api, W3, NORTH)
    _job_territory(api, NORTH)
    _dispatch(api)
    response = _job_territory(api, SOUTH)
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"current_status": "offered"}
    assert _job_territory(api, None, job_id="job-1002").status_code == 409  # assigned seed job


# --- Authorization --------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["dev:w-3003:employee", "dev-customer:job-1005", "dev-quality:qa-1"])
def test_only_operations_can_manage_territories(api: TestClient, seeded_database: Database, token: str) -> None:
    headers = bearer(token)
    assert api.put(f"{OPS_ROOT}/workers/{W3}/territories/{NORTH}", headers=headers,
                   json={"active": True}).status_code == 403
    assert api.put(f"{OPS_ROOT}/territories/{NORTH}", headers=headers, json={"active": False}).status_code == 403
    assert api.put(f"{OPS_ROOT}/jobs/{JOB}/territory", headers=headers,
                   json={"territory_id": NORTH}).status_code == 403
    with seeded_database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(WorkerServiceTerritory)) == 0
        assert session.get(Job, JOB).territory_id is None  # type: ignore[union-attr]


def test_worker_territory_route_is_read_only(api: TestClient) -> None:
    for method in ("post", "put", "patch", "delete"):
        assert getattr(api, method)("/api/v1/worker/territories", headers=_token(W3)).status_code == 405
    assert api.get("/api/v1/worker/territories").status_code == 401
