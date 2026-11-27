"""S1-T3: migration 0044 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- New tables `worker_teams`, `worker_team_members`, `worker_team_invites`, `subscription_orders`; new columns
  `worker_applications.partner_type`, `worker_subscriptions.period_start`.
- One ACTIVE membership per person (partial unique index); membership, invite and order checks.
- Downgrade without rows restores 0043; with a team, an invite, an order, a partner type or a paid period it is refused,
  changing nothing; offline refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0043_t2_review1_fixes"
HEAD = "0044_t_teams_subscriptions"
NEW_TABLES = {"worker_teams", "worker_team_members", "worker_team_invites", "subscription_orders"}


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _columns(url: str, table: str) -> set[str]:
    return {c["name"] for c in inspect(create_engine(url)).get_columns(table)}


def _team(url: str) -> None:
    _exec(url, f"INSERT INTO worker_teams (id, owner_subject, created_at, updated_at) VALUES ('team-1', 'uid-o', {T}, {T})")


def _member(url: str, member_id: str, subject: str, *, status: str = "active", ended: str = "NULL",
            role: str = "member") -> None:
    _exec(url, "INSERT INTO worker_team_members (id, team_id, auth_subject, role, status, joined_at, ended_at) "
               f"VALUES ('{member_id}', 'team-1', '{subject}', '{role}', '{status}', {T}, {ended})")


def _order(url: str, *, status: str = "created", amount: int = 99900, payment: str = "NULL") -> None:
    _exec(url, "INSERT INTO subscription_orders (id, auth_subject, plan, amount_minor, currency, provider, "
               "provider_order_id, provider_payment_id, status, expires_at, created_at, updated_at) VALUES "
               f"('sord-1', 'uid-p', 'solo', {amount}, 'INR', 'mock', 'order_1', {payment}, '{status}', {T}, {T}, {T})")


def test_the_upgrade_adds_the_tables_and_columns(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert NEW_TABLES <= _tables(url)
    assert "partner_type" in _columns(url, "worker_applications")
    assert "period_start" in _columns(url, "worker_subscriptions")
    assert not {"phone", "phone_e164"} & _columns(url, "worker_team_invites")  # a hash and a mask only


def test_one_active_membership_per_person_and_the_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _team(url)
    _member(url, "tm-1", "uid-a")
    with pytest.raises(REFUSED):
        _member(url, "tm-2", "uid-a")  # a second ACTIVE membership
    _member(url, "tm-3", "uid-a", status="left", ended=T)  # history is kept
    for bad in ({"role": "boss"}, {"status": "paused"}, {"status": "left"}, {"ended": T}):
        with pytest.raises(REFUSED):
            _member(url, "tm-9", "uid-b", **bad)  # type: ignore[arg-type]
    with pytest.raises(REFUSED):
        _order(url, amount=0)
    with pytest.raises(REFUSED):
        _order(url, status="captured")  # captured needs the payment id
    _order(url)
    assert _scalar(url, "SELECT COUNT(*) FROM worker_team_members") == 2


def test_downgrade_without_rows_restores_0043_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert not NEW_TABLES & _tables(url)
    assert "partner_type" not in _columns(url, "worker_applications")
    assert "period_start" not in _columns(url, "worker_subscriptions")
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["team", "order"])
def test_downgrade_is_refused_with_rows_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    if data == "team":
        _team(url)
    else:
        _order(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0044"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert NEW_TABLES <= _tables(url)


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0044"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
