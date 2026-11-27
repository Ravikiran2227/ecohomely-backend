"""Module 35: date-specific schedule exceptions (day_off / working_override)
over the Module 34 weekly schedule. Operations manage them; workers read
their own; `is_scheduled_for` checks them first. Nothing else changes.

Weekly schedule used here (w-1001): Monday and Wednesday 09:00-18:00,
Saturday 09:00-13:00. 2026-10-12 is a Monday, 2026-10-14 a Wednesday,
2026-10-17 a Saturday."""

from datetime import UTC, date, datetime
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
from app.schedule.models import WorkerScheduleException
from app.schedule.service import SCHEDULE_TIMEZONE, is_scheduled_for
from tests.conftest import EMPLOYEE, VENDOR, bearer
from tests.test_schema_migration import _config, _config_x
from tests.test_worker_schedule import _snapshot

OPS = bearer("dev-operations:ops-1")
ROOT = "/api/v1/dev/operations/workers/{}/schedule"
MINE = "/api/v1/worker/schedule/exceptions"
W1, W2 = "w-1001", "w-2002"
MON, WED, SAT = date(2026, 10, 12), date(2026, 10, 14), date(2026, 10, 17)
IST = SCHEDULE_TIMEZONE
DAY_OFF = {"exception_type": "day_off", "reason": "leave"}


@pytest.fixture(autouse=True)
def _weekly(api: TestClient) -> None:
    assert (MON.weekday(), WED.weekday(), SAT.weekday()) == (0, 2, 5)
    response = api.put(ROOT.format(W1), headers=OPS, json={"entries": [
        {"day_of_week": 0, "start_time": "09:00", "end_time": "18:00"},
        {"day_of_week": 2, "start_time": "09:00", "end_time": "18:00"},
        {"day_of_week": 5, "start_time": "09:00", "end_time": "13:00"}]})
    assert response.status_code == 200, response.text


def _override(*blocks: tuple[str, str], reason: str | None = None) -> dict[str, Any]:
    return {"exception_type": "working_override", "reason": reason,
            "blocks": [{"start_time": s, "end_time": e} for s, e in blocks]}


def _put(api: TestClient, on: date | str, body: dict[str, Any], worker_id: str = W1,
         headers: dict[str, str] = OPS) -> Any:
    return api.put(f"{ROOT.format(worker_id)}/exceptions/{on}", headers=headers, json=body)


def _delete(api: TestClient, on: date | str, worker_id: str = W1, headers: dict[str, str] = OPS) -> Any:
    return api.delete(f"{ROOT.format(worker_id)}/exceptions/{on}", headers=headers)


def _ops_list(api: TestClient, worker_id: str = W1, **params: Any) -> list[dict[str, Any]]:
    response = api.get(f"{ROOT.format(worker_id)}/exceptions", headers=OPS, params=params)
    assert response.status_code == 200, response.text
    return response.json()["items"]  # type: ignore[no-any-return]


def _summary(items: list[dict[str, Any]]) -> list[tuple[str, str, bool, list[tuple[str, str]]]]:
    return [(i["exception_date"], i["exception_type"], i["active"],
             [(b["start_time"], b["end_time"]) for b in i["blocks"]]) for i in items]


def _at(db: Database, on: date, hour: int, minute: int = 0, worker_id: str = W1) -> bool:
    with db.session_factory() as session:
        return is_scheduled_for(session, worker_id, datetime(on.year, on.month, on.day, hour, minute, tzinfo=IST))


# --- Operations management ---------------------------------------------------------------------


def test_create_day_off(api: TestClient) -> None:
    response = _put(api, MON, DAY_OFF)
    assert response.status_code == 200, response.text
    body = response.json()
    assert {k: body[k] for k in ("worker_id", "exception_date", "exception_type", "reason", "active", "blocks")} == {
        "worker_id": W1, "exception_date": "2026-10-12", "exception_type": "day_off", "reason": "leave",
        "active": True, "blocks": []}


