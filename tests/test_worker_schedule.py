"""Module 34: worker work schedule foundation — when a worker is PLANNED to
work. Operations manage it; workers read their own; nothing else (availability,
capacity, eligibility, territory, dispatch) reads or changes because of it."""

from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.db.base import Base
from app.db.session import Database
from app.schedule.models import WorkerScheduleEntry
from app.schedule.service import SCHEDULE_TIMEZONE, is_scheduled_for
from tests.conftest import EMPLOYEE, VENDOR, bearer
from tests.test_schema_migration import _config, _config_x

OPS = bearer("dev-operations:ops-1")
OPS_SCHEDULE = "/api/v1/dev/operations/workers/{}/schedule"
MY_SCHEDULE = "/api/v1/worker/schedule"
W1, W2 = "w-1001", "w-2002"  # seeded vendor / employee
IST = SCHEDULE_TIMEZONE
WEEKDAYS = [{"day_of_week": d, "start_time": "09:00", "end_time": "18:00"} for d in (0, 1)]


def _put(api: TestClient, entries: list[dict[str, Any]], worker_id: str = W1,
         headers: dict[str, str] = OPS) -> Any:
    return api.put(OPS_SCHEDULE.format(worker_id), headers=headers, json={"entries": entries})


def _blocks(body: dict[str, Any]) -> list[tuple[int, str, str, bool]]:
    return [(e["day_of_week"], e["start_time"], e["end_time"], e["active"]) for e in body["entries"]]


def _rows(db: Database) -> list[tuple[str, int, time, time, bool]]:
    with db.session_factory() as session:
        return [(r.worker_id, r.day_of_week, r.start_time, r.end_time, r.active)
                for r in session.query(WorkerScheduleEntry).order_by(WorkerScheduleEntry.day_of_week,
                                                                       WorkerScheduleEntry.start_time)]


# --- Operations management ---------------------------------------------------------------------


def test_operations_create_and_read_a_schedule(api: TestClient) -> None:
    response = _put(api, WEEKDAYS + [{"day_of_week": 5, "start_time": "09:00", "end_time": "13:00"}])
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["worker_id"], body["workforce_type"], body["worker_active"]) == (W1, "vendor_worker", True)
    assert _blocks(body) == [(0, "09:00", "18:00", True), (1, "09:00", "18:00", True), (5, "09:00", "13:00", True)]
    read = api.get(OPS_SCHEDULE.format(W1), headers=OPS).json()
    assert read == body
    assert _blocks(api.get(OPS_SCHEDULE.format(W1), headers=OPS, params={"day_of_week": 5}).json()) == [
        (5, "09:00", "13:00", True)]


def test_put_replaces_the_schedule_and_deactivates_what_is_left_out(api: TestClient, seeded_database: Database) -> None:
    first = _put(api, WEEKDAYS).json()
    monday_id = first["entries"][0]["id"]
    second = _put(api, [WEEKDAYS[0], {"day_of_week": 2, "start_time": "10:00", "end_time": "16:00"}]).json()
    assert _blocks(second) == [(0, "09:00", "18:00", True), (1, "09:00", "18:00", False), (2, "10:00", "16:00", True)]
    assert second["entries"][0]["id"] == monday_id  # updated in place, not recreated
    assert len(_rows(seeded_database)) == 3  # nothing deleted
    # Idempotent: the same PUT again changes nothing.
    assert _put(api, [WEEKDAYS[0], {"day_of_week": 2, "start_time": "10:00", "end_time": "16:00"}]).json() == second
    # Putting a block back reactivates its row.
    third = _put(api, WEEKDAYS).json()
    assert [e["id"] for e in third["entries"] if e["active"]][:1] == [monday_id]
    assert len(_rows(seeded_database)) == 3


def test_empty_put_deactivates_everything(api: TestClient) -> None:
    _put(api, WEEKDAYS)
    assert [b[3] for b in _blocks(_put(api, []).json())] == [False, False]
    assert api.get(MY_SCHEDULE, headers=VENDOR).json()["entries"] == []


