"""REVIEW_S1 A1(b): the G2 no-partner auto-cancel tests on real PostgreSQL (the GROUP BY / MAX subquery, the ordering and
the limit as the production database runs them).

The G2 tests of `tests/test_t_m1b_payments_split.py` are collected here a second time with `seeded_database` replaced by
a throw-away schema of the disposable test database (`ECOHOMELY_TEST_POSTGRES_URL`), created and dropped per test;
nothing else in that database is touched. The SQLite-only transaction hook of the SQLite modules is not used here
(PostgreSQL has real transactions)."""

from collections.abc import Iterator
from datetime import UTC, datetime
from urllib.parse import quote
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.session import Database
from app.dev.seed import seed
from tests.disposable_db import disposable_postgres_url
from tests.test_instant_batch_a import _customers, clock, on  # noqa: F401 - fixtures used by the collected tests
from tests.test_t_m1b_payments_split import (  # noqa: F401 - collected again here, on PostgreSQL
    test_an_offered_booking_is_cancelled_and_its_offer_withdrawn,
    test_an_unassigned_booking_is_cancelled_and_fully_refunded_after_15_minutes,
    test_g2_a_job_with_several_dispatch_starts_appears_once,
    test_g2_a_redispatched_job_gets_a_fresh_window,
    test_g2_a_second_dispatch_ready_event_also_restarts_the_window,
    test_g2_no_cancel_while_an_active_assignment_exists,
    test_g2_the_sql_itself_lists_each_due_job_once,
    test_g2_one_run_with_limit_two_cancels_both_due_jobs,
    test_the_window_is_measured_from_the_first_dispatch_not_from_a_reopening,
)

PG_URL = disposable_postgres_url()
pytestmark = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")


@pytest.fixture
def seeded_database() -> Iterator[Database]:
    """The full schema and the dev seed rows in a fresh schema of the disposable PostgreSQL (dropped afterwards)."""
    assert PG_URL
    schema = f"t_g2_{uuid4().hex[:10]}"
    admin = create_engine(PG_URL)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    db = Database(f"{PG_URL}?options={quote(f'-csearch_path={schema}')}")
    try:
        Base.metadata.create_all(db.engine)
        with db.session_factory() as session, session.begin():
            seed(session, now=datetime.now(UTC))
        yield db
    finally:
        db.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))  # only the schema created above
        admin.dispose()


def test_this_module_really_runs_on_postgresql(seeded_database: Database) -> None:
    assert seeded_database.engine.dialect.name == "postgresql"
