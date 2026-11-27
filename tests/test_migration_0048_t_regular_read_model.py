"""ANL-RM-001: migration 0048 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- New tables `regular_rm_bookings`, `regular_rm_events` (no contact columns); one event per (booking, seq); money not
  negative.
- Downgrade without rows restores 0047; with any row it is refused; offline refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0047_t_reveals_staff_tools"
HEAD = "0048_t_regular_read_model"
NEW_TABLES = {"regular_rm_bookings", "regular_rm_events"}


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _event(url: str, event_id: str = "rb-b1-1", seq: int = 1) -> None:
    _exec(url, "INSERT INTO regular_rm_events (event_id, booking_id, seq, action, status, occurred_at, received_at) "
               f"VALUES ('{event_id}', 'b1', {seq}, 'create', 'pending', {T}, {T})")


def _booking(url: str, amount: int = 100) -> None:
    _exec(url, "INSERT INTO regular_rm_bookings (booking_id, seq, last_event_id, last_action, occurred_at, status, "
               "price_source, amount_minor, payment_status, customer_payment_confirmed, invoice_linked, "
               f"completed_with_otp, received_at) VALUES ('b1', 1, 'rb-b1-1', 'create', {T}, 'pending', 'server', "
               f"{amount}, 'unpaid', false, false, false, {T})")


def test_the_upgrade_adds_the_tables(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert NEW_TABLES <= _tables(url)
    columns = {c["name"] for t in NEW_TABLES for c in inspect(create_engine(url)).get_columns(t)}
    assert not {"phone", "phone_e164", "address", "email", "name", "latitude", "longitude", "note"} & columns
    _event(url)
    with pytest.raises(REFUSED):
        _event(url, event_id="rb-b1-x")  # the same (booking, seq)
    with pytest.raises(REFUSED):
        _booking(url, amount=-1)
    _booking(url)


def test_downgrade_without_rows_restores_0047_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert not NEW_TABLES & _tables(url)
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_downgrade_is_refused_with_rows_and_changes_nothing(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _event(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0048"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert NEW_TABLES <= _tables(url)


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0048"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
