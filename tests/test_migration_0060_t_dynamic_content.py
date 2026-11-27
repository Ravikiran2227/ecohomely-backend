"""Handover v1.32 10P item 4: migration 0060 on a temporary SQLite file and the disposable PostgreSQL. Never published
without a reviewer, never reviewed by the author or the submitter; downgrade refused with rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0059_t_d14_chat_oversight"
HEAD = "0060_t_dynamic_content"
TABLES = {"content_items", "content_counters"}
LATER = "'2030-01-09 05:00:00+00'"


def _item(url: str, cid: str, *, status: str = "draft", reviewed: str = "NULL", submitted: str = "NULL",
          end: str = LATER) -> None:
    _exec(url, "INSERT INTO content_items (id, content_type, slot, title, start_at, end_at, priority, status, "
               "created_by, submitted_by, reviewed_by, version, created_at, updated_at) VALUES "
               f"('{cid}', 'banner', 'customer_home_hero', 't', {T}, {end}, 50, '{status}', 'stf-a', {submitted}, "
               f"{reviewed}, 1, {T}, {T})")


def test_the_upgrade_adds_the_tables_and_checks(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert TABLES <= set(inspect(create_engine(url)).get_table_names())
    _item(url, "ci-1")
    for bad in ({"status": "published"}, {"status": "published", "reviewed": "'stf-a'"},
                {"status": "published", "reviewed": "'stf-b'", "submitted": "'stf-b'"}, {"end": T},
                {"status": "live"}):
        with pytest.raises(REFUSED):
            _item(url, "ci-bad", **bad)
    _item(url, "ci-2", status="published", reviewed="'stf-c'", submitted="'stf-b'")
    _exec(url, "INSERT INTO content_counters (item_id, day, impressions, clicks) VALUES ('ci-2', '2030-01-08', 1, 0)")
    with pytest.raises(REFUSED):
        _exec(url, "INSERT INTO content_counters (item_id, day, impressions, clicks) VALUES ('ci-2', '2030-01-08', 1, 0)")


def test_downgrade_is_refused_with_rows_and_restores_0059_without(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _item(url, "ci-1")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0060"):
        command.downgrade(config, PREVIOUS)
    _exec(url, "DELETE FROM content_items")
    command.downgrade(config, PREVIOUS)
    assert not TABLES & set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0060"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