def test_multiple_blocks_on_a_day_and_adjacent_blocks(api: TestClient) -> None:
    entries = [{"day_of_week": 0, "start_time": "14:00", "end_time": "18:00"},
               {"day_of_week": 0, "start_time": "09:00", "end_time": "13:00"},
               {"day_of_week": 0, "start_time": "13:00", "end_time": "14:00"}]  # adjacent on both sides
    response = _put(api, entries)
    assert response.status_code == 200, response.text
    assert _blocks(response.json()) == [(0, "09:00", "13:00", True), (0, "13:00", "14:00", True),
                                        (0, "14:00", "18:00", True)]


def test_inactive_entries_are_stored_hidden_from_the_worker_and_may_overlap(api: TestClient) -> None:
    entries = [{"day_of_week": 0, "start_time": "09:00", "end_time": "13:00"},
               {"day_of_week": 0, "start_time": "12:00", "end_time": "17:00", "active": False}]
    body = _put(api, entries).json()
    assert _blocks(body) == [(0, "09:00", "13:00", True), (0, "12:00", "17:00", False)]
    assert _blocks(api.get(MY_SCHEDULE, headers=VENDOR).json()) == [(0, "09:00", "13:00", True)]


def test_inactive_worker_cannot_be_given_an_active_schedule(api: TestClient, seeded_database: Database) -> None:
    from app.workers.models import Worker

    _put(api, WEEKDAYS)
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, W1).active = False  # type: ignore[union-attr]
    response = _put(api, WEEKDAYS)
    assert response.status_code == 409
    assert _put(api, []).status_code == 200  # clearing is fine
    body = api.get(OPS_SCHEDULE.format(W1), headers=OPS).json()
    assert body["worker_active"] is False and [b[3] for b in _blocks(body)] == [False, False]


def test_unknown_worker_is_404(api: TestClient) -> None:
    assert _put(api, WEEKDAYS, worker_id="w-nobody").status_code == 404
    assert api.get(OPS_SCHEDULE.format("w-nobody"), headers=OPS).status_code == 404


# --- Validation ----------------------------------------------------------------------------------


@pytest.mark.parametrize("entry", [
    {"day_of_week": 7, "start_time": "09:00", "end_time": "10:00"},
    {"day_of_week": -1, "start_time": "09:00", "end_time": "10:00"},
    {"day_of_week": "monday", "start_time": "09:00", "end_time": "10:00"},
    {"day_of_week": 0, "start_time": "9:00", "end_time": "10:00"},
    {"day_of_week": 0, "start_time": "24:00", "end_time": "10:00"},
    {"day_of_week": 0, "start_time": "09:60", "end_time": "10:00"},
    {"day_of_week": 0, "start_time": "09:00:00", "end_time": "10:00"},
    {"day_of_week": 0, "start_time": "09:00+05:30", "end_time": "10:00"},
    {"day_of_week": 0, "start_time": "10:00", "end_time": "10:00"},  # empty
    {"day_of_week": 0, "start_time": "22:00", "end_time": "06:00"},  # overnight
    {"day_of_week": 0, "start_time": "09:00"},
    {"day_of_week": 0, "start_time": "09:00", "end_time": "10:00", "worker_id": "w-2002"},
])
def test_invalid_entries_are_rejected(api: TestClient, seeded_database: Database, entry: dict[str, Any]) -> None:
    response = _put(api, [entry])
    assert response.status_code == 422, response.text
    assert _rows(seeded_database) == []


@pytest.mark.parametrize("entries", [
    [WEEKDAYS[0], WEEKDAYS[0]],  # duplicate block
    [WEEKDAYS[0], {**WEEKDAYS[0], "active": False}],  # duplicate block, whatever its state
    [{"day_of_week": 0, "start_time": "09:00", "end_time": "13:00"},
     {"day_of_week": 0, "start_time": "12:00", "end_time": "17:00"}],  # overlap
    [{"day_of_week": 3, "start_time": "09:00", "end_time": "18:00"},
     {"day_of_week": 3, "start_time": "10:00", "end_time": "11:00"}],  # contained
])
def test_duplicate_and_overlapping_blocks_are_rejected(api: TestClient, seeded_database: Database,
                                                       entries: list[dict[str, Any]]) -> None:
    _put(api, [WEEKDAYS[1]])
    before = _rows(seeded_database)
    response = _put(api, entries)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation"
    assert _rows(seeded_database) == before  # nothing written


