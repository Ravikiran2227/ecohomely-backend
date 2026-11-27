"""T-M1a: migration 0028 on a temporary SQLite file and the disposable PostgreSQL
(`ECOHOMELY_TEST_POSTGRES_URL`) only.

- Upgrade adds the waitlist and idempotency tables and the new columns; downgrade removes them (0027 intact,
  the old two-role CHECK restored); re-upgrade works.
- Downgrade with any new data is refused and changes nothing; an offline downgrade is refused.
- The staff role CHECK accepts the 15 P4 roles; the new constraints hold."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0027_service_area_status"
HEAD = "0028_service_area_routes"
REFUSED = (IntegrityError, DBAPIError)
NEW_TABLES = {"service_area_waitlist", "idempotency_records"}
T = "'2030-01-03 05:00:00+00'"
P4_ROLES = ("cs", "cm", "pm", "bo", "io", "qr", "vo", "tr", "fo", "fa", "dh", "pa", "sa", "au", "oc")


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _columns(url: str, table: str) -> set[str]:
    return {c["name"] for c in inspect(create_engine(url)).get_columns(table)}


def _pincode(url: str, pincode: str = "530001") -> None:
    cols = "pincode, city_id, zone, regular_status, instant_status, instant_promotion_blocked, created_at, updated_at"
    _exec(url, f"INSERT INTO service_area_pincodes ({cols}) VALUES ('{pincode}', 'visakhapatnam', 'Central', 'live', "
               f"'pilot', false, {T}, {T})")


def _customer(url: str) -> None:
    _exec(url, f"INSERT INTO customers (id, name, active, created_at, updated_at) VALUES ('c-1', 'C', true, {T}, {T})")


def _staff(url: str, role: str, n: int = 1) -> None:
    _exec(url, "INSERT INTO staff_members (id, entra_tenant_id, entra_object_id, display_name, active, created_at, "
               f"updated_at) VALUES ('s-{n}', 't', 'o-{n}', 'S', true, {T}, {T})")
    _exec(url, "INSERT INTO staff_role_grants (id, staff_id, role, granted_by, created_at, updated_at) "
               f"VALUES ('g-{n}', 's-{n}', '{role}', 'admin', {T}, {T})")


def test_upgrade_adds_the_new_schema_and_downgrade_removes_it(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    before_tables = _tables(url)
    _staff(url, "operations")  # a legacy grant survives both directions
    command.upgrade(config, HEAD)
    assert _tables(url) - before_tables == NEW_TABLES
    assert {"area_names", "pilot_daily_cap"} <= _columns(url, "service_area_pincodes")
    assert "daily_cap" in _columns(url, "service_area_status_changes") and "service_pincode" in _columns(url, "jobs")
    command.downgrade(config, PREVIOUS)
    assert _tables(url) == before_tables and "service_pincode" not in _columns(url, "jobs")
    assert not {"area_names", "pilot_daily_cap"} & _columns(url, "service_area_pincodes")
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    assert _scalar(url, "SELECT COUNT(*) FROM staff_role_grants") == 1
    with pytest.raises(REFUSED):  # the two-role CHECK is back
        _staff(url, "dh", n=2)
    command.upgrade(config, HEAD)  # re-upgrade
    assert NEW_TABLES <= _tables(url) and _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["waitlist", "idempotency", "job_pincode", "cap", "area_names", "p4_role"])
def test_downgrade_is_refused_with_new_data_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    if data == "waitlist":
        _pincode(url)
        _customer(url)
        _exec(url, "INSERT INTO service_area_waitlist (pincode, product, customer_id, consent_channel, "
                   f"consent_purpose, consent_text_version, created_at) VALUES ('530001', 'instant', 'c-1', 'sms', "
                   f"'launch', 'v1', {T})")
    elif data == "idempotency":
        _exec(url, "INSERT INTO idempotency_records (scope, actor, key, fingerprint, status_code, response, "
                   f"created_at) VALUES ('s', 'a', 'k', 'f', 201, '{{}}', {T})")
    elif data == "job_pincode":
        _seed_job(create_engine(url))
        _exec(url, "UPDATE jobs SET service_pincode = '530001'")
    elif data == "cap":
        _pincode(url)
        _exec(url, "UPDATE service_area_pincodes SET pilot_daily_cap = 5")
    elif data == "area_names":
        _pincode(url)
        _exec(url, "UPDATE service_area_pincodes SET area_names = '[\"Allipuram\"]'")
    else:
        _staff(url, "dh")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0028"):
        command.downgrade(config, PREVIOUS)
    assert NEW_TABLES <= _tables(url) and _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0028"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)


def test_staff_role_check_accepts_the_p4_roles_and_refuses_others(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    for n, role in enumerate(("operations", "quality_reviewer", *P4_ROLES), start=1):
        _staff(url, role, n=n)
    assert _scalar(url, "SELECT COUNT(*) FROM staff_role_grants") == 17
    with pytest.raises(REFUSED):
        _staff(url, "superuser", n=99)


def test_constraints(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _pincode(url)
    _customer(url)
    with pytest.raises(REFUSED):  # a cap is positive
        _exec(url, "UPDATE service_area_pincodes SET pilot_daily_cap = 0")
    waitlist = ("INSERT INTO service_area_waitlist (pincode, product, customer_id, consent_channel, consent_purpose, "
                "consent_text_version, created_at) VALUES ('530001', '{p}', 'c-1', 'sms', 'launch', 'v1', " + T + ")")
    _exec(url, waitlist.format(p="instant"))
    with pytest.raises(REFUSED):  # one entry per customer, pincode and product
        _exec(url, waitlist.format(p="instant"))
    with pytest.raises(REFUSED):  # unknown product
        _exec(url, waitlist.format(p="both"))
    _exec(url, waitlist.format(p="regular"))
    record = ("INSERT INTO idempotency_records (scope, actor, key, fingerprint, status_code, response, created_at) "
              "VALUES ('s', 'a', 'k', 'f', 201, '{}', " + T + ")")
    _exec(url, record)
    with pytest.raises(REFUSED):  # one record per scope, actor and key
        _exec(url, record)
    if url.startswith("postgresql"):  # SQLite does not enforce foreign keys here
        with pytest.raises(REFUSED):
            _exec(url, waitlist.format(p="instant").replace("'530001'", "'999999'"))
