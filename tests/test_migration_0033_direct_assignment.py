"""T-M2: migration 0033 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only.

- The `job_events` type CHECK accepts `assigned` after the upgrade and refused it before; existing events are kept; the
  append-only protection of `job_events` (0023) survives the upgrade (the SQLite rebuild re-creates its triggers).
- Downgrade restores the narrower CHECK; with an `assigned` event it is refused and changes nothing; offline refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0032_t2_staff_audit_heads"
HEAD = "0033_t_direct_assignment"
REFUSED = (IntegrityError, DBAPIError)
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _event(url: str, event_type: str, status_to: str = "assigned") -> None:
    _exec(url, "INSERT INTO job_events (job_id, event_type, from_status, to_status, actor_type, created_at) "
               f"VALUES ('job-1', '{event_type}', 'ready_for_dispatch', '{status_to}', 'system', {T})")


def test_upgrade_accepts_the_assigned_event_and_keeps_the_audit_protection(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _seed_job(create_engine(url))
    _event(url, "dispatch_reopened", "ready_for_dispatch")  # an existing kind of event survives both directions
    with pytest.raises(REFUSED):  # before: the type does not exist
        _event(url, "assigned")
    command.upgrade(config, HEAD)
    _event(url, "assigned")
    assert _scalar(url, "SELECT COUNT(*) FROM job_events") == 2
    with pytest.raises(REFUSED):  # still append-only
        _exec(url, f"UPDATE job_events SET created_at = {T}")
    with pytest.raises(REFUSED):
        _exec(url, "DELETE FROM job_events")
    with pytest.raises(REFUSED):  # the CHECK still refuses unknown types
        _event(url, "teleported")


def test_downgrade_without_assigned_events_restores_the_narrow_check(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    _event(url, "dispatch_reopened", "ready_for_dispatch")
    command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    assert _scalar(url, "SELECT COUNT(*) FROM job_events") == 1
    with pytest.raises(REFUSED):
        _event(url, "assigned")
    with pytest.raises(REFUSED):  # the append-only protection survived the downgrade too
        _exec(url, f"UPDATE job_events SET created_at = {T}")
    command.upgrade(config, HEAD)  # re-upgrade
    _event(url, "assigned")


def test_downgrade_is_refused_with_an_assigned_event_and_changes_nothing(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    _event(url, "assigned")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0033"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert _scalar(url, "SELECT COUNT(*) FROM job_events WHERE event_type = 'assigned'") == 1


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0033"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
