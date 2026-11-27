"""Contract 17.3: migration 0062 on a temporary SQLite file and the disposable PostgreSQL. One code per customer and
one referral per referred customer; a refusal needs its reason; never self-referred unless refused; a grant needs its
reward; downgrade refused with rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0061_t_coupons"
HEAD = "0062_t_referrals"
TABLES = {"customer_referral_codes", "customer_referrals"}


def _customers(url: str) -> None:
    for cid in ("c-a", "c-b", "c-c", "c-d"):
        _exec(url, f"INSERT INTO customers (id, name, active, created_at, updated_at) VALUES ('{cid}', 'N', TRUE, {T}, {T})")


def _referral(url: str, referred: str, *, referrer: str = "c-a", status: str = "pending", reason: str = "NULL") -> None:
    _exec(url, "INSERT INTO customer_referrals (referrer_id, referred_id, status, refuse_reason, created_at, "
               f"updated_at) VALUES ('{referrer}', '{referred}', '{status}', {reason}, {T}, {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    _customers(url)
    _exec(url, f"INSERT INTO customer_referral_codes (customer_id, code, created_at) VALUES ('c-a', 'EHAAAA2222', {T})")
    with pytest.raises(REFUSED):
        _exec(url, f"INSERT INTO customer_referral_codes (customer_id, code, created_at) VALUES ('c-b', 'EHAAAA2222', {T})")
    _referral(url, "c-b")
    with pytest.raises(REFUSED):
        _referral(url, "c-b", referrer="c-c")  # one referral per referred customer
    for bad in ({"status": "refused"}, {"reason": "'refunded'"}, {"status": "refused", "reason": "'whatever'"},
                {"status": "held"}, {"status": "granted"}, {"status": "paused"}, {"referrer": "c-c"}):
        with pytest.raises(REFUSED):
            _referral(url, "c-c", **bad)  # the last one: c-c refers itself while pending
    _referral(url, "c-a", status="refused", reason="'self_referral'")  # self only as a refusal
    _referral(url, "c-d", status="refused", reason="'recycled_number'")


def test_downgrade_is_refused_with_rows_and_restores_0061_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _customers(url)
    _referral(url, "c-b")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0062"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM customer_referrals")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0062"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
