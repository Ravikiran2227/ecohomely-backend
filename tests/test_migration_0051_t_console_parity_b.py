"""C1 T3 parity batch B: migration 0051 on a temporary SQLite file and the disposable PostgreSQL
(`ECOHOMELY_TEST_POSTGRES_URL`). Two-person checks in the database, one pending proposal per app and platform, one
read mark per person and notification; downgrade refused with rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0050_t_department_workspace"
HEAD = "0051_t_console_parity_b"
TABLES = {"staff_notification_reads", "partner_re_reviews", "app_version_proposals", "announcements",
          "staff_access_proposals", "export_requests"}


def _export(url: str, rows: int, state: str, decided_by: str = "NULL", expires: str = "NULL") -> None:
    _exec(url, "INSERT INTO export_requests (dataset, row_count, purpose_code, state, requested_by, requested_at, "
               f"decided_by, expires_at, downloads) VALUES ('customers', {rows}, 'audit', '{state}', 'stf-cm', {T}, "
               f"{decided_by}, {expires}, 0)")


def _proposal(url: str, state: str = "pending", decided_by: str = "NULL", platform: str = "android") -> None:
    _exec(url, "INSERT INTO app_version_proposals (app, platform, min_version, reason_code, state, proposed_by, "
               f"proposed_at, decided_by) VALUES ('customer', '{platform}', '1.2.0', 'security_fix', '{state}', "
               f"'stf-pa', {T}, {decided_by})")


def _announcement(url: str, decided_by: str = "NULL", state: str = "pending") -> None:
    _exec(url, "INSERT INTO announcements (audience, language, title, body, starts_at, state, proposed_by, "
               f"proposed_at, decided_by) VALUES ('both', 'en', 't', 'b', {T}, '{state}', 'stf-cs', {T}, {decided_by})")


def _read(url: str) -> None:
    _exec(url, f"INSERT INTO staff_notification_reads (staff_id, notification_id, read_at) VALUES ('s', 'n', {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    _proposal(url)
    with pytest.raises(REFUSED):
        _proposal(url)  # one pending proposal per app and platform
    with pytest.raises(REFUSED):
        _proposal(url, state="approved", decided_by="'stf-pa'", platform="ios")  # the proposer never decides
    _proposal(url, state="approved", decided_by="'stf-sa'", platform="ios")
    with pytest.raises(REFUSED):
        _proposal(url, state="approved", platform="ios")  # decided needs a decider
    _announcement(url)
    with pytest.raises(REFUSED):
        _announcement(url, decided_by="'stf-cs'", state="published")
    _read(url)
    with pytest.raises(REFUSED):
        _read(url)
    _export(url, 100, "ready", expires=T)  # up to 100 rows: one person
    with pytest.raises(REFUSED):
        _export(url, 101, "ready", expires=T)  # over 100 rows: a second approver
    with pytest.raises(REFUSED):
        _export(url, 101, "ready", decided_by="'stf-cm'", expires=T)  # ... who is not the requester
    _export(url, 101, "ready", decided_by="'stf-dh1'", expires=T)
    with pytest.raises(REFUSED):
        _export(url, 5, "ready")  # ready needs an expiry


def test_downgrade_is_refused_with_rows_and_restores_0050_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _read(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0051"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM staff_notification_reads")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0051"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
