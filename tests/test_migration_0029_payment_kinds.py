"""T-M1b: migration 0029 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only.

- Upgrade adds `payments.kind`/`sequence` and `jobs.advance_minor`/`balance_minor`; an existing payment becomes an
  advance of sequence 1 and keeps its data; the one-payment-per-job rule becomes one per job, kind and sequence; the
  payments CHECK constraints survive the rebuild (SQLite).
- Downgrade without the new data restores the old rule and removes the columns; with a non-advance payment or a
  frozen split it is refused and changes nothing; re-upgrade works; offline is refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0028_service_area_routes"
HEAD = "0029_payment_kinds_and_split"
REFUSED = (IntegrityError, DBAPIError)
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _columns(url: str, table: str) -> set[str]:
    return {c["name"] for c in inspect(create_engine(url)).get_columns(table)}


def _payment(url: str, n: int, extra_cols: str = "", extra_vals: str = "", status: str = "created") -> None:
    _exec(url, "INSERT INTO payments (id, job_id, provider, provider_order_id, receipt, amount_minor, currency, status, "
               f"refunded_minor, expires_at, created_at, updated_at{extra_cols}) VALUES ('pay-{n}', 'job-1', 'mock', "
               f"'order-{n}', 'rcpt-{n}', 5000, 'INR', '{status}', 0, {T}, {T}, {T}{extra_vals})")


def test_upgrade_keeps_a_payment_as_the_advance_and_changes_the_rule(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _seed_job(create_engine(url))
    _payment(url, 1)
    with pytest.raises(REFUSED):  # before: one payment per job
        _payment(url, 2)
    command.upgrade(config, HEAD)
    assert {"kind", "sequence"} <= _columns(url, "payments") and {"advance_minor", "balance_minor"} <= _columns(url, "jobs")
    assert _scalar(url, "SELECT kind || ':' || sequence FROM payments WHERE id = 'pay-1'") == "advance:1"
    assert _scalar(url, "SELECT amount_minor FROM payments WHERE id = 'pay-1'") == 5000
    _payment(url, 3, ", kind, sequence", ", 'balance', 1")  # now: one per job, kind and sequence
    _payment(url, 4, ", kind, sequence", ", 'extra', 1")
    _payment(url, 5, ", kind, sequence", ", 'extra', 2")
    with pytest.raises(REFUSED):
        _payment(url, 6, ", kind, sequence", ", 'balance', 1")
    with pytest.raises(REFUSED):
        _payment(url, 7)  # a second default (advance, 1)
    with pytest.raises(REFUSED):
        _payment(url, 8, ", kind, sequence", ", 'refund', 1")  # unknown kind
    with pytest.raises(REFUSED):
        _payment(url, 9, ", kind, sequence", ", 'extra', 0")  # sequence starts at 1
    with pytest.raises(REFUSED):
        _payment(url, 10, ", kind, sequence", ", 'extra', 3", status="weird")  # the status CHECK survived


def test_the_job_split_must_add_up_on_postgresql(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _seed_job(create_engine(url))
    if url.startswith("postgresql"):  # SQLite gets the columns without the CHECK (see the migration)
        with pytest.raises(REFUSED):
            _exec(url, "UPDATE jobs SET advance_minor = 1, balance_minor = 1")
        with pytest.raises(REFUSED):
            _exec(url, "UPDATE jobs SET advance_minor = 1")  # both set, or neither
    _exec(url, "UPDATE jobs SET price_book_version = 'v', price_status = 'provisional', subtotal_minor = 100, "
               "gst_rate_bps = 0, gst_minor = 0, total_minor = 100, price_currency = 'INR', advance_minor = 50, "
               "balance_minor = 50")
    assert _scalar(url, "SELECT advance_minor + balance_minor FROM jobs") == 100


def test_downgrade_removes_the_columns_and_restores_the_old_rule(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    _payment(url, 1)
    command.downgrade(config, PREVIOUS)
    assert not {"kind", "sequence"} & _columns(url, "payments")
    assert not {"advance_minor", "balance_minor"} & _columns(url, "jobs")
    assert _scalar(url, "SELECT COUNT(*) FROM payments") == 1
    with pytest.raises(REFUSED):  # one payment per job again
        _payment(url, 2)
    with pytest.raises(REFUSED):  # the status CHECK survived the rebuild
        _exec(url, "UPDATE payments SET status = 'weird'")
    command.upgrade(config, HEAD)  # re-upgrade
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert _scalar(url, "SELECT kind FROM payments WHERE id = 'pay-1'") == "advance"


@pytest.mark.parametrize("data", ["balance_payment", "frozen_split"])
def test_downgrade_is_refused_with_new_data_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    if data == "balance_payment":
        _payment(url, 1, ", kind, sequence", ", 'balance', 1")
    else:
        _exec(url, "UPDATE jobs SET price_book_version = 'v', price_status = 'provisional', subtotal_minor = 100, "
                   "gst_rate_bps = 0, gst_minor = 0, total_minor = 100, price_currency = 'INR', advance_minor = 50, "
                   "balance_minor = 50")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0029"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert {"kind", "sequence"} <= _columns(url, "payments")


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0029"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
