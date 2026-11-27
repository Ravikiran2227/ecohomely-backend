"""C1 T1: migration 0050 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).
`work_item_assignments` (one row per item), `department_handoffs` (two departments, states); downgrade refused with
rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0049_t_review_moderation"
HEAD = "0050_t_department_workspace"
TABLES = {"work_item_assignments", "department_handoffs"}


def _claim(url: str, ref: str = "job-1", department: str = "D4") -> None:
    _exec(url, "INSERT INTO work_item_assignments (item_kind, item_ref, department, assignee_id, version, updated_by, "
               f"updated_at) VALUES ('stuck_job', '{ref}', '{department}', 'stf-1', 1, 'stf-1', {T})")


def _handoff(url: str, src: str = "D9", dst: str = "D4", state: str = "sent") -> None:
    _exec(url, "INSERT INTO department_handoffs (from_department, to_department, note, state, created_by, created_at, "
               f"updated_at) VALUES ('{src}', '{dst}', 'n', '{state}', 'stf-1', {T}, {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    _claim(url)
    with pytest.raises(REFUSED):
        _claim(url)  # one row per item
    with pytest.raises(REFUSED):
        _claim(url, ref="job-2", department="D13")
    _handoff(url, dst="D8")  # shells and D8 receive handoffs
    with pytest.raises(REFUSED):
        _handoff(url, src="D4", dst="D4")
    with pytest.raises(REFUSED):
        _handoff(url, state="done")  # done needs done_at and an accepter


def test_downgrade_is_refused_with_rows_and_restores_0049_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _handoff(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0050"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM department_handoffs")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0050"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