def test_invalid_day_filter_is_rejected(api: TestClient) -> None:
    assert api.get(MY_SCHEDULE, headers=VENDOR, params={"day_of_week": 7}).status_code == 422
    assert api.get(OPS_SCHEDULE.format(W1), headers=OPS, params={"day_of_week": "x"}).status_code == 422


def test_database_enforces_simple_invariants(seeded_database: Database) -> None:
    for values in ({"day_of_week": 7, "start_time": time(9), "end_time": time(10)},
                   {"day_of_week": 0, "start_time": time(10), "end_time": time(9)}):
        with seeded_database.session_factory() as session:
            session.add(WorkerScheduleEntry(id="x", worker_id=W1, active=True, **values))
            with pytest.raises(IntegrityError):
                session.commit()


# --- Worker read / authorization -------------------------------------------------------------------


def test_worker_reads_only_their_own_active_schedule(api: TestClient) -> None:
    _put(api, WEEKDAYS)
    _put(api, [{"day_of_week": 4, "start_time": "08:00", "end_time": "12:00"}], worker_id=W2)
    mine = api.get(MY_SCHEDULE, headers=VENDOR).json()
    assert (mine["worker_id"], _blocks(mine)) == (W1, [(0, "09:00", "18:00", True), (1, "09:00", "18:00", True)])
    assert _blocks(api.get(MY_SCHEDULE, headers=VENDOR, params={"day_of_week": 1}).json()) == [
        (1, "09:00", "18:00", True)]
    assert _blocks(api.get(MY_SCHEDULE, headers=EMPLOYEE).json()) == [(4, "08:00", "12:00", True)]
    # The worker route takes no worker id: another worker's id is simply ignored.
    assert api.get(MY_SCHEDULE, headers=VENDOR, params={"worker_id": W2}).json() == mine


def test_worker_cannot_write_or_use_operations_routes(api: TestClient, seeded_database: Database) -> None:
    for method in ("put", "post", "patch", "delete"):
        assert getattr(api, method)(MY_SCHEDULE, headers=VENDOR).status_code == 405
    assert _put(api, WEEKDAYS, headers=VENDOR).status_code == 403
    assert api.get(OPS_SCHEDULE.format(W2), headers=VENDOR).status_code == 403
    assert api.get(OPS_SCHEDULE.format(W1), headers=VENDOR).status_code == 403  # even their own
    assert _rows(seeded_database) == []


@pytest.mark.parametrize("token", ["dev-customer:job-1001", "dev-quality:qa-1"])
def test_customer_and_quality_have_no_access(api: TestClient, token: str) -> None:
    headers = bearer(token)
    assert api.get(MY_SCHEDULE, headers=headers).status_code == 401  # not a worker token, as on every worker route
    assert api.get(OPS_SCHEDULE.format(W1), headers=headers).status_code == 403
    assert _put(api, WEEKDAYS, headers=headers).status_code == 403


def test_schedule_routes_need_a_token(api: TestClient) -> None:
    assert api.get(MY_SCHEDULE).status_code == 401
    assert api.get(OPS_SCHEDULE.format(W1)).status_code == 401


# --- Evaluation ------------------------------------------------------------------------------------

MONDAY = datetime(2030, 1, 7, tzinfo=IST)


def test_is_scheduled_for_inside_outside_and_at_the_boundaries(api: TestClient, seeded_database: Database) -> None:
    assert MONDAY.weekday() == 0
    _put(api, [{"day_of_week": 0, "start_time": "09:00", "end_time": "13:00"},
               {"day_of_week": 0, "start_time": "14:00", "end_time": "18:00"}])
    expected = {(8, 59): False, (9, 0): True, (12, 59): True, (13, 0): False, (13, 30): False,
                (14, 0): True, (17, 59): True, (18, 0): False}
    with seeded_database.session_factory() as session:
        for (hour, minute), scheduled in expected.items():
            assert is_scheduled_for(session, W1, MONDAY.replace(hour=hour, minute=minute)) is scheduled, (hour, minute)
        assert is_scheduled_for(session, W1, MONDAY.replace(day=8, hour=10)) is False  # Tuesday
        assert is_scheduled_for(session, W2, MONDAY.replace(hour=10)) is False  # no schedule