def test_create_working_override_with_several_blocks(api: TestClient) -> None:
    body = _put(api, WED, _override(("14:00", "18:00"), ("09:00", "13:00"))).json()
    assert (body["exception_type"], body["reason"]) == ("working_override", None)
    assert body["blocks"] == [{"start_time": "09:00", "end_time": "13:00"},
                              {"start_time": "14:00", "end_time": "18:00"}]


def test_put_replaces_the_dates_exception_and_keeps_the_old_row(api: TestClient) -> None:
    first = _put(api, MON, DAY_OFF).json()
    assert _put(api, MON, DAY_OFF).json()["id"] == first["id"]  # identical repeat: no change
    second = _put(api, MON, _override(("10:00", "14:00"))).json()
    assert second["id"] != first["id"]
    assert _summary(_ops_list(api)) == [("2026-10-12", "working_override", True, [("10:00", "14:00")])]
    assert _summary(_ops_list(api, include_inactive=True)) == [
        ("2026-10-12", "day_off", False, []), ("2026-10-12", "working_override", True, [("10:00", "14:00")])]


def test_delete_deactivates_only_that_dates_exception(api: TestClient, seeded_database: Database) -> None:
    _put(api, MON, DAY_OFF)
    _put(api, WED, _override(("10:00", "14:00")))
    weekly = api.get(ROOT.format(W1), headers=OPS).json()
    response = _delete(api, MON)
    assert response.status_code == 200
    assert (response.json()["exception_date"], response.json()["active"]) == ("2026-10-12", False)
    assert _summary(_ops_list(api)) == [("2026-10-14", "working_override", True, [("10:00", "14:00")])]
    assert api.get(ROOT.format(W1), headers=OPS).json() == weekly  # weekly schedule untouched
    assert _delete(api, MON).status_code == 404  # nothing active any more
    with seeded_database.session_factory() as session:
        assert session.query(WorkerScheduleException).count() == 2  # deactivated, not deleted


def test_operations_list_filters_by_date(api: TestClient) -> None:
    for on in (MON, WED, SAT):
        _put(api, on, DAY_OFF)
    assert [i["exception_date"] for i in _ops_list(api, from_date="2026-10-13")] == ["2026-10-14", "2026-10-17"]
    assert [i["exception_date"] for i in _ops_list(api, to_date="2026-10-14")] == ["2026-10-12", "2026-10-14"]
    assert [i["exception_date"] for i in _ops_list(api, from_date="2026-10-14", to_date="2026-10-14")] == [
        "2026-10-14"]


def test_unknown_worker_is_404(api: TestClient) -> None:
    assert _put(api, MON, DAY_OFF, worker_id="w-nobody").status_code == 404
    assert _delete(api, MON, worker_id="w-nobody").status_code == 404
    assert api.get(f"{ROOT.format('w-nobody')}/exceptions", headers=OPS).status_code == 404


def test_inactive_worker_can_be_given_a_day_off_but_no_working_hours(api: TestClient,
                                                                     seeded_database: Database) -> None:
    from app.workers.models import Worker

    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, W1).active = False  # type: ignore[union-attr]
    assert _put(api, MON, _override(("10:00", "12:00"))).status_code == 409
    assert _put(api, MON, DAY_OFF).status_code == 200


def test_past_dates_are_allowed_and_imply_no_attendance(api: TestClient, seeded_database: Database) -> None:
    before = _snapshot(seeded_database)
    body = _put(api, "2020-01-06", DAY_OFF).json()
    assert set(body) == {"id", "worker_id", "exception_date", "exception_type", "reason", "active", "blocks",
                         "updated_at"}  # a plan override only: no attendance fields
    assert _snapshot(seeded_database) == before  # no job, offer or other record follows from it
    assert _at(seeded_database, date(2020, 1, 6), 10) is False  # evaluated like any other date


# --- Validation ----------------------------------------------------------------------------------


@pytest.mark.parametrize("on", ["2026-02-30", "2026-13-01", "12-10-2026", "tomorrow", "2026-10-12T00:00"])
def test_invalid_date_is_rejected(api: TestClient, on: str) -> None:
    assert _put(api, on, DAY_OFF).status_code == 422


