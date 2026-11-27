"""Phase 2.8C: migration 0021 (incidents). Additive only: the job tables are
untouched; downgrade is allowed only while no incident exists; an offline
downgrade is refused. SQLite and the disposable PostgreSQL only."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0020_maintenance_cursors"
HEAD = "0021_incidents"
TABLES = {"incidents", "incident_notes", "incident_events"}


def _incident(status: str = "reported", acknowledged: str = "NULL") -> str:
    return ("INSERT INTO incidents (id, worker_id, job_id, incident_type, severity, status, title, description, "
            "idempotency_key, request_fingerprint, created_at, updated_at, acknowledged_at) VALUES "
            f"('inc-1', 'w-1', 'job-1', 'safety_hazard', 'high', '{status}', 'T', 'D', 'key-00000001', 'f', "
            f"CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, {acknowledged})")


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
    command.upgrade(config, HEAD)
    engine.dispose()


def test_constraints_hold_and_an_incident_blocks_the_downgrade(url: str) -> None:
    config = _config(url)
    command.upgrade(config, HEAD)
    engine = create_engine(url)
    _seed_job(engine)
    for bad in (_incident(status="resolved"), _incident(status="acknowledged"),  # undecided status; ack without time
                _incident(acknowledged="CURRENT_TIMESTAMP")):                   # reported with an ack time
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(bad))
    with engine.begin() as connection:
        connection.execute(text(_incident()))
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0021"):
        command.downgrade(config, PREVIOUS)
    assert TABLES <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_an_offline_downgrade_is_refused() -> None:
    with pytest.raises(RuntimeError, match="Offline downgrade of 0021"):
        command.downgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), f"{HEAD}:{PREVIOUS}", sql=True)
