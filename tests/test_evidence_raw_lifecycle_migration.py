"""Phase 2.5C: migration 0018 (raw upload lifecycle). Additive only.

Upgrade keeps existing uploads (attempts 0, lifecycle fields NULL); the new
audit actions are accepted; downgrade and re-upgrade; the downgrade refuses
(changing nothing) while audit rows use the new actions; offline downgrade
is refused. SQLite and the disposable PostgreSQL only."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.test_evidence_migration import _config, _seed_job, _upload, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0017_evidence_storage"
HEAD = "0018_evidence_raw_lifecycle"
NEW_COLUMNS = {"upload_url_expires_at", "completion_attempts", "last_failure_reason", "incoming_deleted_at"}


def _log(action: str) -> str:
    return ("INSERT INTO evidence_access_log (job_id, upload_id, action, actor_type, actor_id) "
            f"VALUES ('job-1', 'eup-1', '{action}', 'system', NULL)")


def test_upgrade_keeps_existing_uploads_and_is_reversible(url: str) -> None:
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    engine = create_engine(url)
    _seed_job(engine)
    with engine.begin() as connection:
        connection.execute(text(_upload("eup-1")))
    command.upgrade(config, HEAD)
    assert NEW_COLUMNS <= {c["name"] for c in inspect(engine).get_columns("evidence_uploads")}
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT completion_attempts, upload_url_expires_at, last_failure_reason, incoming_deleted_at "
            "FROM evidence_uploads")).one() == (0, None, None, None)
    with engine.begin() as connection:  # 0017 actions still valid
        connection.execute(text(_log("upload_verified")))
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text("UPDATE evidence_uploads SET completion_attempts = -1"))

    command.downgrade(config, PREVIOUS)  # no row uses a new action: allowed
    assert not NEW_COLUMNS & {c["name"] for c in inspect(engine).get_columns("evidence_uploads")}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM evidence_uploads")).scalar_one() == 1
    command.upgrade(config, HEAD)
    engine.dispose()


@pytest.mark.parametrize("action", ["completion_failed", "incoming_deleted"])
def test_new_actions_are_accepted_and_block_the_downgrade(url: str, action: str) -> None:
    config = _config(url)
    command.upgrade(config, HEAD)
    engine = create_engine(url)
    _seed_job(engine)
    with engine.begin() as connection:
        connection.execute(text(_upload("eup-1")))
        connection.execute(text(_log(action)))
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text(_log("raw_purged")))
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0018"):
        command.downgrade(config, PREVIOUS)
    assert NEW_COLUMNS <= {c["name"] for c in inspect(engine).get_columns("evidence_uploads")}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == HEAD
    engine.dispose()


def test_an_offline_downgrade_is_refused() -> None:
    with pytest.raises(RuntimeError, match="Offline downgrade of 0018"):
        command.downgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), f"{HEAD}:{PREVIOUS}", sql=True)
