"""T-M2: migration 0034 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only.

- Upgrade adds the three nullable `worker_applications` columns; an existing application keeps its data (all NULL).
- Downgrade without partner pincodes removes them; with any of them set it is refused and changes nothing; offline
  downgrade is refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0033_t_direct_assignment"
HEAD = "0034_t_partner_pincodes"
COLUMNS = {"home_pincode", "requested_pincodes", "approved_pincodes"}
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _columns(url: str) -> set[str]:
    return {c["name"] for c in inspect(create_engine(url)).get_columns("worker_applications")}


def _application(url: str, app_id: str = "wap-1") -> None:
    _exec(url, "INSERT INTO worker_applications (id, auth_subject, phone, name, service_categories, status, "
               f"created_at, updated_at) VALUES ('{app_id}', 'uid-{app_id}', '+919000000001', 'A', '[\"cleaning\"]', "
               f"'submitted', {T}, {T})")


def test_upgrade_adds_nullable_columns_and_keeps_existing_rows(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    assert not COLUMNS & _columns(url)
    _application(url)
    command.upgrade(config, HEAD)
    assert COLUMNS <= _columns(url)
    assert _scalar(url, "SELECT COUNT(*) FROM worker_applications WHERE home_pincode IS NULL "
                        "AND requested_pincodes IS NULL AND approved_pincodes IS NULL") == 1
    _exec(url, "UPDATE worker_applications SET home_pincode = '530017', requested_pincodes = '[\"530017\"]'")
    assert _scalar(url, "SELECT home_pincode FROM worker_applications") == "530017"


def test_downgrade_without_pincodes_removes_the_columns(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _application(url)
    command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    assert not COLUMNS & _columns(url)
    assert _scalar(url, "SELECT COUNT(*) FROM worker_applications") == 1
    command.upgrade(config, HEAD)  # re-upgrade
    assert COLUMNS <= _columns(url)


@pytest.mark.parametrize("column, value", [("home_pincode", "'530017'"), ("requested_pincodes", "'[\"530001\"]'"),
                                           ("approved_pincodes", "'[\"530001\"]'")])
def test_downgrade_is_refused_while_pincodes_are_held(url: str, column: str, value: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _application(url)
    _exec(url, f"UPDATE worker_applications SET {column} = {value}")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0034"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert COLUMNS <= _columns(url)


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0034"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
