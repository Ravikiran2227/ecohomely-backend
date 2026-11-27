"""T2-M4: migration 0036 on a temporary SQLite file and T2's disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- `earning_entries` is append-only (UPDATE and DELETE refused on both, TRUNCATE on PostgreSQL); one `job_fee` per job;
  a fee is positive; the kind, status and model are known values.
- `payout_lines`: earned + carried in = payable + carried forward; payable/paid lines carry nothing forward, carried /
  held lines pay nothing; a paid line has its reference; one line per worker and week.
- `payout_batches`: never decided by the proposer; one live (not rejected) batch per week.
- Downgrade without rows restores 0035; with rows it is refused and changes nothing; offline downgrade refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0035_t_onboarding_gates"
HEAD = "0036_t2_earnings_payouts"
REFUSED = (IntegrityError, DBAPIError)
T = "'2030-01-08 05:00:00+00'"
TABLES = {"earning_entries", "payout_holds", "payout_week_closures", "payout_batches", "payout_lines"}


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _worker_and_job(url: str) -> None:
    _exec(url, "INSERT INTO workers (id, workforce_type, name, phone, service_category, active, created_at, updated_at) "
               f"VALUES ('w-1', 'vendor_worker', 'W', '+919800000001', 'cleaning', TRUE, {T}, {T})")
    _exec(url, "INSERT INTO jobs (id, assigned_worker_id, customer_name, service_category, package_name, address, area, "
               "latitude, longitude, scheduled_at, estimated_duration_minutes, priority, status, created_at, "
               f"updated_at) VALUES ('job-1', 'w-1', 'C', 'cleaning', 'P', 'A', 'Area', 17.7, 83.3, {T}, 60, 'normal', "
               f"'completed', {T}, {T})")


def _entry(url: str, *, job: str = "job-1", fee: int = 25000, kind: str = "job_fee", model: str = "instant") -> None:
    _exec(url, "INSERT INTO earning_entries (worker_id, job_id, kind, fee_minor, currency, fee_table_version, "
               "fee_status, model, service_category, week, earned_at, created_at) VALUES "
               f"('w-1', '{job}', '{kind}', {fee}, 'INR', 'fee-test-v1', 'provisional', '{model}', 'cleaning', "
               f"'2030-W02', {T}, {T})")


def _week(url: str, week: str = "2030-W02") -> None:
    _exec(url, "INSERT INTO payout_week_closures (week, closed_at, closed_by, minimum_minor) "
               f"VALUES ('{week}', {T}, 'system:test', 10000)")


def _line(url: str, *, earned: int, carried_in: int = 0, amount: int, forward: int, state: str,
          week: str = "2030-W02", reference: str | None = None) -> None:
    ref, paid = ("NULL", "NULL") if reference is None else (f"'{reference}'", T)
    _exec(url, "INSERT INTO payout_lines (week, worker_id, earned_minor, carried_in_minor, amount_minor, "
               "carry_forward_minor, state, transfer_reference, paid_at) VALUES "
               f"('{week}', 'w-1', {earned}, {carried_in}, {amount}, {forward}, '{state}', {ref}, {paid})")


def _batch(url: str, *, state: str = "pending", decided_by: str | None = None) -> None:
    decided = "NULL" if decided_by is None else f"'{decided_by}'"
    _exec(url, "INSERT INTO payout_batches (week, state, total_minor, line_count, proposed_by, proposed_at, "
               f"decided_by, decided_at) VALUES ('2030-W02', '{state}', 25000, 1, 'stf-fo1', {T}, {decided}, "
               f"{'NULL' if decided_by is None else T})")


def test_the_ledger_is_append_only_and_one_credit_per_job(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _worker_and_job(url)
    _entry(url)
    for sql in ("UPDATE earning_entries SET fee_minor = 1", "DELETE FROM earning_entries"):
        with pytest.raises(REFUSED, match="append-only"):
            _exec(url, sql)
    if url.startswith("postgresql"):
        with pytest.raises(REFUSED, match="append-only"):
            _exec(url, "TRUNCATE earning_entries")
    for bad in ({}, {"fee": 0}, {"kind": "bonus"}, {"model": "other"}):  # a second credit, no fee, unknown values
        with pytest.raises(REFUSED):
            _entry(url, **bad)  # type: ignore[arg-type]
    assert _scalar(url, "SELECT fee_minor FROM earning_entries") == 25000


def test_payout_line_arithmetic_in_the_database(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _worker_and_job(url)
    _week(url)
    for bad in ({"earned": 25000, "amount": 20000, "forward": 0, "state": "payable"},  # sums differ
                {"earned": 25000, "amount": 0, "forward": 25000, "state": "payable"},  # payable but nothing to pay
                {"earned": 25000, "amount": 25000, "forward": 0, "state": "carried"},  # carried but paying
                {"earned": 25000, "amount": 25000, "forward": 0, "state": "paid"},  # paid without a reference
                {"earned": -1, "amount": 0, "forward": -1, "state": "carried"},
                {"earned": 25000, "amount": 25000, "forward": 0, "state": "unknown"}):
        with pytest.raises(REFUSED):
            _line(url, **bad)  # type: ignore[arg-type]
    _line(url, earned=5000, carried_in=20000, amount=25000, forward=0, state="paid", reference="MOCKTRF-2030-W02-1")
    with pytest.raises(REFUSED):  # one line per worker and week
        _line(url, earned=5000, amount=0, forward=5000, state="held")


def test_payout_batches_need_two_people_and_one_live_batch_per_week(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _week(url)
    for bad in ({"state": "approved", "decided_by": "stf-fo1"},  # the proposer decides
                {"state": "approved"},  # decided without a decider
                {"state": "pending", "decided_by": "stf-fa1"}):
        with pytest.raises(REFUSED):
            _batch(url, **bad)  # type: ignore[arg-type]
    _batch(url, state="rejected", decided_by="stf-fa1")
    _batch(url)  # a live batch after a rejected one
    with pytest.raises(REFUSED):
        _batch(url)  # a second live batch for the week
    assert _scalar(url, "SELECT COUNT(*) FROM payout_batches") == 2


def test_downgrade_without_rows_restores_0035_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["entry", "week"])
def test_downgrade_is_refused_with_rows_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    if data == "entry":
        _worker_and_job(url)
        _entry(url)
    else:
        _week(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0036"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0036"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
