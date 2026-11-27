"""Phase 2.8D: migration 0022 (scope changes). Additive only: the job tables
are untouched; the constraints hold; downgrade is allowed only while no scope
change exists; an offline downgrade is refused. SQLite and the disposable
PostgreSQL only."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0021_incidents"
HEAD = "0022_scope_changes"
TABLES = {"scope_changes", "scope_change_events"}


def _change(status: str = "pending", decided: str = "NULL", reason: str = "NULL", quantity: str = "NULL") -> str:
    return ("INSERT INTO scope_changes (id, worker_id, job_id, change_type, priority, status, title, description, "
            "original_scope, requested_scope, requested_quantity, idempotency_key, request_fingerprint, created_at, "
            "updated_at, decided_at, decision_reason) VALUES "
            f"('scc-1', 'w-1', 'job-1', 'other', 'low', '{status}', 'T', 'D', 'P', 'R', {quantity}, 'key-00000001', "
            f"'f', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, {decided}, {reason})")


def test_upgrade_leaves_jobs_alone_and_downgrade_works_while_empty(url: str) -> None:
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    engine = create_engine(url)
    job_columns = {c["name"] for c in inspect(engine).get_columns("jobs")}
    command.upgrade(config, HEAD)
    assert TABLES <= set(inspect(engine).get_table_names())
    assert {c["name"] for c in inspect(engine).get_columns("jobs")} == job_columns
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(engine).get_table_names())
    assert "incidents" in inspect(engine).get_table_names()
    command.upgrade(config, HEAD)
    engine.dispose()


def test_constraints_hold_and_a_scope_change_blocks_the_downgrade(url: str) -> None:
    config = _config(url)
    command.upgrade(config, HEAD)
    engine = create_engine(url)
    _seed_job(engine)
    for bad in (_change(status="draft"),                                          # not a decided status
                _change(status="approved"),                                       # decided without a time
                _change(decided="CURRENT_TIMESTAMP"),                             # pending with a decision time
                _change(status="rejected", decided="CURRENT_TIMESTAMP"),          # rejected without a reason
                _change(quantity="0")):                                           # quantity must be positive
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(bad))
    with engine.begin() as connection:
        connection.execute(text(_change()))
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0022"):
        command.downgrade(config, PREVIOUS)
    assert TABLES <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_an_offline_downgrade_is_refused() -> None:
    with pytest.raises(RuntimeError, match="Offline downgrade of 0022"):
        command.downgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), f"{HEAD}:{PREVIOUS}", sql=True)
