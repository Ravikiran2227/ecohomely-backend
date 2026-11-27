"""Marketing step 1: migration 0054 on a temporary SQLite file and the disposable PostgreSQL. The `mk` role and the `D8`
department are accepted after the upgrade (and refused before it); other values stay refused; downgrade refused while
MK / D8 rows exist, and offline."""

import pytest
from alembic import command

import app.db.models  # noqa: F401
from app.staff.departments import ROLE_HOME_DEPARTMENT, combination_problem
from app.staff.models import Department, StaffRole
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0053_t_customer_subscriptions"
HEAD = "0054_t_marketing_roles"


def _member(url: str, sid: str) -> None:
    _exec(url, "INSERT INTO staff_members (id, entra_tenant_id, entra_object_id, display_name, active, created_at, "
               f"updated_at) VALUES ('{sid}', 't', 'oid-{sid}', '{sid}', TRUE, {T}, {T})")


def _grant(url: str, sid: str, role: str) -> None:
    _exec(url, "INSERT INTO staff_role_grants (id, staff_id, role, granted_by, created_at, updated_at) VALUES "
               f"('g-{sid}-{role}', '{sid}', '{role}', 'test', {T}, {T})")


def _assign(url: str, sid: str, department: str) -> None:
    _exec(url, "INSERT INTO staff_department_assignments (id, staff_id, department, is_head, granted_by, created_at, "
               f"updated_at) VALUES ('d-{sid}-{department}', '{sid}', '{department}', TRUE, 'test', {T}, {T})")


def _proposal(url: str, sid: str, department: str) -> None:
    _exec(url, "INSERT INTO department_head_proposals (staff_id, department, action, reason_code, state, proposed_by, "
               f"proposed_at) VALUES ('{sid}', '{department}', 'assign', 'new_head', 'pending', 'stf-sa', {T})")


def test_the_model_knows_mk_and_d8() -> None:
    assert StaffRole.MK.value == "mk" and Department.D8.value == "D8"
    assert ROLE_HOME_DEPARTMENT[StaffRole.MK] == Department.D8
    assert combination_problem(frozenset({StaffRole.MK, StaffRole.FA})) is not None  # P4 R2 forbidden pair
    assert combination_problem(frozenset({StaffRole.MK, StaffRole.DH})) is None


def test_mk_and_d8_are_accepted_only_after_the_upgrade(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _member(url, "stf-1")
    with pytest.raises(REFUSED):
        _grant(url, "stf-1", "mk")
    with pytest.raises(REFUSED):
        _assign(url, "stf-1", "D8")
    command.upgrade(config, HEAD)
    _grant(url, "stf-1", "mk")
    _grant(url, "stf-1", "io")  # the earlier roles still pass
    _assign(url, "stf-1", "D8")
    _member(url, "stf-2")
    _proposal(url, "stf-2", "D8")
    with pytest.raises(REFUSED):
        _grant(url, "stf-1", "sv")  # D5/D6 roles stay HOLD
    with pytest.raises(REFUSED):
        _assign(url, "stf-2", "D5")


def test_downgrade_is_refused_with_mk_or_d8_rows_and_restores_0053_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _member(url, "stf-1")
    _grant(url, "stf-1", "mk")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0054"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM staff_role_grants WHERE role = 'mk'")
    _grant(url, "stf-1", "io")
    command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    with pytest.raises(REFUSED):
        _grant(url, "stf-1", "mk")
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0054"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
