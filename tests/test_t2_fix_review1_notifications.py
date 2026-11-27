"""REVIEW_S1 H9: the trial-reminder "already sent?" check is answered by the database (one JSON-field match, at most one
row), not by loading every notification of the category for the recipient and filtering in Python."""

from datetime import timedelta
from typing import Any

from sqlalchemy import event

from app.db.session import Database
from app.notifications import journey
from app.notifications.models import NotificationCategory as C
from tests.test_t2_m6_journey import NOW, SUBJECT, _trial, database  # noqa: F401 - `database` is a fixture


def test_sent_matches_the_trial_end_in_sql(database: Database) -> None:  # noqa: F811
    with database.session_factory() as session, session.begin():
        session.add(_trial("sub-1", SUBJECT, NOW + timedelta(hours=10)))
    with database.session_factory() as session, session.begin():
        assert journey.trial_reminders(session, now=NOW, notice_hours=24) == [
            {"recipient": "w-1001", "category": "trial_ending"}]
    stamp = (NOW + timedelta(hours=10)).isoformat()
    other = (NOW + timedelta(hours=11)).isoformat()

    statements: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(database.engine, "before_cursor_execute", capture)
    try:
        with database.session_factory() as session:
            found = journey._sent(session, "w-1001", C.TRIAL_ENDING, stamp)
            other_end = journey._sent(session, "w-1001", C.TRIAL_ENDING, other)
            other_category = journey._sent(session, "w-1001", C.TRIAL_EXPIRED, stamp)
            other_worker = journey._sent(session, "w-2002", C.TRIAL_ENDING, stamp)
    finally:
        event.remove(database.engine, "before_cursor_execute", capture)
    assert (found, other_end, other_category, other_worker) == (True, False, False, False)
    selects = [s for s in statements if s.startswith("SELECT")]  # BEGIN comes from real_sqlite_transactions
    assert len(selects) == 4
    for sql in selects:
        assert "json_extract" in sql.lower() and "LIMIT" in sql  # the match is in SQL
        assert "notifications.body" not in sql  # only the id is read, never whole rows
