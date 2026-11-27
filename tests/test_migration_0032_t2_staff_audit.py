"""T2-M3: migration 0032 on a temporary SQLite file and T2's disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- `staff_audit_events` is append-only (UPDATE and DELETE refused on both, TRUNCATE on PostgreSQL).
- `department_head_proposals`: no proposal for oneself, no decision by the proposer or the person concerned, one
  open proposal per person and department, decided rows carry the decider.
- Downgrade without rows restores 0031; with rows it is refused and changes nothing; offline downgrade refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0031_t2_staff_departments"
HEAD = "0032_t2_staff_audit_heads"
REFUSED = (IntegrityError, DBAPIError)
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _event(url: str, kind: str = "staff.signed_in") -> None:
    _exec(url, "INSERT INTO staff_audit_events (kind, actor, actor_roles, subject, created_at) "
               f"VALUES ('{kind}', 'stf-1', 'sa', 'staff:stf-1', {T})")


def _staff(url: str) -> None:
    _exec(url, "INSERT INTO staff_members (id, entra_tenant_id, entra_object_id, display_name, active, created_at, "
               f"updated_at) VALUES ('stf-1', 'firebase:demo-x', 'u1', 'S1', TRUE, {T}, {T})")


def _proposal(url: str, *, staff: str = "stf-1", by: str = "stf-sa1", state: str = "pending",
              decided_by: str | None = None, department: str = "D3") -> None:
    decided = "NULL" if decided_by is None else f"'{decided_by}'"
    _exec(url, "INSERT INTO department_head_proposals (staff_id, department, action, state, reason_code, proposed_by, "
               f"proposed_at, decided_by) VALUES ('{staff}', '{department}', 'assign', '{state}', 'r', '{by}', {T}, "
               f"{decided})")


def test_the_audit_log_is_append_only(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _event(url)
    for sql in ("UPDATE staff_audit_events SET actor = 'someone-else'", "DELETE FROM staff_audit_events"):
        with pytest.raises(REFUSED, match="append-only"):
            _exec(url, sql)
    if url.startswith("postgresql"):
        with pytest.raises(REFUSED, match="append-only"):
            _exec(url, "TRUNCATE staff_audit_events")
    assert _scalar(url, "SELECT actor FROM staff_audit_events") == "stf-1"
    with pytest.raises(REFUSED):
        _event(url, kind="  ")


def test_proposal_rules_in_the_database(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _staff(url)
    _proposal(url)
    for bad in ({"by": "stf-1", "department": "D4"},  # own proposal
                {"department": "D3"},  # a second open proposal
                {"department": "D5"},
                {"department": "D4", "state": "approved", "decided_by": "stf-sa1"},  # decided by the proposer
                {"department": "D4", "state": "approved", "decided_by": "stf-1"},  # by the person concerned
                {"department": "D4", "state": "approved"},  # decided without a decider
                {"department": "D4", "decided_by": "stf-sa2"}):  # pending with a decider
        with pytest.raises(REFUSED):
            _proposal(url, **bad)  # type: ignore[arg-type]
    _proposal(url, department="D4", state="approved", decided_by="stf-sa2")
    _proposal(url, department="D4")  # a new open proposal after a decided one
    assert _scalar(url, "SELECT COUNT(*) FROM department_head_proposals") == 3


def test_downgrade_without_rows_restores_0031_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    tables = set(inspect(create_engine(url)).get_table_names())
    assert not {"staff_audit_events", "department_head_proposals"} & tables
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["event", "proposal"])
def test_downgrade_is_refused_with_rows_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    if data == "event":
        _event(url)
    else:
        _staff(url)
        _proposal(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0032"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0032"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
