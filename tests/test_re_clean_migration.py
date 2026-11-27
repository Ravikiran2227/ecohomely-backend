"""Phase 2.4C: migration 0016 (re-clean follow-up links and events).

Upgrade, downgrade and re-upgrade; the link constraints; the downgrade's
refusal while re-clean data exists (it changes nothing); the refusal of an
offline downgrade. Runs on a temporary SQLite file, and on PostgreSQL when
`ECOHOMELY_TEST_POSTGRES_URL` points at a DISPOSABLE database (its schema is
dropped first). No shared or live database."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.session import Database
from tests.disposable_db import assert_disposable, disposable_postgres_url

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PREVIOUS = "0015_worker_and_staff_identity"
HEAD = "0016_re_clean_follow_up"
PG_URL = disposable_postgres_url()


def _config(url: str) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    config.attributes["configure_logger"] = False
    return config


@pytest.fixture(params=["sqlite", "postgres"])
def url(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'migrate.db'}"
        return
    if not PG_URL:
        pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
    database = Database(PG_URL)
    assert_disposable(database.engine)

    def reset() -> None:
        Base.metadata.drop_all(database.engine)
        with database.engine.begin() as connection:
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))

    reset()
    yield PG_URL
    reset()
    database.dispose()


def _job(job_id: str, link: str = "NULL", issue: str = "NULL") -> str:
    return ("INSERT INTO jobs (id, customer_name, service_category, package_name, address, area, latitude, longitude, "
            "scheduled_at, estimated_duration_minutes, priority, status, re_clean_of_job_id, re_clean_issue_id) "
            f"VALUES ('{job_id}', 'C', 'Cleaning', 'P', 'A', 'Area', 1.0, 2.0, '2030-01-03 04:30:00+00', 60, "
            f"'normal', 'ready_for_dispatch', {link}, {issue})")


def _issue(issue_id: str, job_id: str) -> str:
    return ("INSERT INTO quality_issues (id, job_id, issue_type, status, description) "
            f"VALUES ('{issue_id}', '{job_id}', 're_clean_required', 'open', 'x')")


def _counts(engine: Engine) -> tuple[int, int]:
    with engine.connect() as connection:
        return (connection.execute(text("SELECT COUNT(*) FROM jobs")).scalar_one(),
                connection.execute(text("SELECT COUNT(*) FROM job_events")).scalar_one())


def test_upgrade_downgrade_and_re_upgrade_keep_existing_jobs(url: str) -> None:
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(_job("job-old").replace(", re_clean_of_job_id, re_clean_issue_id", "")
                                .replace(", NULL, NULL)", ")")))
    command.upgrade(config, HEAD)
    columns = {c["name"]: c for c in inspect(engine).get_columns("jobs")}
    assert columns["re_clean_of_job_id"]["nullable"] and columns["re_clean_issue_id"]["nullable"]
    indexes = {i["name"]: i for i in inspect(engine).get_indexes("jobs")}
    assert indexes["uq_jobs_re_clean_issue_id"]["unique"] and "ix_jobs_re_clean_of_job_id" in indexes
    with engine.connect() as connection:  # nothing invented for an existing job
        assert connection.execute(text("SELECT re_clean_of_job_id, re_clean_issue_id FROM jobs")).one() == (None, None)

    command.downgrade(config, PREVIOUS)  # no re-clean data: allowed
    assert "re_clean_of_job_id" not in {c["name"] for c in inspect(engine).get_columns("jobs")}
    command.upgrade(config, HEAD)
    assert "re_clean_issue_id" in {c["name"] for c in inspect(engine).get_columns("jobs")}
    engine.dispose()


def test_constraints_enforce_complete_unique_non_self_links(url: str) -> None:
    command.upgrade(_config(url), HEAD)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(_job("job-a")))
        connection.execute(text(_issue("issue-a", "job-a")))
        connection.execute(text(_job("job-b", "'job-a'", "'issue-a'")))
        connection.execute(text("INSERT INTO job_events (job_id, event_type, actor_type, created_at) "
                                "VALUES ('job-a', 're_clean_created', 'system', CURRENT_TIMESTAMP)"))
    for bad in (_job("job-c", "'job-a'"),                    # parent without issue
                _job("job-d", "NULL", "'issue-a'"),          # issue without parent
                _job("job-e", "'job-a'", "'issue-a'"),       # a second follow-up for the same issue
                _job("job-f", "'job-f'", "'issue-a'"),       # a link to itself
                _job("job-g", "'job-missing'", "'issue-a'")):  # an unknown parent
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(bad))
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text("INSERT INTO job_events (job_id, event_type, actor_type, created_at) "
                                "VALUES ('job-a', 're_clean_cancelled', 'system', CURRENT_TIMESTAMP)"))
    engine.dispose()


@pytest.mark.parametrize("data", ["follow_up", "event"])
def test_downgrade_refuses_while_re_clean_data_exists_and_changes_nothing(url: str, data: str) -> None:
    config = _config(url)
    command.upgrade(config, HEAD)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(_job("job-a")))
        if data == "follow_up":
            connection.execute(text(_issue("issue-a", "job-a")))
            connection.execute(text(_job("job-b", "'job-a'", "'issue-a'")))
        else:
            connection.execute(text("INSERT INTO job_events (job_id, event_type, actor_type, created_at) "
                                    "VALUES ('job-a', 're_clean_failed', 'system', CURRENT_TIMESTAMP)"))
    before = _counts(engine)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0016"):
        command.downgrade(config, PREVIOUS)
    assert _counts(engine) == before
    assert "re_clean_of_job_id" in {c["name"] for c in inspect(engine).get_columns("jobs")}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == HEAD
    engine.dispose()


def test_an_offline_downgrade_is_refused() -> None:
    with pytest.raises(RuntimeError, match="Offline downgrade of 0016"):
        command.downgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), f"{HEAD}:{PREVIOUS}", sql=True)
