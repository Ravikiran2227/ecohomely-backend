"""Handover v1.32 10P (D14): migration 0059 on a temporary SQLite file and the disposable PostgreSQL. A grant ends
after it starts; one decision per ticket; only a block is lifted, by another person; downgrade refused with rows and
offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0058_t_d13_calendar_leads"
HEAD = "0059_t_d14_chat_oversight"
TABLES = {"chat_oversight_grants", "chat_moderation_decisions"}
LATER = "'2030-01-08 07:00:00+00'"  # after T


def _seed(url: str) -> None:
    _exec(url, "INSERT INTO jobs (id, customer_name, service_category, package_name, address, area, latitude, "
               "longitude, scheduled_at, estimated_duration_minutes, priority, status, created_at, updated_at) VALUES "
               f"('job-1', 'C', 'S', 'P', 'A', 'Ar', 17.7, 83.3, {T}, 60, 'normal', 'requested', {T}, {T})")
    _exec(url, "INSERT INTO support_tickets (id, owner_type, owner_id, job_id, category, subject, description, status, "
               "created_by, first_response_due_at, resolution_due_at, created_at, updated_at) VALUES "
               f"('tk-1', 'customer', 'c', 'job-1', 'safety', 's', 'd', 'open', 'c', {T}, {T}, {T}, {T})")


def _decision(url: str, did: str, decision: str = "block", lifted_by: str = "NULL", lifted_at: str = "NULL",
              reason: str = "NULL") -> None:
    _exec(url, "INSERT INTO chat_moderation_decisions (id, ticket_id, job_id, decision, reason_code, decided_by, "
               f"decided_at, lifted_at, lifted_by, lift_reason) VALUES ('{did}', 'tk-1', 'job-1', '{decision}', 'r', "
               f"'stf-a', {T}, {lifted_at}, {lifted_by}, {reason})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    _seed(url)
    grant = ("INSERT INTO chat_oversight_grants (id, ticket_id, job_id, staff_id, reason_code, created_at, expires_at) "
             "VALUES ('{0}', 'tk-1', 'job-1', 'stf-a', 'r', {1}, {2})")
    _exec(url, grant.format("cog-1", T, LATER))
    with pytest.raises(REFUSED):
        _exec(url, grant.format("cog-2", LATER, T))
    with pytest.raises(REFUSED):
        _decision(url, "cmd-x", decision="ban")
    with pytest.raises(REFUSED):
        _decision(url, "cmd-x", lifted_by="'stf-a'", lifted_at=LATER, reason="'r'")  # the blocker never lifts
    with pytest.raises(REFUSED):
        _decision(url, "cmd-x", decision="no_action", lifted_by="'stf-b'", lifted_at=LATER, reason="'r'")
    _decision(url, "cmd-1", lifted_by="'stf-b'", lifted_at=LATER, reason="'r'")
    with pytest.raises(REFUSED):
        _decision(url, "cmd-2")  # one decision per ticket


def test_downgrade_is_refused_with_rows_and_restores_0058_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed(url)
    _decision(url, "cmd-1")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0059"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM chat_moderation_decisions")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0059"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