@pytest.mark.parametrize("body", [
    {"exception_type": "leave"},
    {"exception_type": "DAY_OFF"},  # stored values are lower-case, like every enum here
    {"exception_type": "holiday"},
    {},
])
def test_invalid_exception_type_is_rejected(api: TestClient, body: dict[str, Any]) -> None:
    assert _put(api, MON, body).status_code == 422


@pytest.mark.parametrize("body", [
    {**DAY_OFF, "blocks": [{"start_time": "09:00", "end_time": "10:00"}]},  # day_off with times
    {**DAY_OFF, "start_time": "09:00", "end_time": "10:00"},
    _override(),  # override without blocks
    {"exception_type": "working_override", "blocks": [{"start_time": "09:00"}]},
    _override(("10:00", "10:00")),  # start == end
    _override(("14:00", "10:00")),  # start > end / overnight
    _override(("9:00", "10:00")),
    _override(("09:00", "24:00")),
    _override(("09:00", "13:00"), ("09:00", "13:00")),  # duplicate block
    _override(("09:00", "13:00"), ("12:00", "17:00")),  # overlap
    _override(("09:00", "18:00"), ("10:00", "11:00")),  # contained
    {**DAY_OFF, "worker_id": W2},
])
def test_invalid_payloads_are_rejected_before_any_write(api: TestClient, body: dict[str, Any]) -> None:
    _put(api, MON, DAY_OFF)
    before = _ops_list(api, include_inactive=True)
    response = _put(api, MON, body)
    assert response.status_code == 422, response.text
    assert _ops_list(api, include_inactive=True) == before


def test_adjacent_blocks_are_allowed(api: TestClient) -> None:
    response = _put(api, SAT, _override(("09:00", "13:00"), ("13:00", "17:00")))
    assert response.status_code == 200, response.text


def test_invalid_date_filters_are_rejected(api: TestClient) -> None:
    assert api.get(MINE, headers=VENDOR, params={"from_date": "2026-10-20", "to_date": "2026-10-10"}).status_code == 422
    assert api.get(MINE, headers=VENDOR, params={"from_date": "soon"}).status_code == 422
    assert api.get(f"{ROOT.format(W1)}/exceptions", headers=OPS,
                   params={"from_date": "2026-10-20", "to_date": "2026-10-10"}).status_code == 422


def test_day_off_and_working_override_cannot_coexist(api: TestClient, seeded_database: Database) -> None:
    _put(api, MON, DAY_OFF)
    _put(api, MON, _override(("10:00", "14:00")))
    assert [i["exception_type"] for i in _ops_list(api, from_date=MON, to_date=MON)] == ["working_override"]
    with seeded_database.session_factory() as session:  # the database keeps one active row per date
        session.add(WorkerScheduleException(id="x", worker_id=W1, exception_date=MON, exception_type="day_off",
                                            active=True))
        with pytest.raises(IntegrityError):
            session.commit()


