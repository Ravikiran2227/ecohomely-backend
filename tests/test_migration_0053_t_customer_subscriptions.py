"""Stage 3 CUS-SUB-001: migration 0053 on a temporary SQLite file and the disposable PostgreSQL
(`ECOHOMELY_TEST_POSTGRES_URL`). One live subscription per customer, plan and address; paused needs a date, cancelled a
reason; one row per visit number; created needs its job, skipped its reason; downgrade refused with rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0052_t_regular_payments"
HEAD = "0053_t_customer_subscriptions"
TABLES = {"customer_subscriptions", "customer_subscription_visits"}


def _customer(url: str) -> None:
    _exec(url, f"INSERT INTO customers (id, name, active, created_at, updated_at) "
               f"VALUES ('c-1', 'A B', TRUE, {T}, {T})")


def _sub(url: str, sid: str, status: str = "active", key: str = "500001:1:1", paused: str = "NULL",
         reason: str = "NULL", cancelled: str = "NULL") -> None:
    _exec(url, "INSERT INTO customer_subscriptions (id, customer_id, plan_code, service_id, package_id, quantity, "
               "visits_per_period, period, interval_days, address, area, instructions, latitude, longitude, pincode, "
               "address_key, preferred_weekday, preferred_window, first_visit_on, status, paused_until, visits_done, "
               "next_visit_at, cancel_reason, cancelled_at, version, created_at, updated_at) VALUES "
               f"('{sid}', 'c-1', 'p', 's', 'pk', 1, 1, 'monthly', 30, 'a', 'b', '', 1.0, 1.0, '500001', '{key}', 2, "
               f"'morning', '2030-01-02', '{status}', {paused}, 0, {T}, {reason}, {cancelled}, 1, {T}, {T})")


def _visit(url: str, number: int, outcome: str, job: str = "NULL", reason: str = "NULL") -> None:
    _exec(url, "INSERT INTO customer_subscription_visits (subscription_id, visit_number, scheduled_at, outcome, "
               f"job_id, skip_reason, created_at) VALUES ('cs-1', {number}, {T}, '{outcome}', {job}, {reason}, {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    _customer(url)
    _sub(url, "cs-1")
    with pytest.raises(REFUSED):
        _sub(url, "cs-2")  # one live subscription per customer, plan and address
    _sub(url, "cs-3", status="cancelled", reason="'moving'", cancelled=T)  # a cancelled one does not count
    with pytest.raises(REFUSED):
        _sub(url, "cs-4", status="paused", key="k4")  # paused needs its date
    with pytest.raises(REFUSED):
        _sub(url, "cs-5", status="cancelled", key="k5", cancelled=T)  # cancelled needs its reason
    with pytest.raises(REFUSED):
        _sub(url, "cs-6", status="cancelled", key="k6", reason="'because'", cancelled=T)  # known reasons only
    _sub(url, "cs-7", status="paused", key="k7", paused="'2030-02-01'")
    _visit(url, 1, "skipped", reason="'paused'")
    with pytest.raises(REFUSED):
        _visit(url, 1, "skipped", reason="'again'")  # one row per visit number
    with pytest.raises(REFUSED):
        _visit(url, 2, "created")  # created needs its job
    with pytest.raises(REFUSED):
        _visit(url, 3, "skipped")  # skipped needs its reason


def test_downgrade_is_refused_with_rows_and_restores_0052_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _customer(url)
    _sub(url, "cs-1")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0053"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM customer_subscriptions")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0053"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