def test_is_scheduled_for_uses_the_operating_timezone(api: TestClient, seeded_database: Database) -> None:
    """Schedule times are IST wall-clock; instants are compared in IST, and a
    naive datetime is UTC (the backend convention)."""
    _put(api, [{"day_of_week": 0, "start_time": "09:00", "end_time": "13:00"}])
    with seeded_database.session_factory() as session:
        assert is_scheduled_for(session, W1, datetime(2030, 1, 7, 3, 30, tzinfo=UTC)) is True  # 09:00 IST
        assert is_scheduled_for(session, W1, datetime(2030, 1, 7, 3, 29, tzinfo=UTC)) is False  # 08:59 IST
        assert is_scheduled_for(session, W1, datetime(2030, 1, 7, 3, 30)) is True  # naive = UTC
        assert is_scheduled_for(session, W1, datetime(2030, 1, 7, 9, 30)) is False  # 15:00 IST


def test_inactive_entries_never_schedule(api: TestClient, seeded_database: Database) -> None:
    _put(api, [{"day_of_week": 0, "start_time": "09:00", "end_time": "13:00", "active": False}])
    with seeded_database.session_factory() as session:
        assert is_scheduled_for(session, W1, MONDAY.replace(hour=10)) is False
    _put(api, [{"day_of_week": 0, "start_time": "09:00", "end_time": "13:00"}])
    with seeded_database.session_factory() as session:
        assert is_scheduled_for(session, W1, MONDAY.replace(hour=10)) is True


# --- No effect on the other layers ---------------------------------------------------------------

_OTHER_TABLES = ["workers", "worker_availability", "worker_capacity", "worker_skills", "worker_qualifications",
                 "service_territories", "worker_service_territories", "jobs", "job_offers", "job_events"]


def _snapshot(db: Database) -> dict[str, list[Any]]:
    with db.engine.connect() as connection:
        return {t: [tuple(r) for r in connection.execute(text(f"SELECT * FROM {t} ORDER BY 1"))]
                for t in _OTHER_TABLES}


def test_schedule_changes_touch_no_other_layer(api: TestClient, seeded_database: Database) -> None:
    """Availability, capacity, eligibility, territory coverage and dispatch
    read the same before and after scheduling (or unscheduling) workers.
    (Module 36: dispatch now filters on the schedule at the job's service
    time; job-1005 is at 19:30 IST, outside these blocks, so the preview is
    unchanged and nobody is scheduled for it.)"""
    ops = "/api/v1/dev/operations"
    api.put(f"{ops}/territories/t-1", headers=OPS, json={"name": "T1", "code": "T1"})
    api.put(f"{ops}/workers/{W1}/territories/t-1", headers=OPS, json={"active": True})

    def reads() -> list[Any]:
        return [
            api.get("/api/v1/worker/availability", headers=VENDOR).json()["status"],
            api.get("/api/v1/worker/capacity", headers=VENDOR).json()["has_capacity"],
            api.get("/api/v1/worker/eligibility", headers=VENDOR).json(),
            api.get(f"{ops}/territories/t-1/coverage", headers=OPS).json(),
            api.post("/api/v1/dev/dispatch/jobs/job-1005/preview", headers=OPS).json()["candidates"],
        ]

    before, tables = reads(), _snapshot(seeded_database)
    _put(api, WEEKDAYS)
    _put(api, WEEKDAYS, worker_id=W2)
    assert reads() == before
    _put(api, [])
    assert reads() == before
    assert _snapshot(seeded_database) == tables
    assert all("scheduled_off" in c["exclusion_reasons"] for c in before[4])
    offer = api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS, json={"valid_for_minutes": 30})
    assert offer.status_code == 409  # Module 36: no worker is scheduled at the job's service time


