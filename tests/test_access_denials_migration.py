"""Phase 2.6: migration 0019 (denied evidence reads, maintenance locks). Additive only.

The new audit action is accepted; the lock table exists; downgrade and
re-upgrade; the downgrade refuses (changing nothing) while an audit row uses
the new action; offline downgrade is refused. SQLite and the disposable
PostgreSQL only."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0018_evidence_raw_lifecycle"
HEAD = "0019_access_denials_maint_locks"


def _log(action: str) -> str:
    return ("INSERT INTO evidence_access_log (job_id, action, actor_type, actor_id) "
            f"VALUES ('job-1', '{action}', 'operations', 'staff-1')")


def test_upgrade_is_additive_and_reversible(url: str) -> None:
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    engine = create_engine(url)
    _seed_job(engine)
    with engine.begin() as connection:
        connection.execute(text(_log("signed_read_issued")))
    command.upgrade(config, HEAD)
    assert "maintenance_locks" in inspect(engine).get_table_names()
    with engine.connect() as connection:  # existing audit rows untouched
        assert connection.execute(text("SELECT action FROM evidence_access_log")).scalars().all() == [
            "signed_read_issued"]
    command.downgrade(config, PREVIOUS)  # no row uses the new action: allowed
    assert "maintenance_locks" not in inspect(engine).get_table_names()
    command.upgrade(config, HEAD)
    engine.dispose()


def test_the_new_action_is_accepted_and_blocks_the_downgrade(url: str) -> None:
    config = _config(url)
    command.upgrade(config, HEAD)
    engine = create_engine(url)
    _seed_job(engine)
    with engine.begin() as connection:
        connection.execute(text(_log("signed_read_denied")))
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text(_log("signed_read_ignored")))
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0019"):
        command.downgrade(config, PREVIOUS)
    assert "maintenance_locks" in inspect(engine).get_table_names()
    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == HEAD
    engine.dispose()


def test_an_offline_downgrade_is_refused() -> None:
    with pytest.raises(RuntimeError, match="Offline downgrade of 0019"):
        command.downgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), f"{HEAD}:{PREVIOUS}", sql=True)


def test_0020_maintenance_cursors_upgrade_and_downgrade(url: str) -> None:
    """Phase 2.7.1: additive; downgrade drops only the cursor table."""
    config = _config(url)
    command.upgrade(config, HEAD)
    engine = create_engine(url)
    command.upgrade(config, "0020_maintenance_cursors")
    assert "maintenance_cursors" in inspect(engine).get_table_names()
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO maintenance_cursors (name, position, updated_at) "
                                "VALUES ('evidence-integrity-check', 'eup-1', CURRENT_TIMESTAMP)"))
    command.downgrade(config, HEAD)
    assert "maintenance_cursors" not in inspect(engine).get_table_names()
    assert "maintenance_locks" in inspect(engine).get_table_names()
    command.upgrade(config, "0020_maintenance_cursors")
    engine.dispose()
