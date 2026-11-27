"""T2-M1: migration 0030 on a temporary SQLite file and T2's disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- Upgrade creates `consent_records`, copies every existing waitlist consent into it (oldest first), and widens the
  notification checks (channel, recipient types, categories, `suppressed`); the old checks still refuse junk.
- PostgreSQL: the ledger is append-only (UPDATE refused by a trigger); DELETE stays possible (future erasure).
- Downgrade without new data restores the old schema; with new data it is refused and changes nothing; re-upgrade
  works; offline downgrade is refused. The schema at head matches the models (no drift)."""

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

import app.db.models  # noqa: F401
from app.db.base import Base
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0029_payment_kinds_and_split"
HEAD = "0030_t2_consent_ledger"
REFUSED = (IntegrityError, DBAPIError)
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _rows(url: str, sql: str) -> list[tuple[object, ...]]:
    with create_engine(url).connect() as connection:
        return [tuple(r) for r in connection.execute(text(sql))]


def _waitlist(url: str) -> None:
    _exec(url, "INSERT INTO customers (id, name, active) VALUES ('cust-1', 'C1', TRUE), ('cust-2', 'C2', TRUE)")
    _exec(url, "INSERT INTO service_area_pincodes (pincode, city_id, zone, regular_status, instant_status, "
               "instant_promotion_blocked, area_names, created_at, updated_at) VALUES ('530057', 'vizag', 'North', "
               f"'not_served', 'not_served', FALSE, '[]', {T}, {T})")
    _exec(url, "INSERT INTO service_area_waitlist (pincode, product, customer_id, consent_channel, consent_purpose, "
               f"consent_text_version, created_at) VALUES ('530057', 'instant', 'cust-1', ' SMS ', "
               f"'Service_Availability', 'wl-consent-v1', {T}), ('530057', 'regular', 'cust-2', 'push', "
               f"'service_availability', 'v2', {T})")


def _notification(url: str, n: int, extra_cols: str = "", extra_vals: str = "", category: str = "booking_update",
                  recipient: str = "customer", status: str = "pending") -> None:
    _exec(url, "INSERT INTO notifications (id, recipient_type, recipient_id, category, title, body, delivery_status, "
               f"delivery_attempts, created_at, updated_at{extra_cols}) VALUES ('n-{n}', '{recipient}', 'cust-1', "
               f"'{category}', 't', 'b', '{status}', 0, {T}, {T}{extra_vals})")


def test_upgrade_backfills_the_waitlist_consent_and_widens_notifications(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _waitlist(url)
    _notification(url, 1)
    with pytest.raises(REFUSED):  # before: no such category
        _notification(url, 2, category="area_opened")
    command.upgrade(config, HEAD)
    backfill = _rows(url, "SELECT subject_type, subject_id, channel, purpose, opt_in, text_version, source, "
                          "source_ref, recorded_by FROM consent_records ORDER BY id")
    ids = [r[0] for r in _rows(url, "SELECT id FROM service_area_waitlist ORDER BY id")]
    assert [r[:4] for r in backfill] == [("customer", "cust-1", "sms", "service_availability"),
                                         ("customer", "cust-2", "push", "service_availability")]
    assert [bool(r[4]) for r in backfill] == [True, True]
    assert [r[5:] for r in backfill] == [("wl-consent-v1", "backfill", f"waitlist:{ids[0]}", "customer:cust-1"),
                                         ("v2", "backfill", f"waitlist:{ids[1]}", "customer:cust-2")]
    assert _scalar(url, "SELECT channel FROM notifications WHERE id = 'n-1'") == "push"
    _notification(url, 3, category="area_opened", status="suppressed")
    _notification(url, 4, ", channel, recipient_last4", ", 'sms', '5678'", category="sos_alert", recipient="staff")
    _notification(url, 5, category="sos_emergency_contact", recipient="contact")
    for bad in ({"category": "weird"}, {"recipient": "anyone"}, {"status": "lost"}):
        with pytest.raises(REFUSED):
            _notification(url, 9, **bad)  # type: ignore[arg-type]
    with pytest.raises(REFUSED):
        _notification(url, 10, ", channel", ", 'pigeon'")
    with pytest.raises(REFUSED):
        _exec(url, "INSERT INTO consent_records (subject_type, subject_id, channel, purpose, opt_in, text_version, "
                   f"source, recorded_by, recorded_at) VALUES ('robot', 'x', 'sms', 'p', TRUE, 'v', 'app', 'x', {T})")
    with pytest.raises(REFUSED):
        _exec(url, "INSERT INTO consent_records (subject_type, subject_id, channel, purpose, opt_in, text_version, "
                   f"source, recorded_by, recorded_at) VALUES ('customer', 'x', 'sms', 'p', TRUE, 'v', 'rumour', 'x', {T})")


def test_the_ledger_is_append_only_on_postgresql(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _exec(url, "INSERT INTO consent_records (subject_type, subject_id, channel, purpose, opt_in, text_version, "
               f"source, recorded_by, recorded_at) VALUES ('customer', 'cust-1', 'sms', 'marketing', TRUE, 'v1', 'app', "
               f"'customer:cust-1', {T})")
    if url.startswith("postgresql"):
        with pytest.raises(DBAPIError, match="append-only"):
            _exec(url, "UPDATE consent_records SET opt_in = FALSE")
        assert _scalar(url, "SELECT opt_in FROM consent_records") is True
    _exec(url, "DELETE FROM consent_records")  # erasure stays possible
    assert _scalar(url, "SELECT COUNT(*) FROM consent_records") == 0


def test_head_matches_the_models(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), "head")  # later revisions (0031 ...) add models too
    with create_engine(url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_downgrade_restores_the_old_schema(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _waitlist(url)  # rows inserted at head are not backfill copies: copy them as a backfill would be
    _exec(url, "INSERT INTO consent_records (subject_type, subject_id, channel, purpose, opt_in, text_version, "
               f"source, recorded_by, recorded_at) VALUES ('customer', 'cust-1', 'sms', 'service_availability', TRUE, "
               f"'v1', 'backfill', 'customer:cust-1', {T})")
    _notification(url, 1)
    command.downgrade(config, PREVIOUS)
    tables = set(inspect(create_engine(url)).get_table_names())
    columns = {c["name"] for c in inspect(create_engine(url)).get_columns("notifications")}
    assert "consent_records" not in tables and not {"channel", "recipient_last4"} & columns
    assert _scalar(url, "SELECT COUNT(*) FROM notifications") == 1
    assert _scalar(url, "SELECT COUNT(*) FROM service_area_waitlist") == 2
    with pytest.raises(REFUSED):  # the old category check is back
        _notification(url, 2, category="area_opened")
    command.upgrade(config, HEAD)  # re-upgrade: the waitlist consent is copied again
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert _scalar(url, "SELECT COUNT(*) FROM consent_records WHERE source = 'backfill'") == 2


@pytest.mark.parametrize("data", ["app_consent", "sms_row", "new_category"])
def test_downgrade_is_refused_with_new_data_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    if data == "app_consent":
        _exec(url, "INSERT INTO consent_records (subject_type, subject_id, channel, purpose, opt_in, text_version, "
                   f"source, recorded_by, recorded_at) VALUES ('customer', 'c', 'push', 'marketing', TRUE, 'v1', 'app', "
                   f"'customer:c', {T})")
    elif data == "sms_row":
        _notification(url, 1, ", channel, recipient_last4", ", 'sms', '5678'", category="sos_alert", recipient="staff")
    else:
        _notification(url, 1, category="payment_received")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0030"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert "consent_records" in set(inspect(create_engine(url)).get_table_names())


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0030"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
