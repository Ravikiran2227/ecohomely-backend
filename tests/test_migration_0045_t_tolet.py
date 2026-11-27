"""S1-T4: migration 0045 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- New tables `tolet_orders`, `tolet_listing_states`, `tolet_review_items`, `tolet_events`; checks; the outbox is
  append-only (UPDATE / DELETE refused; TRUNCATE too on PostgreSQL).
- Downgrade without rows restores 0044; with any ToLet row it is refused, changing nothing; offline refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0044_t_teams_subscriptions"
HEAD = "0045_t_tolet"
NEW_TABLES = {"tolet_orders", "tolet_listing_states", "tolet_review_items", "tolet_events"}


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _order(url: str, *, plan: str = "weekly", status: str = "created", amount: int = 9900) -> None:
    _exec(url, "INSERT INTO tolet_orders (id, listing_id, owner_uid, plan_code, amount_minor, currency, duration_days, "
               "provider, provider_order_id, status, expires_at, created_at, updated_at) VALUES "
               f"('tord-1', 'lst_1', 'uid-1', '{plan}', {amount}, 'INR', 7, 'mock', 'order_1', '{status}', {T}, {T}, {T})")


def _event(url: str, kind: str = "tolet.expired") -> None:
    _exec(url, "INSERT INTO tolet_events (event_type, listing_id, payload, created_at) "
               f"VALUES ('{kind}', 'lst_1', '{{}}', {T})")


def test_the_upgrade_adds_the_tables(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert NEW_TABLES <= _tables(url)
    columns = {c["name"] for t in NEW_TABLES for c in inspect(create_engine(url)).get_columns(t)}
    assert not {"phone", "phone_e164", "address", "email"} & columns


def test_the_checks_and_the_append_only_outbox(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    for bad in ({"plan": "gold"}, {"status": "paid"}, {"amount": 0}, {"status": "captured"}):
        with pytest.raises(REFUSED):
            _order(url, **bad)  # type: ignore[arg-type]
    with pytest.raises(REFUSED):
        _event(url, "tolet.deleted")
    _event(url)
    _event(url)
    assert _scalar(url, "SELECT COUNT(*) FROM tolet_events") == 2  # seq may have gaps (PostgreSQL): only increasing
    for sql in ("UPDATE tolet_events SET listing_id = 'x'", "DELETE FROM tolet_events"):
        with pytest.raises(REFUSED, match="append-only"):
            _exec(url, sql)
    if url.startswith("postgresql"):
        with pytest.raises(REFUSED, match="append-only"):
            _exec(url, "TRUNCATE tolet_events")


def test_downgrade_without_rows_restores_0044_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert not NEW_TABLES & _tables(url)
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["order", "event"])
def test_downgrade_is_refused_with_rows_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _order(url) if data == "order" else _event(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0045"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert NEW_TABLES <= _tables(url)


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0045"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
