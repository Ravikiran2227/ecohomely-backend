"""Module 52: the Operations Ready-for-Dispatch queue.

No new endpoint: the queue is the existing Module 47A list,
GET /dev/operations/jobs?status=ready_for_dispatch (+ optional
territory_id, limit/offset). These tests pin that contract as the queue's:
only READY_FOR_DISPATCH jobs, deterministic order, bounded paging,
Operations-only, and strictly read-only — including over jobs whose
historical offers are rejected, expired or still PENDING past expiry.
Dispatchability is NOT part of the queue (it is per job, Module 48)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch import service as dispatch_service
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers import service as offer_service
from app.offers.models import JobOffer
from app.schedule.models import WorkerScheduleEntry
from app.territories.models import ServiceTerritory
from app.workers.models import Worker
from tests.conftest import EMPLOYEE, VENDOR, bearer, schedule_every_day

OPS = bearer("dev-operations:ops-1")
QUEUE = "/api/v1/dev/operations/jobs?status=ready_for_dispatch"
BASE = datetime(2035, 1, 1, tzinfo=UTC)  # after every seeded job, so test jobs sort first (created_at DESC)
NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _clock(api: TestClient) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)
            session.flush()


def _job(job_id: str, created_minutes: int, status: str = "ready_for_dispatch", territory: str | None = None,
         assigned: str | None = None, scheduled_days: int = 7) -> Job:
    created = BASE + timedelta(minutes=created_minutes)
    return Job(id=job_id, assigned_worker_id=assigned, customer_name="C", service_category="Cleaning",
               package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
               scheduled_at=BASE + timedelta(days=scheduled_days), estimated_duration_minutes=60,
               priority="normal", status=status, territory_id=territory, created_at=created, updated_at=created)


def _offer(offer_id: str, job_id: str, worker_id: str, status: str, minutes_ago: int,
           valid_minutes: int = 5) -> JobOffer:
    offered = NOW - timedelta(minutes=minutes_ago)
    closed = status != "pending"
    return JobOffer(id=offer_id, job_id=job_id, worker_id=worker_id, offered_at=offered,
                    expires_at=offered + timedelta(minutes=valid_minutes), status=status, priority="normal",
                    response_at=offered + timedelta(minutes=1) if closed else None,
                    rejection_reason="busy" if status == "rejected" else None)


def _ok(response: Any) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


def _ids(api: TestClient, query: str = "") -> list[str]:
    return [j["id"] for j in _ok(api.get(f"{QUEUE}{query}", headers=OPS))["items"]]


# --- Queue contract -----------------------------------------------------------------------------

def test_the_seeded_queue(api: TestClient) -> None:
    page = _ok(api.get(QUEUE, headers=OPS))
    assert (page["total"], page["has_more"], page["limit"], page["offset"]) == (1, False, 50, 0)
    [job] = page["items"]
    assert (job["id"], job["status"], job["assigned_worker_id"]) == ("job-1005", "ready_for_dispatch", None)
    # The job-level read model the queue shows; no candidate data is part of it.
    for key in ("service_category", "package_name", "scheduled_at", "estimated_duration_minutes", "territory_id",
                "created_at", "priority"):
        assert key in job
    assert not {"candidates", "dispatchable", "exclusion_reasons"} & set(job)


def test_only_ready_for_dispatch_jobs_appear(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, _job("q-ready", 1), _job("q-offered", 2, status="offered"),
           _job("q-assigned", 3, status="assigned", assigned="w-2002"),
           _job("q-done", 4, status="completed", assigned="w-1001"), _job("q-requested", 5, status="requested"))
    ids = _ids(api)
    assert ids == ["q-ready", "job-1005"]
    assert all(j["status"] == "ready_for_dispatch" for j in _ok(api.get(QUEUE, headers=OPS))["items"])


def test_ordering_is_the_operations_jobs_convention(api: TestClient, seeded_database: Database) -> None:
    """created_at DESC, then id DESC (Module 47A), independent of scheduled_at."""
    _write(seeded_database, _job("q-a", 10, scheduled_days=1), _job("q-b", 20, scheduled_days=30),
           _job("q-tie-1", 5), _job("q-tie-2", 5))
    assert _ids(api) == ["q-b", "q-a", "q-tie-2", "q-tie-1", "job-1005"]
    assert _ids(api) == _ids(api)  # stable


def test_pagination(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, *[_job(f"q-{n:02d}", n) for n in range(11)],
           *[_job(f"x-{n:02d}", 100 + n, status="offered") for n in range(5)])
    seen: list[str] = []
    for offset in range(0, 12, 5):
        page = _ok(api.get(f"{QUEUE}&limit=5&offset={offset}", headers=OPS))
        assert (page["total"], page["offset"]) == (12, offset)
        assert page["has_more"] == (offset + 5 < 12)
        seen += [j["id"] for j in page["items"]]
    assert seen == _ids(api) and len(seen) == len(set(seen)) == 12


def test_territory_filter(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, ServiceTerritory(id="t-north", name="North", code="N", active=True),
           ServiceTerritory(id="t-south", name="South", code="S", active=True))
    _write(seeded_database, _job("q-n", 1, territory="t-north"), _job("q-s", 2, territory="t-south"),
           _job("q-n-offered", 3, status="offered", territory="t-north"))
    assert _ids(api, "&territory_id=t-north") == ["q-n"]
    assert _ids(api, "&territory_id=t-south") == ["q-s"]
    assert _ids(api, "&territory_id=t-nowhere") == []


def test_empty_queue(api: TestClient, seeded_database: Database) -> None:
    schedule_every_day(seeded_database, "w-1001")
    assert api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS,
                    json={"valid_for_minutes": 30}).status_code == 200
    assert _ok(api.get(QUEUE, headers=OPS)) == {"items": [], "limit": 50, "offset": 0, "total": 0,
                                                "has_more": False}


@pytest.mark.parametrize("query", ["?status=READY_FOR_DISPATCH", "?status=dispatch_required",
                                   "?status=ready_for_dispatch&limit=0", "?status=ready_for_dispatch&limit=101"])
def test_invalid_queue_queries_are_422(api: TestClient, query: str) -> None:
    response = api.get(f"/api/v1/dev/operations/jobs{query}", headers=OPS)
    assert response.status_code == 422


# --- Authorization ------------------------------------------------------------------------------

@pytest.mark.parametrize("headers, status", [
    (VENDOR, 403), (EMPLOYEE, 403), (bearer("dev-customer:job-1005"), 403), (bearer("dev-quality:qa-1"), 403),
    ({}, 401), (bearer("not-a-token"), 401), (bearer("dev-operations:"), 401),
])
def test_only_operations_can_read_the_queue(api: TestClient, headers: dict[str, str], status: int) -> None:
    response = api.get(QUEUE, headers=headers)
    assert response.status_code == status
    assert response.json()["error"]["code"] == ("forbidden" if status == 403 else "unauthorized")
    assert "job-1005" not in response.text


# --- Read-only proof ----------------------------------------------------------------------------

def _history(db: Database) -> None:
    """READY_FOR_DISPATCH jobs carrying historical offers: rejected and
    expired ones, and (on job-1005) a PENDING one already past expiry —
    data the lazy expiry / reconcile paths would touch."""
    _write(db, _job("q-hist", 1))
    _write(db, _offer("o-rejected", "q-hist", "w-1001", "rejected", 120),
           _offer("o-expired", "q-hist", "w-2002", "expired", 60),
           _offer("o-overdue", "job-1005", "w-2002", "pending", 30))


def _snapshot(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        def rows(model: Any, *cols: str) -> list[tuple[Any, ...]]:
            return sorted(tuple(str(getattr(r, c)) for c in cols) for r in session.scalars(select(model)))

        return (rows(Job, "id", "status", "assigned_worker_id", "territory_id", "updated_at"),
                rows(JobOffer, "id", "status", "response_at", "rejection_reason", "updated_at"),
                rows(JobEvent, "id", "event_type"),
                rows(Worker, "id", "active", "updated_at"),
                rows(WorkerAvailability, "worker_id", "status", "updated_at"),
                rows(WorkerCapacity, "worker_id", "max_capacity", "updated_at"),
                rows(WorkerScheduleEntry, "id", "active", "updated_at"),
                rows(WorkerSkill, "id", "status", "updated_at"),
                rows(WorkerQualification, "id", "status", "updated_at"))


QUERIES = ["", "&territory_id=t-x", "&limit=1", "&limit=1&offset=1"]


@pytest.mark.parametrize("query", QUERIES)
def test_queue_reads_only_select_and_change_nothing(api: TestClient, seeded_database: Database,
                                                   query: str) -> None:
    _history(seeded_database)
    before = _snapshot(seeded_database)
    statements: list[str] = []

    def capture(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(seeded_database.engine, "before_cursor_execute", capture)
    try:
        for _ in range(3):
            _ok(api.get(f"{QUEUE}{query}", headers=OPS))
    finally:
        event.remove(seeded_database.engine, "before_cursor_execute", capture)
    assert statements and [s for s in statements if not s.upper().startswith("SELECT")] == []
    assert _snapshot(seeded_database) == before


def test_historical_and_overdue_offers_are_untouched(api: TestClient, seeded_database: Database) -> None:
    _history(seeded_database)
    assert set(_ids(api)) == {"q-hist", "job-1005"}
    with seeded_database.session_factory() as session:
        offers = {o.id: (o.status, o.response_at is None) for o in session.scalars(select(JobOffer))}
        assert offers["o-rejected"] == ("rejected", False)
        assert offers["o-expired"] == ("expired", False)
        assert offers["o-overdue"] == ("pending", True)  # past expiry, still PENDING
        assert session.scalar(select(JobEvent.id).limit(1)) is None


def test_no_dispatch_reconcile_or_lifecycle_code_runs(api: TestClient, seeded_database: Database,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    _history(seeded_database)

    def forbidden(*_: Any, **__: Any) -> None:
        raise AssertionError("the queue read must not dispatch, reconcile or expire")

    for name in ("offer_job", "preview", "reconcile", "load_dispatchable_job", "find_candidates"):
        monkeypatch.setattr(dispatch_service.DispatchService, name, forbidden)
    for name in ("_expire", "expire_due_offers", "expire_due_offers_for_job", "reopen_for_dispatch",
                 "record_rejection"):
        monkeypatch.setattr(offer_service, name, forbidden)
    for query in QUERIES:
        _ok(api.get(f"{QUEUE}{query}", headers=OPS))
    with seeded_database.session_factory() as session:
        assert session.scalar(select(JobOffer.id).where(JobOffer.status == "pending",
                                                         JobOffer.job_id == "job-1005")) == "o-overdue"


# --- Dispatchability is per job (Module 48), not part of the queue ------------------------------

def _context(api: TestClient, job_id: str) -> dict[str, Any]:
    return _ok(api.get(f"/api/v1/dev/operations/jobs/{job_id}/dispatch-context", headers=OPS))


def test_a_queued_job_with_no_candidate(api: TestClient) -> None:
    """Seed: nobody is scheduled, so job-1005 is READY_FOR_DISPATCH and in
    the queue, yet no worker can currently receive it."""
    assert "job-1005" in _ids(api)
    context = _context(api, "job-1005")
    assert context["dispatchable"] is True
    assert context["candidates"] and all(c["exclusion_reasons"] for c in context["candidates"])


def test_a_queued_job_with_a_candidate_then_explicit_dispatch(api: TestClient, seeded_database: Database) -> None:
    """Queue -> Job details (Module 48 context) -> the Module 49 dispatch:
    the job leaves the queue only through that explicit action."""
    schedule_every_day(seeded_database, "w-1001")
    assert [c["worker_id"] for c in _context(api, "job-1005")["candidates"]
            if not c["exclusion_reasons"]] == ["w-1001"]
    for _ in range(3):
        assert _ids(api) == ["job-1005"]  # reading the queue never dispatches
    offered = api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS, json={"valid_for_minutes": 30})
    assert offered.status_code == 200
    assert offered.json()["job"]["status"] == "offered"
    assert _ids(api) == []


def test_a_rejected_offer_returns_the_job_to_the_queue(api: TestClient, seeded_database: Database) -> None:
    """Module 51 -> Module 52: after an operations rejection the job is back,
    and stays there until the next explicit dispatch."""
    schedule_every_day(seeded_database, "w-1001")
    offer_id = api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS,
                        json={"valid_for_minutes": 30}).json()["offer"]["id"]
    assert _ids(api) == []
    rejected = api.post(f"/api/v1/dev/operations/offers/{offer_id}/reject", headers=OPS, json={"reason": "x"})
    assert rejected.status_code == 200
    for _ in range(2):
        assert _ids(api) == ["job-1005"]
    with seeded_database.session_factory() as session:
        assert [o.status for o in session.scalars(select(JobOffer).where(JobOffer.job_id == "job-1005"))] == [
            "rejected"]
