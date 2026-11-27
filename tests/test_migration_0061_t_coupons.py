"""Contract 17.2: migration 0061 on a temporary SQLite file and the disposable PostgreSQL. Live only with both approvals
by two people other than the proposer; spend within the budget; one redemption per job; on PostgreSQL the job's split
adds up to the total minus the discount; downgrade refused with rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0060_t_dynamic_content"
HEAD = "0061_t_coupons"
TABLES = {"marketing_coupons", "coupon_redemptions", "coupon_attempts"}
LATER = "'2030-02-08 05:00:00+00'"


def _coupon(url: str, cid: str, *, status: str = "proposed", offer: str = "NULL", budget: str = "NULL",
            spent: int = 0, value: int = 10, kind: str = "percent") -> None:
    _exec(url, "INSERT INTO marketing_coupons (id, code, discount_type, value, eligible, valid_from, valid_to, "
               "per_person_limit, total_budget_minor, min_order_minor, spent_minor, status, proposed_by, "
               "offer_decided_by, budget_decided_by, version, created_at, updated_at) VALUES "
               f"('{cid}', '{cid.upper()}', '{kind}', {value}, '{{}}', {T}, {LATER}, 1, 1000, 0, {spent}, '{status}', "
               f"'stf-mk', {offer}, {budget}, 1, {T}, {T})")


def _job(url: str, jid: str, *, discount: str | None = None, advance: int = 500, balance: int = 500) -> None:
    column, value = ("", "") if discount is None else (", discount_minor", f", {discount}")
    _exec(url, "INSERT INTO jobs (id, customer_name, service_category, package_name, address, area, latitude, "
               "longitude, scheduled_at, estimated_duration_minutes, priority, status, created_at, updated_at, "
               "price_book_version, price_status, subtotal_minor, gst_rate_bps, gst_minor, total_minor, "
               f"price_currency, advance_minor, balance_minor{column}) VALUES "
               f"('{jid}', 'C', 'S', 'P', 'A', 'Ar', 17.7, 83.3, {T}, 60, 'normal', 'requested', {T}, {T}, "
               f"'v1', 'provisional', 1000, 0, 0, 1000, 'INR', {advance}, {balance}{value})")


def _redemption(url: str, jid: str, status: str = "reserved", reason: str = "NULL") -> None:
    _exec(url, "INSERT INTO coupon_redemptions (coupon_id, job_id, customer_id, discount_minor, status, "
               f"cancel_reason, created_at, updated_at) VALUES ('cp-1', '{jid}', 'c', 100, '{status}', {reason}, "
               f"{T}, {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    assert "discount_minor" in {c["name"] for c in inspect(create_engine(url)).get_columns("jobs")}
    _coupon(url, "cp-1", status="live", offer="'stf-h'", budget="'stf-fa'")
    for bad in ({"status": "live"}, {"status": "live", "offer": "'stf-h'"}, {"offer": "'stf-mk'"},
                {"budget": "'stf-mk'"}, {"offer": "'stf-h'", "budget": "'stf-h'"}, {"spent": 1001},
                {"value": 101}, {"kind": "free"}, {"status": "paused"}):
        with pytest.raises(REFUSED):
            _coupon(url, "cp-bad", **bad)
    _job(url, "job-1", discount="100", advance=450, balance=450)
    _redemption(url, "job-1")
    with pytest.raises(REFUSED):
        _redemption(url, "job-1")  # one per job
    _job(url, "job-2")
    for bad in ({"status": "cancelled"}, {"status": "reserved", "reason": "'x'"}):
        with pytest.raises(REFUSED):
            _redemption(url, "job-2", **bad)
    if url.startswith("postgresql"):  # the jobs CHECKs exist on PostgreSQL only (SQLite: native ADD COLUMN, as 0029)
        for bad in ({"discount": "100"}, {"discount": "1000", "advance": 0, "balance": 0},
                    {"discount": "0"}):
            with pytest.raises(REFUSED):
                _job(url, "job-bad", **bad)


def test_downgrade_is_refused_with_rows_and_restores_0060_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _coupon(url, "cp-1")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0061"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM marketing_coupons")
    _job(url, "job-1", discount="100", advance=450, balance=450)
    with pytest.raises(RuntimeError, match="jobs with a discount"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM jobs")
    command.downgrade(config, PREVIOUS)
    inspector = inspect(create_engine(url))
    assert not TABLES & set(inspector.get_table_names())
    assert "discount_minor" not in {c["name"] for c in inspector.get_columns("jobs")}
    if url.startswith("postgresql"):
        _job(url, "job-2")  # the original split rule is back
        with pytest.raises(REFUSED):
            _exec(url, "UPDATE jobs SET advance_minor = 400 WHERE id = 'job-2'")
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0061"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