def test_unscheduled_worker_keeps_their_availability(api: TestClient) -> None:
    api.put("/api/v1/worker/availability", headers=EMPLOYEE, json={"status": "available"})
    assert api.get(MY_SCHEDULE, headers=EMPLOYEE).json()["entries"] == []
    assert api.get("/api/v1/worker/availability", headers=EMPLOYEE).json()["status"] == "available"
    _put(api, WEEKDAYS, worker_id=W2)
    api.put("/api/v1/worker/availability", headers=EMPLOYEE, json={"status": "unavailable"})
    # Scheduled but unavailable: both facts stand, neither changes the other.
    assert api.get("/api/v1/worker/availability", headers=EMPLOYEE).json()["status"] == "unavailable"
    assert len(api.get(MY_SCHEDULE, headers=EMPLOYEE).json()["entries"]) == 2


# --- Migration 0010 --------------------------------------------------------------------------------


@pytest.fixture
def sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'migrate.db'}"


def _schedule_row(url: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(
            "INSERT INTO workers (id, workforce_type, name, phone, service_category, active, created_at, updated_at) "
            "VALUES ('w-1', 'employee', 'A', '1', 'Cleaning', 1, '2030-01-01', '2030-01-01')"))
        connection.execute(text(
            "INSERT INTO worker_schedule_entries (id, worker_id, day_of_week, start_time, end_time, active) "
            "VALUES ('s-1', 'w-1', 0, '09:00:00.000000', '18:00:00.000000', 1)"))


def test_migration_upgrade_creates_the_table(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "0009_service_territories")
    command.upgrade(_config(sqlite_url), "head")
    inspector = inspect(create_engine(sqlite_url))
    assert "worker_schedule_entries" in inspector.get_table_names()
    assert "ix_worker_schedule_entries_worker_id_day_of_week" in {
        ix["name"] for ix in inspector.get_indexes("worker_schedule_entries")}
    assert {fk["referred_table"] for fk in inspector.get_foreign_keys("worker_schedule_entries")} == {"workers"}
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_migration_downgrades_an_empty_table_and_reupgrades(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    command.downgrade(_config(sqlite_url), "0009_service_territories")
    assert "worker_schedule_entries" not in inspect(create_engine(sqlite_url)).get_table_names()
    command.upgrade(_config(sqlite_url), "head")
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_migration_downgrade_refuses_to_drop_schedules(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    _schedule_row(sqlite_url)
    with pytest.raises(RuntimeError, match="1 worker schedule row"):
        command.downgrade(_config(sqlite_url), "0009_service_territories")
    with create_engine(sqlite_url).connect() as connection:
        assert MigrationContext.configure(connection).get_current_revision() == "0010_worker_schedules"
        assert connection.execute(text("SELECT COUNT(*) FROM worker_schedule_entries")).scalar_one() == 1
    command.downgrade(_config_x(sqlite_url, discard_worker_schedules="true"), "0009_service_territories")
    inspector = inspect(create_engine(sqlite_url))
    assert "worker_schedule_entries" not in inspector.get_table_names()
    assert "workers" in inspector.get_table_names()  # nothing else touched
    with create_engine(sqlite_url).connect() as connection:
        assert connection.execute(text("SELECT id FROM workers")).scalars().all() == ["w-1"]
    command.upgrade(_config(sqlite_url), "head")


def test_migration_offline_downgrade_needs_the_flag(capsys: pytest.CaptureFixture[str]) -> None:
    url = "postgresql://user:pass@localhost/ecohomely"
    with pytest.raises(RuntimeError, match="discard_worker_schedules"):
        command.downgrade(_config(url), "0010_worker_schedules:0009_service_territories", sql=True)
    command.downgrade(_config_x(url, discard_worker_schedules="true"),
                      "0010_worker_schedules:0009_service_territories", sql=True)
    assert "DROP TABLE worker_schedule_entries" in capsys.readouterr().out


def test_migration_renders_for_postgresql(capsys: pytest.CaptureFixture[str]) -> None:
    command.upgrade(_config("postgresql://user:pass@localhost/ecohomely"),
                    "0009_service_territories:0010_worker_schedules", sql=True)
    ddl = capsys.readouterr().out
    for expected in ("CREATE TABLE worker_schedule_entries", "start_time TIME WITHOUT TIME ZONE NOT NULL",
                     "CONSTRAINT ck_worker_schedule_entries_day_of_week_valid CHECK (day_of_week >= 0 AND "
                     "day_of_week <= 6)", "CONSTRAINT uq_worker_schedule_entries_block UNIQUE"):
        assert expected in ddl, expected
