"""Module 47A: Operations job read API —
GET /dev/operations/jobs, /dev/operations/jobs/{id}, /dev/operations/jobs/{id}/events.

Operations-only, strictly read-only (SELECT only: no reconcile, no lazy
expiry, no event), bounded pagination with optional status / territory_id
filters, newest first; complete event history, oldest first, including other
workers' events that the worker route hides."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from app.core.clock import get_now
from app.db.session import Database
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.schedule.models import WorkerScheduleEntry
from app.territories.models import ServiceTerritory
from app.workers.models import Worker
from tests.conftest import VENDOR, bearer

OPS = bearer("dev-operations:ops-1")
ROOT = "/api/v1/dev/operations/jobs"
T1, T2 = "t-north", "t-south"
BASE = datetime(2035, 1, 1, tzinfo=UTC)  # after every seeded job, so test jobs sort first


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)
            session.flush()


def _job(job_id: str, created_minutes: int, status: str = "ready_for_dispatch", territory: str | None = None,
         assigned: str | None = None) -> Job:
    created = BASE + timedelta(minutes=created_minutes)
    return Job(id=job_id, assigned_worker_id=assigned, customer_name="C", service_category="Cleaning",
               package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
               scheduled_at=BASE + timedelta(days=7), estimated_duration_minutes=60, priority="normal",
               status=status, territory_id=territory, created_at=created, updated_at=created)


@pytest.fixture
def territories(seeded_database: Database) -> None:
    _write(seeded_database, ServiceTerritory(id=T1, name="North", code="N", active=True),
           ServiceTerritory(id=T2, name="South", code="S", active=True))


def _count_jobs(db: Database) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(Job)) or 0


def _ok(response: Any) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


def _error(response: Any, status: int) -> dict[str, Any]:
    assert response.status_code == status, response.text
    return response.json()["error"]  # type: ignore[no-any-return]


def _snapshot(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        def rows(model: Any, *cols: str) -> list[tuple[Any, ...]]:
            return sorted(tuple(getattr(r, c) for c in cols) for r in session.scalars(select(model)))

        return (rows(Job, "id", "status", "assigned_worker_id", "territory_id", "updated_at"),
                rows(JobOffer, "id", "status", "response_at", "updated_at"),
                rows(JobEvent, "id", "event_type"),
                rows(Worker, "id", "active", "updated_at"),
                rows(WorkerScheduleEntry, "id", "updated_at"))


# --- Job list ---------------------------------------------------------------------------------


def test_operations_can_list_jobs(api: TestClient, seeded_database: Database) -> None:
    body = _ok(api.get(ROOT, headers=OPS))
    assert set(body) == {"items", "limit", "offset", "total", "has_more"}
    assert (body["limit"], body["offset"], body["total"], body["has_more"]) == (50, 0, _count_jobs(seeded_database),
                                                                                False)
    assert {j["id"] for j in body["items"]} == {"job-1001", "job-1002", "job-1003", "job-1004", "job-1005"}


def test_default_limit_is_bounded(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, *[_job(f"bulk-{n:03d}", n) for n in range(60)])
    body = _ok(api.get(ROOT, headers=OPS))
    assert (len(body["items"]), body["limit"], body["total"], body["has_more"]) == (50, 50, 65, True)


def test_explicit_limit_and_offset_page_through_everything_once(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, *[_job(f"bulk-{n:03d}", n) for n in range(12)])
    seen: list[str] = []
    offset = 0
    while True:
        body = _ok(api.get(ROOT, headers=OPS, params={"limit": 5, "offset": offset}))
        assert (body["limit"], body["offset"], body["total"]) == (5, offset, 17)
        seen += [j["id"] for j in body["items"]]
        if not body["has_more"]:
            break
        offset += 5
    assert len(seen) == len(set(seen)) == 17
    assert _ok(api.get(ROOT, headers=OPS, params={"offset": 17}))["items"] == []
    past_end = _ok(api.get(ROOT, headers=OPS, params={"offset": 500}))
    assert (past_end["items"], past_end["has_more"], past_end["total"]) == ([], False, 17)


def test_maximum_limit_is_enforced(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, *[_job(f"bulk-{n:03d}", n) for n in range(120)])
    assert len(_ok(api.get(ROOT, headers=OPS, params={"limit": 100}))["items"]) == 100
    assert _error(api.get(ROOT, headers=OPS, params={"limit": 101}), 422)["code"] == "validation"


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": -1}, {"limit": "ten"}, {"offset": -1},
                                    {"offset": "x"}, {"status": "on_hold"}, {"status": "READY_FOR_DISPATCH"},
                                    {"territory_id": ""}, {"territory_id": "x" * 65}])
def test_invalid_query_parameters_are_validation_errors(api: TestClient, params: dict[str, Any]) -> None:
    assert _error(api.get(ROOT, headers=OPS, params=params), 422)["code"] == "validation"


def test_ordering_is_newest_first_then_id_descending(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, _job("o-a", 10), _job("o-c", 20), _job("o-b", 20), _job("o-d", 5))
    ids = [j["id"] for j in _ok(api.get(ROOT, headers=OPS, params={"limit": 4}))["items"]]
    assert ids == ["o-c", "o-b", "o-a", "o-d"]  # created DESC; the tie at 20 breaks on id DESC
    again = [j["id"] for j in _ok(api.get(ROOT, headers=OPS, params={"limit": 4}))["items"]]
    assert again == ids


def test_status_filter_uses_backend_values(api: TestClient, seeded_database: Database) -> None:
    body = _ok(api.get(ROOT, headers=OPS, params={"status": "offered"}))
    assert sorted(j["id"] for j in body["items"]) == ["job-1001", "job-1003"]
    assert {j["status"] for j in body["items"]} == {"offered"}
    assert body["total"] == 2
    assert [j["id"] for j in _ok(api.get(ROOT, headers=OPS, params={"status": "ready_for_dispatch"}))["items"]] == [
        "job-1005"]


@pytest.mark.usefixtures("territories")
def test_territory_filter(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, _job("n-1", 1, territory=T1), _job("n-2", 2, territory=T1), _job("s-1", 3, territory=T2))
    body = _ok(api.get(ROOT, headers=OPS, params={"territory_id": T1}))
    assert ([j["id"] for j in body["items"]], body["total"]) == (["n-2", "n-1"], 2)
    assert {j["territory_id"] for j in body["items"]} == {T1}
    unknown = _ok(api.get(ROOT, headers=OPS, params={"territory_id": "t-nowhere"}))
    assert (unknown["items"], unknown["total"], unknown["has_more"]) == ([], 0, False)


@pytest.mark.usefixtures("territories")
def test_combined_filters(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, _job("n-ready", 1, territory=T1), _job("n-offered", 2, status="offered", territory=T1),
           _job("s-ready", 3, territory=T2))
    body = _ok(api.get(ROOT, headers=OPS, params={"status": "ready_for_dispatch", "territory_id": T1}))
    assert ([j["id"] for j in body["items"]], body["total"]) == (["n-ready"], 1)


def test_empty_result(api: TestClient) -> None:
    body = _ok(api.get(ROOT, headers=OPS, params={"status": "completed"}))
    assert body == {"items": [], "limit": 50, "offset": 0, "total": 0, "has_more": False}


def test_list_is_paginated_in_the_database(api: TestClient, seeded_database: Database) -> None:
    """Exactly three queries — count, one bounded page with the assigned
    worker joined, and (Phase 2.4C) ONE batched lookup of the page's
    follow-up re-cleans bounded by the page's ids: no full-table load, no
    per-job query."""
    _write(seeded_database, *[_job(f"bulk-{n:03d}", n, assigned="w-1001", status="accepted") for n in range(30)])
    statements, stop = _record(seeded_database)
    try:
        _ok(api.get(ROOT, headers=OPS, params={"limit": 10, "offset": 5}))
    finally:
        stop()
    job_queries = [s for s in statements if "FROM jobs" in s]
    assert len(job_queries) == 3
    follow_ups = [s for s in job_queries if "re_clean_of_job_id IN" in s]
    assert len(follow_ups) == 1 and follow_ups[0].count("?") + follow_ups[0].count("%(") <= 10  # the page only
    page = next(s for s in job_queries if "count(" not in s and s not in follow_ups)
    assert "ORDER BY jobs.created_at DESC, jobs.id DESC" in page and "LIMIT" in page and "OFFSET" in page


# --- Job detail ----------------------------------------------------------------------------------


def test_operations_can_read_a_job(api: TestClient) -> None:
    job = _ok(api.get(f"{ROOT}/job-1002", headers=OPS))
    assert (job["id"], job["status"], job["assigned_worker_id"], job["assigned_workforce_type"]) == (
        "job-1002", "assigned", "w-2002", "employee")


def test_detail_is_the_existing_job_representation_plus_territory(api: TestClient) -> None:
    ops = _ok(api.get(f"{ROOT}/job-1001", headers=OPS))
    worker_view = _ok(api.get("/api/v1/worker/jobs/job-1001", headers=VENDOR))  # w-1001 owns job-1001
    # Operations-only fields: the territory, and (Phase 2.4C) the re-clean issue / follow-ups.
    operations_only = {"territory_id": None, "re_clean_issue_id": None, "follow_up_job_ids": []}
    assert {name: ops.pop(name) for name in operations_only} == operations_only
    # S1-T6: the partner sees the customer's first name only, and gets their own fee and payment state.
    first = worker_view.pop("customer_first_name")
    assert worker_view.pop("customer_name") == first and ops["customer_name"].startswith(first)
    assert worker_view.pop("fee_minor") is not None and worker_view.pop("payment_state")
    partner_only = {"customer_first_name": None, "fee_minor": None, "payment_state": None}  # empty for Operations
    assert {name: ops[name] for name in partner_only} == partner_only
    assert {k: v for k, v in ops.items() if k not in {"customer_name", *partner_only}} == worker_view
    listed = next(j for j in _ok(api.get(ROOT, headers=OPS))["items"] if j["id"] == "job-1001")
    assert listed == {**ops, **operations_only}


@pytest.mark.usefixtures("territories")
def test_detail_includes_the_job_territory(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, _job("n-1", 1, territory=T1))
    assert _ok(api.get(f"{ROOT}/n-1", headers=OPS))["territory_id"] == T1


def test_unknown_job_is_404(api: TestClient) -> None:
    error = _error(api.get(f"{ROOT}/job-nope", headers=OPS), 404)
    assert (error["code"], error["message"]) == ("not_found", "Job not found.")


# --- Event history -----------------------------------------------------------------------------------


def _two_worker_history(db: Database) -> None:
    """A job first offered to w-1001 (rejected -> reopened), then offered to
    and accepted by w-2002: the shape Module 29 produces."""
    job = _job("h-1", 1, status="accepted", assigned="w-2002")
    first = JobOffer(id="h-offer-1", job_id="h-1", worker_id="w-1001", offered_at=BASE, expires_at=BASE + timedelta(1),
                     status="rejected", priority="normal", response_at=BASE, rejection_reason="busy")
    second = JobOffer(id="h-offer-2", job_id="h-1", worker_id="w-2002", offered_at=BASE, expires_at=BASE + timedelta(1),
                      status="accepted", priority="normal", response_at=BASE)
    t = [BASE + timedelta(minutes=m) for m in range(5)]
    events = [
        JobEvent(job_id="h-1", event_type="offered", from_status="ready_for_dispatch", to_status="offered",
                 actor_type="system", created_at=t[0], details={"offer_id": "h-offer-1", "worker_id": "w-1001"}),
        JobEvent(job_id="h-1", event_type="offer_rejected", actor_type="worker", actor_id="w-1001", created_at=t[1],
                 details={"offer_id": "h-offer-1", "reason": "busy"}),
        JobEvent(job_id="h-1", event_type="dispatch_reopened", from_status="offered", to_status="ready_for_dispatch",
                 actor_type="system", created_at=t[2],
                 details={"offer_id": "h-offer-1", "worker_id": "w-1001", "reason": "offer_rejected"}),
        JobEvent(job_id="h-1", event_type="offered", from_status="ready_for_dispatch", to_status="offered",
                 actor_type="system", created_at=t[3], details={"offer_id": "h-offer-2", "worker_id": "w-2002"}),
        JobEvent(job_id="h-1", event_type="accepted", from_status="offered", to_status="accepted",
                 actor_type="worker", actor_id="w-2002", created_at=t[4], details={"offer_id": "h-offer-2"}),
    ]
    with db.session_factory() as session, session.begin():
        session.add(job)
        session.flush()
        session.add_all([first, second])
        session.flush()
        session.add_all(events)


def test_operations_see_the_complete_history_oldest_first(api: TestClient, seeded_database: Database) -> None:
    _two_worker_history(seeded_database)
    items = _ok(api.get(f"{ROOT}/h-1/events", headers=OPS))["items"]
    assert [(e["event_type"], e["from_status"], e["to_status"], e["actor_type"], e["actor_id"]) for e in items] == [
        ("offered", "ready_for_dispatch", "offered", "system", None),
        ("offer_rejected", None, None, "worker", "w-1001"),
        ("dispatch_reopened", "offered", "ready_for_dispatch", "system", None),
        ("offered", "ready_for_dispatch", "offered", "system", None),
        ("accepted", "offered", "accepted", "worker", "w-2002"),
    ]
    assert [e["created_at"] for e in items] == sorted(e["created_at"] for e in items)
    assert set(items[0]) == {"id", "job_id", "event_type", "from_status", "to_status", "actor_type", "actor_id",
                             "created_at", "metadata"}
    assert items[1]["metadata"] == {"offer_id": "h-offer-1", "reason": "busy"}


def test_other_workers_events_are_visible_to_operations_only(api: TestClient, seeded_database: Database) -> None:
    _two_worker_history(seeded_database)
    ops = _ok(api.get(f"{ROOT}/h-1/events", headers=OPS))["items"]
    worker = _ok(api.get("/api/v1/worker/jobs/h-1/events", headers=bearer("dev:w-2002:employee")))["items"]
    assert len(ops) == 5 and len(worker) == 2  # the worker route hides w-1001's offer events
    assert {e["id"] for e in worker} < {e["id"] for e in ops}
    assert any(e["actor_id"] == "w-1001" for e in ops)


def test_ties_on_timestamp_keep_insertion_order(api: TestClient, seeded_database: Database) -> None:
    _write(seeded_database, _job("tie", 1))
    with seeded_database.session_factory() as session, session.begin():
        for kind in ("offered", "offer_rejected", "dispatch_reopened"):
            session.add(JobEvent(job_id="tie", event_type=kind, actor_type="system", created_at=BASE))
            session.flush()
    assert [e["event_type"] for e in _ok(api.get(f"{ROOT}/tie/events", headers=OPS))["items"]] == [
        "offered", "offer_rejected", "dispatch_reopened"]


def test_job_without_events_returns_an_empty_list(api: TestClient) -> None:
    assert _ok(api.get(f"{ROOT}/job-1005/events", headers=OPS)) == {"items": []}


def test_events_of_unknown_job_are_404(api: TestClient) -> None:
    error = _error(api.get(f"{ROOT}/job-nope/events", headers=OPS), 404)
    assert (error["code"], error["message"]) == ("not_found", "Job not found.")


# --- Authorization ---------------------------------------------------------------------------------

PATHS = [ROOT, f"{ROOT}/job-1001", f"{ROOT}/job-1001/events"]


@pytest.mark.parametrize("path", PATHS)
def test_operations_allowed(api: TestClient, path: str) -> None:
    _ok(api.get(path, headers=OPS))


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("headers, status", [
    (VENDOR, 403),                                  # a worker — even the job's own worker
    (bearer("dev:w-2002:employee"), 403),
    (bearer("dev-customer:job-1001"), 403),         # the job's customer
    (bearer("dev-quality:qa-1"), 403),
    ({}, 401),
    (bearer("not-a-token"), 401),
    (bearer("dev-operations:"), 401),
])
def test_everyone_else_is_denied(api: TestClient, path: str, headers: dict[str, str], status: int) -> None:
    error = _error(api.get(path, headers=headers), status)
    assert error["code"] == ("forbidden" if status == 403 else "unauthorized")


# --- Read-only guarantee ----------------------------------------------------------------------------


def _record(db: Database) -> tuple[list[str], Any]:
    statements: list[str] = []

    def capture(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(db.engine, "before_cursor_execute", capture)
    return statements, lambda: event.remove(db.engine, "before_cursor_execute", capture)


@pytest.fixture
def due_offers(api: TestClient) -> datetime:
    """Move the server clock past every seeded offer's expiry: the seed's
    PENDING offers (job-1001/1002/1003) are now due, so any lazy-expiry
    path would expire them."""
    later = datetime.now(UTC) + timedelta(days=30)
    api.app.dependency_overrides[get_now] = lambda: later  # type: ignore[attr-defined]
    return later


@pytest.mark.usefixtures("due_offers")
@pytest.mark.parametrize("path", PATHS + [f"{ROOT}/job-1002", f"{ROOT}/job-1003/events",
                                          f"{ROOT}?status=offered", f"{ROOT}?limit=1&offset=2"])
def test_reads_execute_only_selects_and_change_nothing(api: TestClient, seeded_database: Database,
                                                       path: str) -> None:
    before = _snapshot(seeded_database)
    statements, stop = _record(seeded_database)
    try:
        _ok(api.get(path, headers=OPS))
    finally:
        stop()
    assert statements, "the request ran no SQL at all"
    writes = [s for s in statements if not s.upper().startswith("SELECT")]
    assert writes == []
    assert _snapshot(seeded_database) == before


def test_reads_never_expire_due_offers(api: TestClient, seeded_database: Database, due_offers: datetime) -> None:
    def pending() -> list[str]:
        with seeded_database.session_factory() as session:
            return sorted(o.id for o in session.scalars(select(JobOffer).where(JobOffer.status == "pending")))

    assert pending() == ["offer-1001", "offer-1002", "offer-1003"]
    for path in PATHS + [f"{ROOT}/job-1003", f"{ROOT}/job-1003/events", f"{ROOT}?status=offered"]:
        _ok(api.get(path, headers=OPS))
    assert pending() == ["offer-1001", "offer-1002", "offer-1003"]   # still PENDING, though due
    with seeded_database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(JobEvent)) == 0

    # Control: an existing lazy-expiry read path (the worker's offer list) does expire them.
    _ok(api.get("/api/v1/worker/offers", headers=VENDOR))
    assert pending() == ["offer-1002"]   # w-1001's offers expired; w-2002's untouched


def test_reads_do_not_change_job_state(api: TestClient, seeded_database: Database, due_offers: datetime) -> None:
    with seeded_database.session_factory() as session:
        before = {j.id: (j.status, j.assigned_worker_id, j.updated_at) for j in session.scalars(select(Job))}
    for _ in range(3):
        for path in PATHS:
            _ok(api.get(path, headers=OPS))
    with seeded_database.session_factory() as session:
        after = {j.id: (j.status, j.assigned_worker_id, j.updated_at) for j in session.scalars(select(Job))}
    assert after == before
