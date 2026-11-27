"""T-B1: migration 0027 on a temporary SQLite file and the disposable
PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only.

- Upgrade adds exactly the three service-area tables and changes nothing
  else; downgrade removes them (0026 intact); re-upgrade works.
- Downgrade with any row in any of the tables is refused and changes
  nothing; an offline downgrade is refused.
- Constraints hold (statuses, products, reasons, one open change, the
  two-person rule, the suspension deadline); the audit table is append-only."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0026_instant_cycle4"
HEAD = "0027_service_area_status"
REFUSED = (IntegrityError, DBAPIError)
TABLES = {"service_area_pincodes", "service_area_status_changes", "service_area_audit_events"}
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _pincode(url: str, pincode: str = "530001", regular: str = "live", instant: str = "pilot") -> None:
    _exec(url, "INSERT INTO service_area_pincodes (pincode, city_id, zone, regular_status, instant_status, "
               f"instant_promotion_blocked, created_at, updated_at) VALUES ('{pincode}', 'visakhapatnam', 'Central', "
               f"'{regular}', '{instant}', false, {T}, {T})")


def _change(url: str, *, pincode: str = "530001", product: str = "instant", kind: str = "status_change",
            state: str = "pending", reason: str = "r", decided_by: str = "NULL", confirm_by: str = "NULL",
            owner_ref: str = "NULL") -> None:
    by = decided_by if decided_by == "NULL" else f"'{decided_by}'"
    ref = owner_ref if owner_ref == "NULL" else f"'{owner_ref}'"
    _exec(url, "INSERT INTO service_area_status_changes (pincode, product, kind, state, from_status, to_status, reason, "
               "proposed_by, proposed_at, decided_by, confirm_by, owner_confirmation_ref) "
               f"VALUES ('{pincode}', '{product}', '{kind}', '{state}', 'pilot', 'live', '{reason}', 'ops-a', {T}, "
               f"{by}, {confirm_by}, {ref})")


def _audit(url: str) -> None:
    _exec(url, "INSERT INTO service_area_audit_events (event_type, pincode, product, actor_id, created_at) "
               f"VALUES ('proposed', '530001', 'instant', 'ops-a', {T})")


def test_upgrade_adds_only_the_service_area_tables_and_downgrade_removes_them(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    before = _tables(url)
    command.upgrade(config, HEAD)
    assert _tables(url) - before == TABLES and before <= _tables(url)
    command.downgrade(config, PREVIOUS)
    assert _tables(url) == before
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    command.upgrade(config, HEAD)  # re-upgrade
    assert TABLES <= _tables(url) and _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["pincode", "change", "audit"])
def test_downgrade_is_refused_with_data_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _pincode(url)
    if data == "change":
        _change(url)
    elif data == "audit":
        _audit(url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0027"):
        command.downgrade(config, PREVIOUS)
    assert TABLES <= _tables(url) and _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert _scalar(url, "SELECT COUNT(*) FROM service_area_pincodes") == 1


def test_audit_only_data_blocks_the_downgrade_too(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _audit(url)  # no pincode row: the audit trail alone must still block
    with pytest.raises(RuntimeError, match="1 row.s. in service_area_audit_events"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT COUNT(*) FROM service_area_audit_events") == 1


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0027"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)


def test_constraints(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _pincode(url)
    with pytest.raises(REFUSED):  # unknown Regular status
        _pincode(url, "530002", regular="open")
    with pytest.raises(REFUSED):  # unknown Instant status
        _pincode(url, "530003", instant="beta")
    with pytest.raises(REFUSED):  # a pincode is six characters
        _pincode(url, "5300")
    with pytest.raises(REFUSED):  # one row per pincode
        _pincode(url)
    with pytest.raises(REFUSED):  # unknown product
        _change(url, product="both")
    with pytest.raises(REFUSED):  # unknown kind
        _change(url, kind="override")
    with pytest.raises(REFUSED):  # unknown state
        _change(url, state="done")
    with pytest.raises(REFUSED):  # no automatic lapse state exists: a suspension is never restored by timeout
        _change(url, state="lapsed")
    with pytest.raises(REFUSED):  # lifting the Instant block needs the owner's recorded confirmation
        _change(url, kind="unblock_instant")
    with pytest.raises(REFUSED):
        _change(url, kind="unblock_instant", owner_ref="   ")
    with pytest.raises(REFUSED):  # a reason is required
        _change(url, reason="   ")
    with pytest.raises(REFUSED):  # the decider is never the proposer
        _change(url, state="approved", decided_by="ops-a")
    with pytest.raises(REFUSED):  # a suspension carries its deadline
        _change(url, kind="emergency_suspension", state="unconfirmed")
    if url.startswith("postgresql"):  # SQLite does not enforce foreign keys here
        with pytest.raises(REFUSED):  # the pincode must exist
            _change(url, pincode="999999")
    with pytest.raises(REFUSED):  # unknown audit event
        _exec(url, "INSERT INTO service_area_audit_events (event_type, pincode, actor_id, created_at) "
                   f"VALUES ('deleted', '530001', 'ops-a', {T})")
    with pytest.raises(REFUSED):  # the old automatic-lapse event no longer exists
        _exec(url, "INSERT INTO service_area_audit_events (event_type, pincode, actor_id, created_at) "
                   f"VALUES ('suspension_lapsed', '530001', 'system', {T})")
    _change(url, state="approved", decided_by="ops-b")
    _change(url, kind="emergency_suspension", state="unconfirmed", confirm_by=T)
    _change(url, product="regular", kind="unblock_instant", owner_ref="owner message 2026-11-20")
    assert _scalar(url, "SELECT COUNT(*) FROM service_area_status_changes") == 3


def test_one_open_change_per_pincode_and_product(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _pincode(url)
    _change(url)
    with pytest.raises(REFUSED):
        _change(url)  # a second pending one
    with pytest.raises(REFUSED):
        _change(url, kind="emergency_suspension", state="unconfirmed", confirm_by=T)  # open too
    _change(url, product="regular")                     # the other product is independent
    _change(url, state="rejected", decided_by="ops-b")  # closed changes never conflict
    _change(url, state="rejected", decided_by="ops-b")


def test_audit_table_is_append_only(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _audit(url)
    with pytest.raises(REFUSED):
        _exec(url, "DELETE FROM service_area_audit_events")
    with pytest.raises(REFUSED):
        _exec(url, f"UPDATE service_area_audit_events SET created_at = {T}")
    assert _scalar(url, "SELECT COUNT(*) FROM service_area_audit_events") == 1
    # The two workflow tables are mutable by design.
    _pincode(url)
    _change(url)
    _exec(url, "UPDATE service_area_status_changes SET state = 'withdrawn'")
    _exec(url, "UPDATE service_area_pincodes SET regular_status = 'pilot'")
