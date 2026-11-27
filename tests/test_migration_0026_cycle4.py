"""Instant Cycle 4: migration 0026 on a temporary SQLite file and the
disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only.

- Upgrade adds the five Cycle 4 tables and the nullable
  `notifications.next_attempt_at`, and changes no existing row.
- Downgrade without Cycle 4 data removes exactly those (0025 intact, the
  notifications CHECK constraints kept); with any row, or a scheduled retry,
  it is refused and changes nothing; re-upgrade works; offline is refused.
- Constraints hold; the four audit tables are append-only."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0025_instant_cycle3"
HEAD = "0026_instant_cycle4"
REFUSED = (IntegrityError, DBAPIError)
TABLES = {"notification_deliveries", "worker_status_events", "alert_acknowledgements", "alert_escalations",
          "scheduler_heartbeats"}
APPEND_ONLY = ("notification_deliveries", "worker_status_events", "alert_acknowledgements", "alert_escalations")
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _columns(url: str, table: str) -> set[str]:
    return {c["name"] for c in inspect(create_engine(url)).get_columns(table)}


def _checks(url: str) -> set[str]:
    return {c["name"] for c in inspect(create_engine(url)).get_check_constraints("notifications")}


def _notification(url: str, nid: str = "n-1", next_attempt: str | None = None) -> None:
    """`next_attempt` None: no next_attempt_at column in the INSERT (works before 0026 too)."""
    column, value = (", next_attempt_at", f", {next_attempt}") if next_attempt else ("", "")
    _exec(url, "INSERT INTO notifications (id, recipient_type, recipient_id, category, title, body, delivery_status, "
               f"delivery_attempts{column}, created_at, updated_at) VALUES ('{nid}', 'worker', 'w-1', "
               f"'offer_new', 't', 'b', 'failed', 1{value}, {T}, {T})")


def _device(url: str) -> None:
    _exec(url, "INSERT INTO device_tokens (id, owner_type, owner_id, platform, token, token_hash, active, last_seen_at, "
               f"created_at, updated_at) VALUES ('dev-1', 'worker', 'w-1', 'android', 'tok', 'h1', true, {T}, {T}, {T})")


def test_upgrade_adds_only_cycle4_schema_and_downgrade_removes_it(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _seed_job(create_engine(url))
    _notification(url)  # a Cycle 3 row survives both directions
    before, checks = _tables(url), _checks(url)
    command.upgrade(config, HEAD)
    assert _tables(url) - before == TABLES and "next_attempt_at" in _columns(url, "notifications")
    assert _scalar(url, "SELECT COUNT(*) FROM notifications") == 1
    command.downgrade(config, PREVIOUS)
    assert _tables(url) == before and "next_attempt_at" not in _columns(url, "notifications")
    assert _checks(url) == checks  # no CHECK constraint lost on the way down
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    assert _scalar(url, "SELECT COUNT(*) FROM notifications") == 1
    command.upgrade(config, HEAD)  # re-upgrade
    assert TABLES <= _tables(url) and _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["status_event", "retry_scheduled"])
def test_downgrade_is_refused_with_cycle4_data_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    if data == "status_event":
        _exec(url, "INSERT INTO worker_status_events (worker_id, event_type, actor_id, created_at) "
                   f"VALUES ('w-1', 'activated', 'ops-1', {T})")
    else:
        _notification(url, next_attempt=T)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0026"):
        command.downgrade(config, PREVIOUS)
    assert TABLES <= _tables(url) and _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert "next_attempt_at" in _columns(url, "notifications")


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0026"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)


def test_constraints(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _seed_job(create_engine(url))
    _notification(url)
    _device(url)
    with pytest.raises(REFUSED):  # a deactivation always has a reason
        _exec(url, "INSERT INTO worker_status_events (worker_id, event_type, actor_id, created_at) "
                   f"VALUES ('w-1', 'deactivated', 'ops-1', {T})")
    with pytest.raises(REFUSED):  # unknown outcome
        _exec(url, "INSERT INTO notification_deliveries (notification_id, device_id, attempt, outcome, created_at) "
                   f"VALUES ('n-1', 'dev-1', 1, 'delivered', {T})")
    if url.startswith("postgresql"):  # SQLite does not enforce foreign keys here
        with pytest.raises(REFUSED):  # unknown device
            _exec(url, "INSERT INTO notification_deliveries (notification_id, device_id, attempt, outcome, "
                       f"created_at) VALUES ('n-1', 'dev-x', 1, 'sent', {T})")
    _exec(url, f"INSERT INTO alert_acknowledgements (alert_key, kind, acknowledged_by, created_at) "
               f"VALUES ('k:1:t', 'dispatch_no_candidate', 'ops-1', {T})")
    with pytest.raises(REFUSED):  # one acknowledgement per alert key
        _exec(url, f"INSERT INTO alert_acknowledgements (alert_key, kind, acknowledged_by, created_at) "
                   f"VALUES ('k:1:t', 'dispatch_no_candidate', 'ops-2', {T})")
    with pytest.raises(REFUSED):
        _exec(url, "INSERT INTO scheduler_heartbeats (task, instance_id, last_status, consecutive_failures, updated_at) "
                   f"VALUES ('deliver', 'i', 'weird', 0, {T})")


def test_audit_tables_are_append_only(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _seed_job(create_engine(url))
    _notification(url)
    _device(url)
    _exec(url, "INSERT INTO notification_deliveries (notification_id, device_id, attempt, outcome, created_at) "
               f"VALUES ('n-1', 'dev-1', 1, 'simulated', {T})")
    _exec(url, "INSERT INTO worker_status_events (worker_id, event_type, actor_id, created_at) "
               f"VALUES ('w-1', 'activated', 'ops-1', {T})")
    _exec(url, f"INSERT INTO alert_acknowledgements (alert_key, kind, acknowledged_by, created_at) "
               f"VALUES ('k:1:t', 'dispatch_no_candidate', 'ops-1', {T})")
    _exec(url, f"INSERT INTO alert_escalations (alert_key, kind, recipients, channel, outcome, created_at) "
               f"VALUES ('k:1:t', 'dispatch_no_candidate', 2, 'mock', 'simulated', {T})")
    for table in APPEND_ONLY:
        with pytest.raises(REFUSED):
            _exec(url, f"DELETE FROM {table}")
        with pytest.raises(REFUSED):
            _exec(url, f"UPDATE {table} SET created_at = {T}")
        assert _scalar(url, f"SELECT COUNT(*) FROM {table}") == 1
    # Heartbeats are upserted, not audit: updates are allowed.
    _exec(url, f"INSERT INTO scheduler_heartbeats (task, instance_id, consecutive_failures, updated_at) "
               f"VALUES ('deliver', 'i', 0, {T})")
    _exec(url, "UPDATE scheduler_heartbeats SET consecutive_failures = 1")
