"""Handover v1.32 10P: migration 0057 on a temporary SQLite file and the disposable PostgreSQL. Roles `sm`, `co` and
departments `D13`, `D14` are accepted after the upgrade (refused before); the other CHECKs of the rebuilt tables are
kept; downgrade refused while such rows exist, and offline."""

import pytest
from alembic import command

import app.db.models  # noqa: F401
from app.staff.departments import ROLE_HOME_DEPARTMENT
from app.staff.models import Department, StaffRole
from app.workspace.catalog import DEPARTMENTS
from app.workspace.models import WORKSPACE_DEPARTMENTS
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar
from tests.test_migration_0054_t_marketing_roles import _assign, _grant, _member, _proposal

PREVIOUS = "0056_t_marketing_campaigns"
HEAD = "0057_t_departments_13_14"


def _work(url: str, ref: str, department: str) -> None:
    _exec(url, "INSERT INTO work_item_assignments (item_kind, item_ref, department, version, updated_by, updated_at) "
               f"VALUES ('ticket', '{ref}', '{department}', 1, 'stf-1', {T})")


def _handoff(url: str, src: str, dst: str) -> None:
    _exec(url, "INSERT INTO department_handoffs (from_department, to_department, note, state, created_by, created_at, "
               f"updated_at) VALUES ('{src}', '{dst}', 'n', 'sent', 'stf-1', {T}, {T})")


def test_the_model_knows_the_new_roles_and_departments() -> None:
    assert ROLE_HOME_DEPARTMENT[StaffRole.SM] == Department.D13
    assert ROLE_HOME_DEPARTMENT[StaffRole.CO] == Department.D14
    assert {"D13", "D14"} <= set(WORKSPACE_DEPARTMENTS) and {"D13", "D14"} <= set(DEPARTMENTS)


def test_new_values_only_after_the_upgrade_and_other_checks_kept(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _member(url, "stf-1")
    for refused in (lambda: _grant(url, "stf-1", "sm"), lambda: _assign(url, "stf-1", "D13"),
                    lambda: _work(url, "t-1", "D14"), lambda: _handoff(url, "D9", "D14")):
        with pytest.raises(REFUSED):
            refused()
    command.upgrade(config, HEAD)
    _grant(url, "stf-1", "sm")
    _grant(url, "stf-1", "co")
    _grant(url, "stf-1", "mk")
    _assign(url, "stf-1", "D13")
    _member(url, "stf-2")
    _proposal(url, "stf-2", "D14")
    _work(url, "t-1", "D14")
    _handoff(url, "D9", "D14")
    with pytest.raises(REFUSED):
        _grant(url, "stf-1", "sv")
    with pytest.raises(REFUSED):
        _assign(url, "stf-2", "D15")
    with pytest.raises(REFUSED):
        _handoff(url, "D13", "D13")  # two_departments is kept by the rebuild
    with pytest.raises(REFUSED):
        _work(url, "t-1", "D13")  # the unique item key is kept


def test_downgrade_is_refused_with_rows_and_restores_0056_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _member(url, "stf-1")
    _handoff(url, "D13", "D9")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0057"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM department_handoffs")
    command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    with pytest.raises(REFUSED):
        _grant(url, "stf-1", "co")
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0057"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
