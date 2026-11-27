"""Marketing step 3: migration 0056 on a temporary SQLite file and the disposable PostgreSQL. Push/SMS only, purpose
marketing, approved by a different person before sending, one result per campaign and customer; downgrade refused
with rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0055_t_agency_register"
HEAD = "0056_t_marketing_campaigns"
TABLES = {"marketing_segments", "marketing_campaigns", "campaign_recipients"}


def _campaign(url: str, cid: str, status: str = "proposed", channel: str = "push", decided: str = "NULL",
              purpose: str = "marketing") -> None:
    _exec(url, "INSERT INTO marketing_campaigns (id, segment_id, channel, template_id, purpose, schedule_at, status, "
               "audience_estimate, proposed_by, decided_by, version, created_at, updated_at) VALUES "
               f"('{cid}', 'sg-1', '{channel}', 't', '{purpose}', {T}, '{status}', 1, 'stf-mk', {decided}, 1, {T}, {T})")


def _recipient(url: str, status: str = "sent", reason: str = "NULL") -> None:
    _exec(url, "INSERT INTO campaign_recipients (campaign_id, customer_id, status, reason, created_at) VALUES "
               f"('cm-1', 'c-1', '{status}', {reason}, {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    _exec(url, f"INSERT INTO marketing_segments (id, name, rules, created_by, created_at) VALUES "
               f"('sg-1', 'S', '{{}}', 'stf-mk', {T})")
    _campaign(url, "cm-1")
    with pytest.raises(REFUSED):
        _campaign(url, "cm-2", channel="whatsapp")
    with pytest.raises(REFUSED):
        _campaign(url, "cm-3", purpose="service")
    with pytest.raises(REFUSED):
        _campaign(url, "cm-4", status="scheduled")  # never sent without an approver
    with pytest.raises(REFUSED):
        _campaign(url, "cm-5", status="scheduled", decided="'stf-mk'")  # the proposer never approves
    _campaign(url, "cm-6", status="scheduled", decided="'stf-dh8'")
    with pytest.raises(REFUSED):
        _recipient(url, status="suppressed")  # a suppression has its reason
    _recipient(url)
    with pytest.raises(REFUSED):
        _recipient(url, status="suppressed", reason="'cap'")  # one result per campaign and customer


def test_downgrade_is_refused_with_rows_and_restores_0055_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _exec(url, f"INSERT INTO marketing_segments (id, name, rules, created_by, created_at) VALUES "
               f"('sg-1', 'S', '{{}}', 'stf-mk', {T})")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0056"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM marketing_segments")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0056"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