def test_database_rejects_unknown_types(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session:
        session.add(WorkerScheduleException(id="x", worker_id=W1, exception_date=MON, exception_type="leave",
                                            active=True))
        with pytest.raises(IntegrityError):
            session.commit()


# --- Worker read / authorization -----------------------------------------------------------------


def test_worker_reads_only_their_own_active_exceptions(api: TestClient) -> None:
    _put(api, MON, DAY_OFF)
    _put(api, WED, _override(("10:00", "14:00")))
    _put(api, SAT, DAY_OFF)
    _delete(api, SAT)
    _put(api, MON, DAY_OFF, worker_id=W2)
    mine = api.get(MINE, headers=VENDOR).json()
    assert mine["worker_id"] == W1
    assert _summary(mine["items"]) == [("2026-10-12", "day_off", True, []),
                                       ("2026-10-14", "working_override", True, [("10:00", "14:00")])]
    assert [i["exception_date"] for i in api.get(MINE, headers=VENDOR, params={"from_date": "2026-10-13"})
            .json()["items"]] == ["2026-10-14"]
    assert [i["worker_id"] for i in api.get(MINE, headers=EMPLOYEE).json()["items"]] == [W2]
    # The route takes no worker id: one supplied is ignored.
    assert api.get(MINE, headers=VENDOR, params={"worker_id": W2}).json() == mine


def test_worker_cannot_write_exceptions(api: TestClient) -> None:
    for method in ("put", "post", "patch", "delete"):
        assert getattr(api, method)(MINE, headers=VENDOR).status_code == 405
    assert _put(api, MON, DAY_OFF, headers=VENDOR).status_code == 403
    assert _delete(api, MON, headers=VENDOR).status_code == 403
    assert api.get(f"{ROOT.format(W1)}/exceptions", headers=VENDOR).status_code == 403
    assert api.get(f"{ROOT.format(W2)}/exceptions", headers=VENDOR).status_code == 403
    assert _ops_list(api, include_inactive=True) == []


@pytest.mark.parametrize("token", ["dev-customer:job-1001", "dev-quality:qa-1"])
def test_customer_and_quality_have_no_access(api: TestClient, token: str) -> None:
    headers = bearer(token)
    assert api.get(MINE, headers=headers).status_code == 401  # not a worker token, as on every worker route
    assert api.get(f"{ROOT.format(W1)}/exceptions", headers=headers).status_code == 403
    assert _put(api, MON, DAY_OFF, headers=headers).status_code == 403
    assert _delete(api, MON, headers=headers).status_code == 403
    assert api.get(MINE).status_code == 401


# --- Evaluation ------------------------------------------------------------------------------------


def test_no_exception_falls_back_to_the_weekly_schedule(api: TestClient, seeded_database: Database) -> None:
    assert (_at(seeded_database, MON, 9), _at(seeded_database, MON, 17, 59), _at(seeded_database, MON, 18)) == (
        True, True, False)
    assert _at(seeded_database, SAT, 14) is False


def test_day_off_overrides_the_weekly_schedule(api: TestClient, seeded_database: Database) -> None:
    _put(api, MON, DAY_OFF)
    assert not any(_at(seeded_database, MON, h) for h in range(24))
    assert _at(seeded_database, MON.replace(day=19), 10) is True  # the next Monday is untouched


def test_working_override_replaces_the_weekly_hours(api: TestClient, seeded_database: Database) -> None:
    _put(api, WED, _override(("10:00", "14:00")))  # normal Wednesday 09:00-18:00
    expected = {(9, 0): False, (9, 59): False, (10, 0): True, (13, 59): True, (14, 0): False, (17, 0): False}
    for (hour, minute), scheduled in expected.items():
        assert _at(seeded_database, WED, hour, minute) is scheduled, (hour, minute)


def test_working_override_on_a_different_window(api: TestClient, seeded_database: Database) -> None:
    _put(api, SAT, _override(("14:00", "18:00")))  # normal Saturday 09:00-13:00
    assert (_at(seeded_database, SAT, 10), _at(seeded_database, SAT, 14), _at(seeded_database, SAT, 18)) == (
        False, True, False)


def test_working_override_on_an_unscheduled_worker(api: TestClient, seeded_database: Database) -> None:
    _put(api, MON, _override(("09:00", "13:00"), ("13:00", "17:00")), worker_id=W2)  # W2 has no weekly schedule
    assert [_at(seeded_database, MON, h, worker_id=W2) for h in (8, 9, 12, 13, 16, 17)] == [
        False, True, True, True, True, False]


def test_inactive_exception_behaves_like_none(api: TestClient, seeded_database: Database) -> None:
    _put(api, MON, DAY_OFF)
    _delete(api, MON)
    assert _at(seeded_database, MON, 10) is True
    _put(api, WED, _override(("10:00", "11:00")))
    _delete(api, WED)
    assert _at(seeded_database, WED, 15) is True


def test_exception_date_is_the_operating_timezone_date(api: TestClient, seeded_database: Database) -> None:
    """2026-10-11 18:30 UTC is 00:00 IST on Monday 2026-10-12."""
    _put(api, MON, _override(("00:00", "01:00")))
    with seeded_database.session_factory() as session:
        assert is_scheduled_for(session, W1, datetime(2026, 10, 11, 18, 30, tzinfo=UTC)) is True
        assert is_scheduled_for(session, W1, datetime(2026, 10, 11, 18, 29, tzinfo=UTC)) is False  # Sunday IST
        assert is_scheduled_for(session, W1, datetime(2026, 10, 11, 19, 0)) is True  # naive = UTC
    _put(api, MON, DAY_OFF)
    with seeded_database.session_factory() as session:
        # 09:00 IST Monday is still 2026-10-12 locally although it is 03:30 UTC that day.
        assert is_scheduled_for(session, W1, datetime(2026, 10, 12, 3, 30, tzinfo=UTC)) is False


def test_weekly_schedule_is_unchanged_by_exceptions(api: TestClient) -> None:
    weekly = api.get(ROOT.format(W1), headers=OPS).json()
    mine = api.get("/api/v1/worker/schedule", headers=VENDOR).json()
    _put(api, MON, DAY_OFF)
    _put(api, WED, _override(("10:00", "14:00")))
    _delete(api, MON)
    assert api.get(ROOT.format(W1), headers=OPS).json() == weekly
    assert api.get("/api/v1/worker/schedule", headers=VENDOR).json() == mine


# --- No effect on the other layers ---------------------------------------------------------------


def test_exceptions_change_no_operational_state(api: TestClient, seeded_database: Database) -> None:
    """Availability, capacity, eligibility, territory coverage, dispatch and
    existing offers read the same across adding, changing and removing
    exceptions — including for a worker holding a pending offer."""
    ops = "/api/v1/dev/operations"
    api.put(f"{ops}/territories/t-1", headers=OPS, json={"name": "T1", "code": "T1"})
    api.put(f"{ops}/workers/{W1}/territories/t-1", headers=OPS, json={"active": True})
    api.put("/api/v1/worker/availability", headers=VENDOR, json={"status": "available"})
    offer = api.get("/api/v1/worker/offers", headers=VENDOR).json()["items"]

    def reads() -> list[Any]:
        return [
            api.get("/api/v1/worker/availability", headers=VENDOR).json()["status"],
            api.get("/api/v1/worker/capacity", headers=VENDOR).json()["has_capacity"],
            api.get("/api/v1/worker/eligibility", headers=VENDOR).json(),
            api.get(f"{ops}/territories/t-1/coverage", headers=OPS).json(),
            api.post("/api/v1/dev/dispatch/jobs/job-1005/preview", headers=OPS).json()["candidates"],
            api.get("/api/v1/worker/offers", headers=VENDOR).json()["items"],
        ]

    before, tables = reads(), _snapshot(seeded_database)
    assert any(o["status"] == "pending" for o in offer)
    today = date.today()
    for body in (DAY_OFF, _override(("10:00", "11:00")), DAY_OFF):
        _put(api, today, body)
        assert reads() == before
    _delete(api, today)
    _put(api, MON, DAY_OFF, worker_id=W2)
    assert reads() == before
    assert _snapshot(seeded_database) == tables


def test_day_off_does_not_make_a_worker_unavailable_nor_override_available(api: TestClient) -> None:
    api.put("/api/v1/worker/availability", headers=VENDOR, json={"status": "available"})
    api.put("/api/v1/worker/availability", headers=EMPLOYEE, json={"status": "unavailable"})
    _put(api, date.today(), DAY_OFF)
    _put(api, date.today(), _override(("00:00", "23:59")), worker_id=W2)
    assert api.get("/api/v1/worker/availability", headers=VENDOR).json()["status"] == "available"
    assert api.get("/api/v1/worker/availability", headers=EMPLOYEE).json()["status"] == "unavailable"


# --- Migration 0011 --------------------------------------------------------------------------------


@pytest.fixture
def sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'migrate.db'}"


