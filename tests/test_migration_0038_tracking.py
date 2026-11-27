"""T-M2b: migration 0038 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only.

- Upgrade creates `job_location_points`, `job_share_links` and `job_share_views`; their constraints hold (coordinate ranges,
  one point per job and `recorded_at`, one row per token hash, view outcomes).
- Downgrade without data removes them; with any row it is refused and changes nothing; offline refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0037_t2_sos"
HEAD = "0038_t_tracking"
REFUSED = (IntegrityError, DBAPIError)
NEW_TABLES = {"job_location_points", "job_share_links", "job_share_views"}
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _point(url: str, lat: float = 17.7, lng: float = 83.2, recorded: str = T, accuracy: str = "5") -> None:
    _exec(url, "INSERT INTO job_location_points (job_id, worker_id, latitude, longitude, accuracy_m, recorded_at, "
               f"received_at) VALUES ('job-1', 'w-1', {lat}, {lng}, {accuracy}, {recorded}, {T})")


def test_upgrade_creates_the_tables_and_the_constraints_hold(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    assert not NEW_TABLES & _tables(url)
    _seed_job(create_engine(url))
    command.upgrade(config, HEAD)
    assert NEW_TABLES <= _tables(url)
    _point(url)
    with pytest.raises(REFUSED):  # one point per job and recorded_at
        _point(url)
    _point(url, recorded="'2030-01-03 05:00:01+00'")
    for lat, lng, accuracy in ((91, 83.2, "5"), (-91, 83.2, "5"), (17.7, 181, "5"), (17.7, 83.2, "-1")):
        with pytest.raises(REFUSED):
            _point(url, lat, lng, "'2030-01-03 05:00:09+00'", accuracy)
    _exec(url, "INSERT INTO customers (id, name, active) VALUES ('cust-1', 'C', TRUE)")
    link = ("INSERT INTO job_share_links (id, job_id, customer_id, token_hash, created_at) "
            f"VALUES ('{{id}}', 'job-1', 'cust-1', '{{hash}}', {T})")
    _exec(url, link.format(id="shl-1", hash="a" * 64))
    with pytest.raises(REFUSED):  # a token hash is unique
        _exec(url, link.format(id="shl-2", hash="a" * 64))
    view = f"INSERT INTO job_share_views (link_id, viewed_at, outcome) VALUES ('shl-1', {T}, '{{outcome}}')"
    for outcome in ("shown", "ended", "revoked"):
        _exec(url, view.format(outcome=outcome))
    with pytest.raises(REFUSED):
        _exec(url, view.format(outcome="peeked"))


def test_downgrade_without_data_removes_the_tables(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    assert not NEW_TABLES & _tables(url)
    command.upgrade(config, HEAD)  # re-upgrade
    assert NEW_TABLES <= _tables(url)


def test_downgrade_is_refused_with_any_row_and_changes_nothing(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    _point(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0038"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert NEW_TABLES <= _tables(url) and _scalar(url, "SELECT COUNT(*) FROM job_location_points") == 1


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0038"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
