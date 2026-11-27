"""Marketing step 2: migration 0055 on a temporary SQLite file and the disposable PostgreSQL. Contract dates, person
statuses, one pending grant per person, two different people, notices once; downgrade refused with rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0054_t_marketing_roles"
HEAD = "0055_t_agency_register"
TABLES = {"marketing_agencies", "agency_people", "agency_access_grants", "agency_access_reviews",
          "agency_access_notices"}


def _agency(url: str, aid: str = "ag-1", end: str = "2030-03-31") -> None:
    _exec(url, "INSERT INTO marketing_agencies (id, name, contract_start, contract_end, contact_name, created_by, "
               f"version, created_at, updated_at) VALUES ('{aid}', 'A', '2030-01-01', '{end}', 'C', 'stf', 1, {T}, {T})")


def _person(url: str, pid: str, status: str = "no_access") -> None:
    _exec(url, "INSERT INTO agency_people (id, agency_id, name, postiz_username, channels, from_date, to_date, status, "
               f"version, created_at, updated_at) VALUES ('{pid}', 'ag-1', 'P', 'u', '[\"x\"]', '2030-01-02', "
               f"'2030-01-31', '{status}', 1, {T}, {T})")


def _grant(url: str, state: str = "pending", decided_by: str = "NULL", decided_at: str = "NULL") -> None:
    _exec(url, "INSERT INTO agency_access_grants (person_id, channels, from_date, to_date, reason_code, state, "
               "proposed_by, proposed_at, decided_by, decided_at) VALUES ('ap-1', '[\"x\"]', '2030-01-02', "
               f"'2030-01-31', 'r', '{state}', 'stf-mk', {T}, {decided_by}, {decided_at})")


def _notice(url: str) -> None:
    _exec(url, "INSERT INTO agency_access_notices (subject, kind, due_on, recipients, created_at) VALUES "
               f"('ap-1', 'end_7d', '2030-01-24', 'DH(D8)', {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    with pytest.raises(REFUSED):
        _agency(url, "ag-bad", end="2029-12-01")  # the contract ends before it starts
    _agency(url)
    _person(url, "ap-1")
    with pytest.raises(REFUSED):
        _person(url, "ap-2", status="maybe")
    _grant(url)
    with pytest.raises(REFUSED):
        _grant(url)  # one pending grant per person
    with pytest.raises(REFUSED):
        _grant(url, state="approved", decided_by="'stf-mk'", decided_at=T)  # the proposer never decides
    with pytest.raises(REFUSED):
        _grant(url, state="approved")  # a decided grant has its time
    _grant(url, state="approved", decided_by="'stf-dh8'", decided_at=T)
    _notice(url)
    with pytest.raises(REFUSED):
        _notice(url)  # once per subject, kind and day


def test_downgrade_is_refused_with_rows_and_restores_0054_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _agency(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0055"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM marketing_agencies")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0055"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
