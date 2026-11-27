"""S1-T6: migration 0047 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- New tables `reveal_grants`, `staff_saved_views`, `staff_presence`, `system_incident_acks` (no contact columns);
  the status-change kind `reblock_instant` is accepted after the upgrade and refused before it.
- Downgrade without rows restores 0046; with any row (or a re-block change) it is refused; offline refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0046_t_reconciliation_kpis"
HEAD = "0047_t_reveals_staff_tools"
NEW_TABLES = {"reveal_grants", "staff_saved_views", "staff_presence", "system_incident_acks"}


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _reblock(url: str) -> None:
    _exec(url, "INSERT INTO service_area_pincodes (pincode, city_id, zone, regular_status, instant_status, "
               "instant_promotion_blocked, area_names, created_at, updated_at) VALUES "
               f"('530099', 'vsp', 'z', 'not_served', 'not_served', false, '[]', {T}, {T})")
    _exec(url, "INSERT INTO service_area_status_changes (pincode, product, kind, state, from_status, to_status, "
               f"reason, proposed_by, proposed_at) VALUES ('530099', 'instant', 'reblock_instant', 'pending', "
               f"'not_served', 'not_served', 'r', 'stf-1', {T})")


def _grant(url: str, party: str = "partner", hours: str = T) -> None:
    _exec(url, "INSERT INTO reveal_grants (party, subject_id, context_kind, context_ref, actor, reason_code, "
               f"granted_at, expires_at) VALUES ('{party}', 'w-1', 'job', 'j-1', 'stf-1', 'safety_check', {T}, "
               f"{hours})")


def test_the_upgrade_adds_the_tables_and_the_kind(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), PREVIOUS)
    with pytest.raises(REFUSED):
        _reblock(url)
    command.downgrade(_config(url), PREVIOUS)  # nothing was written
    command.upgrade(_config(url), HEAD)
    assert NEW_TABLES <= _tables(url)
    columns = {c["name"] for t in NEW_TABLES for c in inspect(create_engine(url)).get_columns(t)}
    assert not {"phone", "phone_e164", "address", "email"} & columns
    _exec(url, "DELETE FROM service_area_status_changes")
    _exec(url, "DELETE FROM service_area_pincodes WHERE pincode = '530099'")
    _reblock(url)
    with pytest.raises(REFUSED):
        _grant(url, party="staff")
    with pytest.raises(REFUSED):
        _grant(url, hours=T)  # expires_at must be after granted_at


def test_downgrade_without_rows_restores_0046_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert not NEW_TABLES & _tables(url)
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["reblock", "view"])
def test_downgrade_is_refused_with_rows_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    if data == "reblock":
        _reblock(url)
    else:
        _exec(url, "INSERT INTO staff_saved_views (staff_id, screen, name, name_key, filters, created_at) VALUES "
                   f"('stf-1', 'jobs', 'A', 'a', '{{}}', {T})")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0047"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert NEW_TABLES <= _tables(url)


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0047"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
