"""Console list: migration 0049 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).
`review_moderation` (state visible/hidden, FK to job_ratings); downgrade refused with rows and offline."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

import app.db.models  # noqa: F401
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture
from tests.test_migration_0036_t2_earnings_payouts import REFUSED, T, _exec, _scalar

PREVIOUS = "0048_t_regular_read_model"
HEAD = "0049_t_review_moderation"


def _row(url: str, state: str = "hidden", rating: str = "rt-none") -> None:
    _exec(url, "INSERT INTO review_moderation (rating_id, state, reason_code, actor, changed_at) VALUES "
               f"('{rating}', '{state}', 'abusive', 'stf-1', {T})")


def test_the_upgrade_adds_the_table(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    assert "review_moderation" in set(inspect(create_engine(url)).get_table_names())
    with pytest.raises(REFUSED):
        _row(url, state="deleted")


def test_downgrade_without_rows_restores_0048(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert "review_moderation" not in set(inspect(create_engine(url)).get_table_names())
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0049"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)