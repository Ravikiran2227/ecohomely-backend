"""S1-T5: migration 0046 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- New tables `reconciliation_runs`, `reconciliation_gaps`, `kpi_snapshots`; checks (scope, gap kind, an explained gap
  needs a reason and a time, KPI status).
- Downgrade without rows restores 0045; with any row it is refused, changing nothing; offline refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0045_t_tolet"
HEAD = "0046_t_reconciliation_kpis"
NEW_TABLES = {"reconciliation_runs", "reconciliation_gaps", "kpi_snapshots"}


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _run(url: str, *, scope: str = "all", generation: int = 1, seq: int = 1) -> None:
    _exec(url, "INSERT INTO reconciliation_runs (id, seq, business_date, scope, generation, status, source, "
               "provider_rows, ledger_rows, matched, gaps, created_by, created_at) VALUES "
               f"('rc-{seq}', {seq}, '2030-01-01', '{scope}', {generation}, 'completed', 'mock', 0, 0, 0, 0, 'x', {T})")


def _gap(url: str, *, kind: str = "missing_in_ledger", status: str = "open", reason: str = "NULL",
         at: str = "NULL") -> None:
    _exec(url, "INSERT INTO reconciliation_gaps (id, run_id, kind, scope, status, reason_code, explained_at, "
               f"created_at) VALUES ('gap-1', 'rc-1', '{kind}', 'tolet', '{status}', {reason}, {at}, {T})")


def _kpi(url: str, status: str = "ok") -> None:
    _exec(url, "INSERT INTO kpi_snapshots (kpi_code, department, period, period_start, period_end, unit, status, "
               f"definition_version, computed_at) VALUES ('d4.fill_rate', 'D4', 'day', {T}, {T}, 'ratio', "
               f"'{status}', 'v1', {T})")


def test_the_upgrade_adds_the_tables(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert NEW_TABLES <= _tables(url)
    columns = {c["name"] for t in NEW_TABLES for c in inspect(create_engine(url)).get_columns(t)}
    assert not {"phone", "phone_e164", "address", "email"} & columns


def test_the_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    with pytest.raises(REFUSED):
        _run(url, scope="refunds")
    with pytest.raises(REFUSED):
        _run(url, generation=0)
    _run(url)
    with pytest.raises(REFUSED):
        _run(url, seq=2)  # the same date, scope and generation
    with pytest.raises(REFUSED):
        _gap(url, kind="lost")
    with pytest.raises(REFUSED):
        _gap(url, status="explained")  # no reason, no time
    with pytest.raises(REFUSED):
        _gap(url, status="open", reason="'x'", at=T)  # open with an explanation
    _gap(url, status="explained", reason="'bank_delay'", at=T)
    with pytest.raises(REFUSED):
        _kpi(url, "estimated")
    _kpi(url)
    assert _scalar(url, "SELECT COUNT(*) FROM kpi_snapshots") == 1


def test_downgrade_without_rows_restores_0045_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert not NEW_TABLES & _tables(url)
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["run", "kpi"])
def test_downgrade_is_refused_with_rows_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _run(url) if data == "run" else _kpi(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0046"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert NEW_TABLES <= _tables(url)


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0046"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
