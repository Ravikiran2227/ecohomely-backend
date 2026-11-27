"""Stage 3 FIN-PAY-006: migration 0052 on a temporary SQLite file and the disposable PostgreSQL
(`ECOHOMELY_TEST_POSTGRES_URL`). One open order per booking, unique provider ids, captured needs a payment, one outbox
event per order; downgrade refused with rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0051_t_console_parity_b"
HEAD = "0052_t_regular_payments"
TABLES = {"regular_payment_orders", "regular_payment_events"}


def _order(url: str, oid: str, status: str = "created", payment: str = "NULL", captured: str = "NULL",
           booking: str = "rb-1") -> None:
    _exec(url, "INSERT INTO regular_payment_orders (id, booking_id, customer_uid, amount_minor, currency, provider, "
               "provider_order_id, provider_payment_id, status, expires_at, captured_at, created_at, updated_at) "
               f"VALUES ('{oid}', '{booking}', 'uid-1', 500, 'INR', 'mock', 'po-{oid}', {payment}, '{status}', {T}, "
               f"{captured}, {T}, {T})")


def _event(url: str, order: str) -> None:
    _exec(url, "INSERT INTO regular_payment_events (event_type, booking_id, order_id, amount_minor, captured_at, "
               f"created_at) VALUES ('regular.payment_captured', 'rb-1', '{order}', 500, {T}, {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    _order(url, "o1")
    with pytest.raises(REFUSED):
        _order(url, "o2")  # one open order per booking
    _order(url, "o3", status="expired")
    with pytest.raises(REFUSED):
        _order(url, "o4", status="captured")  # captured needs the payment id and time
    _order(url, "o5", status="captured", payment="'pay-1'", captured=T)
    with pytest.raises(REFUSED):
        _order(url, "o6", status="captured", payment="'pay-1'", captured=T)  # one payment, one order
    _event(url, "o5")
    with pytest.raises(REFUSED):
        _event(url, "o5")  # one event per order


def test_downgrade_is_refused_with_rows_and_restores_0051_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _order(url, "o1")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0052"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM regular_payment_orders")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0052"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
