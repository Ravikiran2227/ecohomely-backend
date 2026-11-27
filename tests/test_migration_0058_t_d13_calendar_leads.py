"""Handover v1.32 10P (D13): migration 0058 on a temporary SQLite file and the disposable PostgreSQL. A lead needs
consent, a converted lead its customer, a closed lead its reason, and a phone unless erased; downgrade refused with
rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0057_t_departments_13_14"
HEAD = "0058_t_d13_calendar_leads"
TABLES = {"social_calendar_entries", "marketing_leads"}


def _lead(url: str, lid: str, *, consent: str = "TRUE", status: str = "new", customer: str = "NULL",
          close: str = "NULL", phone: str = "'+919812345678'", erased: str = "NULL") -> None:
    _exec(url, "INSERT INTO marketing_leads (id, source, name, phone_e164, phone_erased_at, consent_contact, status, "
               "customer_id, close_reason, created_by, version, created_at, updated_at) VALUES "
               f"('{lid}', 'instagram', 'N', {phone}, {erased}, {consent}, '{status}', {customer}, {close}, 'stf', 1, "
               f"{T}, {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    _exec(url, "INSERT INTO social_calendar_entries (id, title, channels, planned_at, status, created_by, updated_by, "
               f"version, created_at, updated_at) VALUES ('cal-1', 'T', '[]', {T}, 'planned', 's', 's', 1, {T}, {T})")
    with pytest.raises(REFUSED):
        _exec(url, "INSERT INTO social_calendar_entries (id, title, channels, planned_at, status, created_by, "
                   f"updated_by, version, created_at, updated_at) VALUES ('cal-2', 'T', '[]', {T}, 'live', 's', 's', 1, "
                   f"{T}, {T})")
    _lead(url, "ld-1")
    for bad in ({"consent": "FALSE"}, {"status": "converted"}, {"status": "closed"}, {"close": "'x'"},
                {"phone": "NULL"}):
        with pytest.raises(REFUSED):
            _lead(url, "ld-bad", **bad)
    _lead(url, "ld-2", status="closed", close="'not_interested'", phone="NULL", erased=T)


def test_downgrade_is_refused_with_rows_and_restores_0057_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _lead(url, "ld-1")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0058"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM marketing_leads")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0058"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
