"""REVIEW_S1 fix request: migration 0043 on a temporary SQLite file and T2's disposable PostgreSQL
(`ECOHOMELY_TEST_POSTGRES_URL`).

- `payout_line_entries`: backfilled for every entry of a closed week; append-only (UPDATE and DELETE refused, TRUNCATE
  on PostgreSQL); one link per entry. The upgrade STOPS, changing nothing, when a closed week's entries do not add up to
  their payout line (H1: which entries were paid cannot be told apart).
- `contact_reveal_grants`: party, reason and expiry checks.
- `sos_alerts.open_too_long_alerted_at` exists.
- Downgrade without rows restores 0042; with a grant, a link or a long-open mark it is refused; offline refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _entry, _exec, _line, _scalar, _week, _worker_and_job

PREVIOUS = "0042_t_scheduled_bookings"
HEAD = "0043_t2_review1_fixes"
NEW_TABLES = {"payout_line_entries", "contact_reveal_grants"}
LATER = "'2030-01-08 07:00:00+00'"


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _closed_week_with_a_line(url: str, *, earned: int = 25000) -> None:
    _worker_and_job(url)
    _entry(url)
    _week(url)
    _line(url, earned=earned, amount=0, forward=earned, state="carried")


def _grant(url: str, *, party: str = "customer", reason: str = "safety_call", expires: str = LATER) -> None:
    _exec(url, "INSERT INTO contact_reveal_grants (job_id, party, actor, reason_code, granted_at, expires_at) "
               f"VALUES ('job-1', '{party}', 'stf-cs1', '{reason}', {T}, {expires})")


def test_the_backfill_links_every_entry_of_a_closed_week(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _closed_week_with_a_line(url)
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT COUNT(*) FROM payout_line_entries") == 1
    assert _scalar(url, "SELECT late FROM payout_line_entries") in (False, 0)
    for sql in ("UPDATE payout_line_entries SET late = TRUE", "DELETE FROM payout_line_entries"):
        with pytest.raises(REFUSED, match="append-only"):
            _exec(url, sql)
    if url.startswith("postgresql"):
        with pytest.raises(REFUSED, match="append-only"):
            _exec(url, "TRUNCATE payout_line_entries")
    with pytest.raises(REFUSED):  # one link per entry
        _exec(url, "INSERT INTO payout_line_entries (entry_id, line_id, late) "
                   "SELECT entry_id, line_id, FALSE FROM payout_line_entries")


def test_the_upgrade_stops_when_a_closed_week_does_not_add_up(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _closed_week_with_a_line(url, earned=20000)  # the entry is 25000: one entry was never counted
    with pytest.raises(RuntimeError, match="Refusing to upgrade to 0043"):
        command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    assert not NEW_TABLES & _tables(url)


def test_reveal_grant_checks_and_the_sos_column(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _worker_and_job(url)
    for bad in ({"party": "anyone"}, {"reason": " "}, {"expires": "'2030-01-08 04:00:00+00'"}):
        with pytest.raises(REFUSED):
            _grant(url, **bad)  # type: ignore[arg-type]
    _grant(url)
    _grant(url, expires=T)  # an SOS closed at the moment of the grant ends it at once
    assert _scalar(url, "SELECT COUNT(*) FROM contact_reveal_grants") == 2
    columns = {c["name"] for c in inspect(create_engine(url)).get_columns("sos_alerts")}
    assert "open_too_long_alerted_at" in columns and not {"phone", "phone_e164"} & {
        c["name"] for c in inspect(create_engine(url)).get_columns("contact_reveal_grants")}


def test_downgrade_without_rows_restores_0042_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert not NEW_TABLES & _tables(url)
    assert "open_too_long_alerted_at" not in {c["name"] for c in inspect(create_engine(url)).get_columns("sos_alerts")}
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


@pytest.mark.parametrize("data", ["grant", "link"])
def test_downgrade_is_refused_with_rows_and_changes_nothing(url: str, data: str) -> None:  # noqa: F811
    config = _config(url)
    if data == "grant":
        command.upgrade(config, HEAD)
        _worker_and_job(url)
        _grant(url)
    else:
        command.upgrade(config, PREVIOUS)
        _closed_week_with_a_line(url)
        command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0043"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0043"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