def _exception_row(url: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(
            "INSERT INTO workers (id, workforce_type, name, phone, service_category, active, created_at, updated_at) "
            "VALUES ('w-1', 'employee', 'A', '1', 'Cleaning', 1, '2030-01-01', '2030-01-01')"))
        connection.execute(text(
            "INSERT INTO worker_schedule_exceptions (id, worker_id, exception_date, exception_type, active) "
            "VALUES ('x-1', 'w-1', '2030-01-07', 'working_override', 1)"))
        connection.execute(text(
            "INSERT INTO worker_schedule_exception_blocks (id, exception_id, start_time, end_time) "
            "VALUES ('b-1', 'x-1', '09:00:00.000000', '13:00:00.000000')"))


def test_migration_upgrade_creates_the_tables(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "0010_worker_schedules")
    command.upgrade(_config(sqlite_url), "head")
    inspector = inspect(create_engine(sqlite_url))
    assert {"worker_schedule_exceptions", "worker_schedule_exception_blocks"} <= set(inspector.get_table_names())
    indexes = {ix["name"]: ix for ix in inspector.get_indexes("worker_schedule_exceptions")}
    assert indexes["uq_worker_schedule_exceptions_worker_id_date_active"]["unique"]
    assert "ix_worker_schedule_exceptions_worker_id_date" in indexes
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_migration_downgrades_empty_tables_and_reupgrades(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    command.downgrade(_config(sqlite_url), "0010_worker_schedules")
    tables = set(inspect(create_engine(sqlite_url)).get_table_names())
    assert not {"worker_schedule_exceptions", "worker_schedule_exception_blocks"} & tables
    assert "worker_schedule_entries" in tables
    command.upgrade(_config(sqlite_url), "head")
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_migration_downgrade_refuses_then_discards_explicitly(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    _exception_row(sqlite_url)
    with pytest.raises(RuntimeError, match="1 worker schedule exception row"):
        command.downgrade(_config(sqlite_url), "0010_worker_schedules")
    with create_engine(sqlite_url).connect() as connection:
        assert MigrationContext.configure(connection).get_current_revision() == "0011_worker_schedule_exceptions"
        assert connection.execute(text("SELECT COUNT(*) FROM worker_schedule_exception_blocks")).scalar_one() == 1
    command.downgrade(_config_x(sqlite_url, discard_worker_schedule_exceptions="true"), "0010_worker_schedules")
    tables = set(inspect(create_engine(sqlite_url)).get_table_names())
    assert not {"worker_schedule_exceptions", "worker_schedule_exception_blocks"} & tables
    with create_engine(sqlite_url).connect() as connection:
        assert connection.execute(text("SELECT id FROM workers")).scalars().all() == ["w-1"]
    command.upgrade(_config(sqlite_url), "head")


def test_migration_offline_downgrade_needs_the_flag(capsys: pytest.CaptureFixture[str]) -> None:
    url = "postgresql://user:pass@localhost/ecohomely"
    span = "0011_worker_schedule_exceptions:0010_worker_schedules"
    with pytest.raises(RuntimeError, match="discard_worker_schedule_exceptions"):
        command.downgrade(_config(url), span, sql=True)
    command.downgrade(_config_x(url, discard_worker_schedule_exceptions="true"), span, sql=True)
    out = capsys.readouterr().out
    assert "DROP TABLE worker_schedule_exception_blocks" in out and "DROP TABLE worker_schedule_exceptions" in out


def test_migration_renders_for_postgresql(capsys: pytest.CaptureFixture[str]) -> None:
    command.upgrade(_config("postgresql://user:pass@localhost/ecohomely"),
                    "0010_worker_schedules:0011_worker_schedule_exceptions", sql=True)
    ddl = capsys.readouterr().out
    for expected in ("CREATE TABLE worker_schedule_exceptions", "exception_date DATE NOT NULL",
                     "CREATE UNIQUE INDEX uq_worker_schedule_exceptions_worker_id_date_active ON "
                     "worker_schedule_exceptions (worker_id, exception_date) WHERE active",
                     "CONSTRAINT fk_worker_schedule_exception_blocks_exception FOREIGN KEY"):
        assert expected in ddl, expected
