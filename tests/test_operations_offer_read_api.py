"""Module 50: Operations offer read API —
GET /dev/operations/offers and /dev/operations/offers/{offer_id}.

Operations-only, strictly read-only (SELECT only: no lazy expiry, no
reconcile, no reopen, no event). Stored status is reported as stored; a
PENDING offer past its expiry is flagged `due`, never expired by a read."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.dispatch import service as dispatch_service
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers import service as offer_service
from app.offers.models import JobOffer
from app.schedule.models import WorkerScheduleEntry
from app.workers.models import Worker
from tests.conftest import EMPLOYEE, VENDOR, bearer, schedule_every_day

OPS = bearer("dev-operations:ops-1")
ROOT = "/api/v1/dev/operations/offers"
NOW = datetime.now(UTC)
SEEDED = ["offer-1001", "offer-1002", "offer-1003"]  # offered 10 / 30 / 60 minutes before the seed


@pytest.fixture(autouse=True)
def _clock(api: TestClient) -> None:
    _at(api, NOW)


def _at(api: TestClient, when: datetime) -> None:
    api.app.dependency_overrides[get_now] = lambda: when  # type: ignore[attr-defined]


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)
            session.flush()


def _ok(response: Any) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


def _ids(api: TestClient, query: str = "") -> list[str]:
    return [o["id"] for o in _ok(api.get(f"{ROOT}{query}", headers=OPS))["items"]]


def _closed(offer_id: str, worker_id: str, minutes_ago: int, status: str = "expired", job_id: str = "job-1005",
            when: datetime | None = None) -> JobOffer:
    offered = when or NOW - timedelta(minutes=minutes_ago)
    return JobOffer(id=offer_id, job_id=job_id, worker_id=worker_id, offered_at=offered,
                    expires_at=offered + timedelta(minutes=5), status=status, priority="normal",
                    response_at=offered + timedelta(minutes=5),
                    rejection_reason="busy" if status == "rejected" else None)


# --- Authorization -------------------------------------------------------------------------------

PATHS = [ROOT, f"{ROOT}/offer-1001"]


@pytest.mark.parametrize("path", PATHS)
def test_operations_can_read(api: TestClient, path: str) -> None:
    _ok(api.get(path, headers=OPS))


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("headers, status", [
    (VENDOR, 403),                                  # a worker — even the offer's own worker
    (EMPLOYEE, 403),
    (bearer("dev-customer:job-1001"), 403),         # the job's customer
    (bearer("dev-quality:qa-1"), 403),
    ({}, 401),
    (bearer("not-a-token"), 401),
    (bearer("dev-operations:"), 401),
])
def test_everyone_else_is_denied(api: TestClient, path: str, headers: dict[str, str], status: int) -> None:
    response = api.get(path, headers=headers)
    assert response.status_code == status
    assert response.json()["error"]["code"] == ("forbidden" if status == 403 else "unauthorized")
    assert "offer-" not in response.text


def test_unknown_offer_is_404(api: TestClient) -> None:
    response = api.get(f"{ROOT}/offer-nope", headers=OPS)
    assert response.status_code == 404
    assert response.json()["error"] == {"code": "not_found", "message": "Offer not found.", "details": None}


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_unsupported_methods_are_405(api: TestClient, path: str, method: str) -> None:
    assert getattr(api, method)(path, headers=OPS).status_code == 405


# --- Contract ------------------------------------------------------------------------------------

def test_list_contract(api: TestClient) -> None:
    page = _ok(api.get(ROOT, headers=OPS))
    assert (page["limit"], page["offset"], page["total"], page["has_more"]) == (50, 0, 3, False)
    assert [o["id"] for o in page["items"]] == SEEDED
    first = page["items"][0]
    assert set(first) == {
        "id", "job_id", "worker_id", "offered_at", "expires_at", "status", "priority", "response_at",
        "rejection_reason", "due", "worker_name", "worker_workforce_type", "worker_active", "job_status",
        "job_assigned_worker_id", "rejectable",  # Module 51
        "expirable",  # Module 53
        "job_summary",  # Instant contract v1: null in Operations reads
    }


def test_detail_contract(api: TestClient) -> None:
    offer = _ok(api.get(f"{ROOT}/offer-1002", headers=OPS))
    assert {k: offer[k] for k in ("id", "job_id", "worker_id", "status", "priority", "response_at",
                                  "rejection_reason", "due", "worker_name", "worker_workforce_type",
                                  "worker_active", "job_status", "job_assigned_worker_id")} == {
        "id": "offer-1002", "job_id": "job-1002", "worker_id": "w-2002", "status": "pending", "priority": "high",
        "response_at": None, "rejection_reason": None, "due": False, "worker_name": "Anita Sharma",
        "worker_workforce_type": "employee", "worker_active": True, "job_status": "assigned",
        "job_assigned_worker_id": "w-2002",
    }
    for key in ("offered_at", "expires_at"):
        assert offer[key].endswith("+00:00")
    # The list item and the detail are the same representation.
    listed = next(o for o in _ok(api.get(ROOT, headers=OPS))["items"] if o["id"] == "offer-1002")
    assert listed == offer


def test_no_phone_or_other_worker_data(api: TestClient) -> None:
    body = api.get(ROOT, headers=OPS).text
    assert "9123456780" not in body and "phone" not in body


# --- Pagination, ordering, filters ------------------------------------------------------------------

def test_pagination_is_bounded_and_deterministic(api: TestClient, seeded_database: Database) -> None:
    tie = NOW - timedelta(minutes=500)
    _write(seeded_database, *[_closed(f"offer-x{n}", "w-1001", 100 + n) for n in range(5)],
           _closed("offer-tie-a", "w-2002", 0, when=tie), _closed("offer-tie-b", "w-2002", 0, when=tie))
    everything = _ids(api)
    assert everything == SEEDED + [f"offer-x{n}" for n in range(5)] + ["offer-tie-b", "offer-tie-a"]
    pages = []
    for offset in range(0, 10, 4):
        page = _ok(api.get(f"{ROOT}?limit=4&offset={offset}", headers=OPS))
        assert (page["limit"], page["offset"], page["total"]) == (4, offset, 10)
        assert page["has_more"] == (offset + 4 < 10)
        pages += [o["id"] for o in page["items"]]
    assert pages == everything
    assert _ok(api.get(f"{ROOT}?offset=50", headers=OPS)) == {
        "items": [], "limit": 50, "offset": 50, "total": 10, "has_more": False}
    assert _ids(api) == everything  # stable across calls


@pytest.mark.parametrize("query", ["?limit=0", "?limit=101", "?offset=-1", "?status=PENDING", "?status=stuck",
                                   "?job_id=", "?worker_id=", f"?job_id={'x' * 65}"])
def test_invalid_parameters_are_422(api: TestClient, query: str) -> None:
    response = api.get(f"{ROOT}{query}", headers=OPS)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation"


def test_filters(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, _closed("offer-r", "w-2002", 120, status="rejected"),
           _closed("offer-e", "w-1001", 130, status="expired"))
    assert _ids(api, "?status=pending") == SEEDED
    assert _ids(api, "?status=rejected") == ["offer-r"]
    assert _ids(api, "?status=accepted") == []
    assert _ids(api, "?status=cancelled") == []
    assert _ids(api, "?job_id=job-1005") == ["offer-r", "offer-e"]
    assert _ids(api, "?worker_id=w-1001") == ["offer-1001", "offer-1003", "offer-e"]
    assert _ids(api, "?worker_id=w-2002&job_id=job-1005") == ["offer-r"]
    assert _ids(api, "?worker_id=w-2002&status=pending") == ["offer-1002"]
    assert _ids(api, "?job_id=job-nope") == [] and _ids(api, "?worker_id=w-nope") == []
    assert _ok(api.get(f"{ROOT}?job_id=job-1005&limit=1", headers=OPS))["total"] == 2


# --- Statuses and expiry semantics ------------------------------------------------------------------

def test_real_lifecycle_statuses_are_reported_as_stored(api: TestClient, seeded_database: Database) -> None:
    """Accepted, rejected and expired offers produced by the existing worker flows."""
    schedule_every_day(seeded_database, "w-1001", "w-2002")
    assert api.post("/api/v1/worker/offers/offer-1001/accept", headers=VENDOR).status_code == 200
    assert api.post("/api/v1/worker/offers/offer-1002/reject", headers=EMPLOYEE,
                    json={"reason": "Too far"}).status_code == 200
    _at(api, NOW + timedelta(days=1))
    assert api.get("/api/v1/worker/offers", headers=VENDOR).status_code == 200  # existing lazy expiry

    offers = {o["id"]: o for o in _ok(api.get(ROOT, headers=OPS))["items"]}
    accepted, rejected, expired = offers["offer-1001"], offers["offer-1002"], offers["offer-1003"]
    assert (accepted["status"], accepted["job_status"], accepted["job_assigned_worker_id"]) == (
        "accepted", "accepted", "w-1001")
    assert accepted["response_at"] is not None and accepted["due"] is False
    assert (rejected["status"], rejected["rejection_reason"], rejected["due"]) == ("rejected", "Too far", False)
    assert rejected["response_at"] is not None
    assert (expired["status"], expired["due"]) == ("expired", False)
    assert expired["response_at"] is not None


def test_due_is_reported_never_applied(api: TestClient, seeded_database: Database) -> None:
    later = NOW + timedelta(days=30)
    _at(api, later)
    items = _ok(api.get(ROOT, headers=OPS))["items"]
    assert [(o["status"], o["due"]) for o in items] == [("pending", True)] * 3
    assert _ids(api, "?status=pending") == SEEDED  # a due offer is still stored as pending
    assert _ok(api.get(f"{ROOT}/offer-1003", headers=OPS))["due"] is True
    with seeded_database.session_factory() as session:
        assert sorted(o.status for o in session.scalars(select(JobOffer))) == ["pending"] * 3
    _at(api, NOW)
    assert [o["due"] for o in _ok(api.get(ROOT, headers=OPS))["items"]] == [False] * 3


def test_due_boundary_matches_the_existing_expiry_condition(api: TestClient) -> None:
    offer = _ok(api.get(f"{ROOT}/offer-1001", headers=OPS))
    expires = datetime.fromisoformat(offer["expires_at"])
    _at(api, expires - timedelta(seconds=1))
    assert _ok(api.get(f"{ROOT}/offer-1001", headers=OPS))["due"] is False
    _at(api, expires)  # `_expire` expires at expires_at <= now
    assert _ok(api.get(f"{ROOT}/offer-1001", headers=OPS))["due"] is True


def test_closed_offers_are_never_due(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, _closed("offer-old", "w-1001", 10_000, status="rejected"))
    assert _ok(api.get(f"{ROOT}/offer-old", headers=OPS))["due"] is False


# --- Read-only guarantee -----------------------------------------------------------------------------

def _snapshot(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        return (
            sorted((j.id, j.status, j.assigned_worker_id, str(j.updated_at)) for j in session.scalars(select(Job))),
            sorted((o.id, o.status, str(o.response_at), str(o.updated_at)) for o in session.scalars(select(JobOffer))),
            session.scalar(select(func.count()).select_from(JobEvent)),
            sorted((w.id, w.active, str(w.updated_at)) for w in session.scalars(select(Worker))),
            sorted((a.worker_id, a.status) for a in session.scalars(select(WorkerAvailability))),
            sorted((c.worker_id, c.max_capacity) for c in session.scalars(select(WorkerCapacity))),
            sorted((s.id, s.active) for s in session.scalars(select(WorkerScheduleEntry))),
        )


def _record(db: Database) -> tuple[list[str], Any]:
    statements: list[str] = []

    def capture(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(db.engine, "before_cursor_execute", capture)
    return statements, lambda: event.remove(db.engine, "before_cursor_execute", capture)


READS = [ROOT, f"{ROOT}/offer-1001", f"{ROOT}/offer-1003", f"{ROOT}?status=pending",
         f"{ROOT}?job_id=job-1001", f"{ROOT}?worker_id=w-1001&limit=1&offset=1"]


@pytest.mark.parametrize("path", READS)
def test_reads_execute_only_selects_even_with_due_offers(api: TestClient, seeded_database: Database,
                                                        path: str) -> None:
    _at(api, NOW + timedelta(days=30))  # every seeded PENDING offer is now due
    before = _snapshot(seeded_database)
    statements, stop = _record(seeded_database)
    try:
        for _ in range(3):
            _ok(api.get(path, headers=OPS))
    finally:
        stop()
    assert statements, "the request ran no SQL at all"
    assert [s for s in statements if not s.upper().startswith("SELECT")] == []
    assert _snapshot(seeded_database) == before


def test_overdue_pending_offers_stay_pending_and_jobs_untouched(api: TestClient,
                                                               seeded_database: Database) -> None:
    _at(api, NOW + timedelta(days=30))
    with seeded_database.session_factory() as session:
        jobs_before = {j.id: (j.status, j.assigned_worker_id, j.updated_at) for j in session.scalars(select(Job))}
    for path in READS:
        _ok(api.get(path, headers=OPS))
    with seeded_database.session_factory() as session:
        assert sorted((o.id, o.status, o.response_at) for o in session.scalars(select(JobOffer))) == [
            (offer_id, "pending", None) for offer_id in SEEDED]
        assert {j.id: (j.status, j.assigned_worker_id, j.updated_at)
                for j in session.scalars(select(Job))} == jobs_before
        assert session.scalar(select(func.count()).select_from(JobEvent)) == 0

    # Control: an existing lazy-expiry read path (the worker's offer list) does expire them.
    _ok(api.get("/api/v1/worker/offers", headers=VENDOR))
    with seeded_database.session_factory() as session:
        assert session.get(JobOffer, "offer-1001").status == "expired"  # type: ignore[union-attr]


def test_no_mutating_lifecycle_code_is_called(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _at(api, NOW + timedelta(days=30))

    def forbidden(*_: Any, **__: Any) -> None:
        raise AssertionError("a read must not run offer lifecycle writes")

    for name in ("_expire", "expire_due_offers", "expire_due_offers_for_job", "reopen_for_dispatch",
                 "record_rejection", "accept_offer"):
        monkeypatch.setattr(offer_service, name, forbidden)
    monkeypatch.setattr(dispatch_service.DispatchService, "reconcile", forbidden)
    monkeypatch.setattr(dispatch_service, "lock_worker", forbidden)
    for path in READS:
        _ok(api.get(path, headers=OPS))
