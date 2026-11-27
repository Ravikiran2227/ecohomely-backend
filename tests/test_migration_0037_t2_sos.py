"""T2-M5: migration 0037 on a temporary SQLite file and T2's disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- `sos_alerts`: known status and reporter; an acknowledged SOS records when; closed <=> closed_at.
- Downgrade without rows restores 0036; with rows it is refused and changes nothing; offline downgrade refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import _exec, _scalar, _worker_and_job

PREVIOUS = "0036_t2_earnings_payouts"
HEAD = "0037_t2_sos"
REFUSED = (IntegrityError, DBAPIError)
T = "'2030-01-08 05:00:00+00'"


def _sos(url: str, *, status: str = "open", reporter: str = "customer", acked: bool = False,
         closed: bool = False) -> None:
    _exec(url, "INSERT INTO sos_alerts (job_id, reporter_type, reporter_id, status, rate_limited, created_at, "
               f"acknowledged_at, closed_at) VALUES ('job-1', '{reporter}', 'c-1', '{status}', FALSE, {T}, "
               f"{T if acked else 'NULL'}, {T if closed else 'NULL'})")


def test_sos_rules_in_the_database(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _worker_and_job(url)
    _sos(url)
    for bad in ({"status": "unknown"}, {"reporter": "staff"}, {"status": "acknowledged"},  # no acknowledged_at
                {"status": "closed"}, {"status": "open", "closed": True}):
        with pytest.raises(REFUSED):
            _sos(url, **bad)  # type: ignore[arg-type]
    _sos(url, status="acknowledged", acked=True)
    _sos(url, status="closed", closed=True)
    _exec(url, f"INSERT INTO sos_notes (sos_id, author, body, created_at) VALUES (1, 'stf-io1', 'called', {T})")
    with pytest.raises(REFUSED):
        _exec(url, f"INSERT INTO sos_notes (sos_id, author, body, created_at) VALUES (1, 'stf-io1', '  ', {T})")
    assert _scalar(url, "SELECT COUNT(*) FROM sos_alerts") == 3


def test_downgrade_without_rows_restores_0036_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert not {"sos_alerts", "sos_notes"} & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_downgrade_is_refused_with_rows_and_offline(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _worker_and_job(url)
    _sos(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0037"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    with pytest.raises(RuntimeError, match="Offline downgrade of 0037"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
