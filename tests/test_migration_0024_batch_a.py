"""Instant Cycle 2: migration 0024 (Migration Batch A) on a temporary SQLite
file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only —
never a shared, staging or production database.

- Upgrade keeps existing jobs untouched (every new column NULL) and accepts
  the new statuses and event types; the 0023 append-only triggers on
  `job_events` still hold (SQLite rebuilds the table; they are re-created).
- The new constraints hold: frozen price all-or-none and consistent,
  cancellation/no-show recorded, one payment per job, refunds positive,
  `payment_attempts` append-only.
- Downgrade without Batch A data restores the 0023 checks; with any it is
  refused and changes nothing; offline it is refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0023_append_only_audit"
HEAD = "0024_instant_batch_a"
REFUSED = (IntegrityError, DBAPIError)


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _payment(url: str, payment_id: str = "pay-1", job_id: str = "job-1") -> None:
    _exec(url, "INSERT INTO payments (id, job_id, provider, provider_order_id, receipt, amount_minor, currency, "
               f"status, refunded_minor, expires_at) VALUES ('{payment_id}', '{job_id}', 'mock', 'order_{payment_id}', "
               f"'rcpt-{payment_id}', 117882, 'INR', 'created', 0, '2030-01-03 05:15:00+00')")


def test_upgrade_keeps_existing_jobs_and_accepts_the_new_vocabulary(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _seed_job(create_engine(url))
    with pytest.raises(REFUSED):
        _exec(url, "UPDATE jobs SET status = 'cancelled' WHERE id = 'job-1'")  # unknown before 0024
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT COUNT(*) FROM jobs WHERE total_minor IS NULL AND cancelled_at IS NULL "
                        "AND price_book_version IS NULL AND cancel_free_until IS NULL") == 1
    _exec(url, "UPDATE jobs SET status = 'cancelled', cancelled_at = '2030-01-03 05:00:00+00', "
               "cancellation_reason = 'other', cancelled_by_type = 'operations', cancellation_fee_minor = 0 "
               "WHERE id = 'job-1'")
    _exec(url, "INSERT INTO job_events (job_id, event_type, from_status, to_status, actor_type, created_at) "
               "VALUES ('job-1', 'cancelled', 'in_progress', 'cancelled', 'system', '2030-01-03 05:00:00+00')")
    with pytest.raises(REFUSED):  # 0023's append-only trigger survived the table change
        _exec(url, "DELETE FROM job_events")


@pytest.mark.parametrize("sql", [
    # price: partial, then inconsistent total
    "UPDATE jobs SET total_minor = 10 WHERE id = 'job-1'",
    "UPDATE jobs SET price_book_version = 'v', price_status = 'final', subtotal_minor = 10, gst_rate_bps = 1800, "
    "gst_minor = 2, total_minor = 13, price_currency = 'INR' WHERE id = 'job-1'",
    "UPDATE jobs SET price_book_version = 'v', price_status = 'guess', subtotal_minor = 10, gst_rate_bps = 1800, "
    "gst_minor = 2, total_minor = 12, price_currency = 'INR' WHERE id = 'job-1'",
    # cancellation / no-show must be recorded with their status
    "UPDATE jobs SET status = 'cancelled' WHERE id = 'job-1'",
    "UPDATE jobs SET status = 'no_show' WHERE id = 'job-1'",
    "UPDATE jobs SET cancellation_policy_version = 1 WHERE id = 'job-1'",
], ids=["price-partial", "price-total", "price-status", "cancel-unrecorded", "no-show-unrecorded", "policy-partial"])
def test_job_constraints(url: str, sql: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _seed_job(create_engine(url))
    with pytest.raises(REFUSED):
        _exec(url, sql)


def test_payment_constraints_and_append_only_attempts(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _seed_job(create_engine(url))
    _payment(url)
    with pytest.raises(REFUSED):
        _payment(url, "pay-2")  # one payment per job
    with pytest.raises(REFUSED):  # captured without the provider payment
        _exec(url, "UPDATE payments SET status = 'captured' WHERE id = 'pay-1'")
    with pytest.raises(REFUSED):
        _exec(url, "INSERT INTO refunds (id, payment_id, amount_minor, reason, status, requested_by_type) "
                   "VALUES ('rfd-1', 'pay-1', 0, 'other', 'pending', 'system')")
    _exec(url, "INSERT INTO payment_attempts (payment_id, source, signature_verified, outcome) "
               "VALUES ('pay-1', 'client', FALSE, 'signature_invalid')")
    with pytest.raises(REFUSED):
        _exec(url, "UPDATE payment_attempts SET outcome = 'captured'")
    with pytest.raises(REFUSED):
        _exec(url, "DELETE FROM payment_attempts")


def test_downgrade_restores_0023_when_no_batch_a_data(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    _exec(url, "INSERT INTO job_events (job_id, event_type, from_status, to_status, actor_type, created_at) "
               "VALUES ('job-1', 'started', 'scope_confirmed', 'in_progress', 'system', '2030-01-03 05:00:00+00')")
    command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    with pytest.raises(REFUSED):
        _exec(url, "UPDATE jobs SET status = 'payment_pending' WHERE id = 'job-1'")
    with pytest.raises(REFUSED):
        _exec(url, "DELETE FROM job_events")  # 0023 triggers still in place
    command.upgrade(config, HEAD)


def test_downgrade_is_refused_with_batch_a_data(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    _payment(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0024: 1 payment"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert _scalar(url, "SELECT COUNT(*) FROM payments") == 1


def test_offline_downgrade_is_refused(tmp_path) -> None:  # type: ignore[no-untyped-def]
    config = _config(f"sqlite:///{tmp_path / 'offline.db'}")
    with pytest.raises(RuntimeError, match="Offline downgrade of 0024 is refused"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
