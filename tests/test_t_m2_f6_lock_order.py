"""T-M2, finding F6 (handover v1.23 10F): one lock order in the service-area status module - the PINCODE row first,
then the change row - so approve/confirm/reject/withdraw and propose/suspend on the same pincode can never wait on
each other in a cycle (a PostgreSQL deadlock).

PostgreSQL only (SQLite emits no FOR UPDATE). Each test runs in its own throw-away schema of the disposable database
(`ECOHOMELY_TEST_POSTGRES_URL`), created and dropped here; nothing else in that database is touched."""

import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.session import Database
from app.service_area import status as svc
from app.service_area.status_models import AreaStatus, Product
from app.service_area.table import load_service_area_table, seed_service_area_table
from tests.disposable_db import disposable_postgres_url

PG_URL = disposable_postgres_url()
pytestmark = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"
T0 = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
PIN = "530057"  # Regular live, Instant not_served in the test area list
TABLES = ["service_area_pincodes", "service_area_status_changes", "service_area_audit_events"]


class Locks:
    """The FOR UPDATE statements, in order, per operation."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def __call__(self, conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if "FOR UPDATE" in statement.upper():
            self.statements.append(statement)

    def tables(self) -> list[str]:
        found = []
        for statement in self.statements:
            head = statement.split("FOR UPDATE")[0]
            found.append("change" if "FROM service_area_status_changes" in head else
                         "pincode" if "FROM service_area_pincodes" in head else "other")
        return found


@pytest.fixture
def pg() -> Iterator[tuple[Database, Locks]]:
    assert PG_URL
    schema = f"t_f6_{uuid4().hex[:10]}"
    admin = create_engine(PG_URL)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    separator = "&" if "?" in PG_URL else "?"
    db = Database(f"{PG_URL}{separator}options={quote(f'-csearch_path={schema}')}")
    locks = Locks()
    try:
        Base.metadata.create_all(db.engine, tables=[Base.metadata.tables[t] for t in TABLES])
        with db.session_factory() as session, session.begin():
            seed_service_area_table(session, load_service_area_table(CSV), actor="seed-script", now=T0)
        event.listen(db.engine, "before_cursor_execute", locks)
        yield db, locks
    finally:
        db.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))  # only the schema created above
        admin.dispose()


def _in_tx(db: Database, locks: Locks, work: Callable[[Session], Any]) -> list[str]:
    locks.statements.clear()
    with db.session_factory() as session, session.begin():
        work(session)
    return locks.tables()


def _pincode_first(order: list[str]) -> bool:
    return "pincode" in order and ("change" not in order or order.index("pincode") < order.index("change"))


def test_the_schema_isolation_works(pg: tuple[Database, Locks]) -> None:
    db, _ = pg
    with db.engine.connect() as connection:
        assert connection.execute(text("SELECT current_schema()")).scalar().startswith("t_f6_")
        assert connection.execute(text("SELECT COUNT(*) FROM service_area_pincodes")).scalar() == 35


@pytest.mark.parametrize("decision", ["approve", "reject", "withdraw"])
def test_decisions_lock_the_pincode_before_the_change(pg: tuple[Database, Locks], decision: str) -> None:
    db, locks = pg
    ids: list[int] = []
    order = _in_tx(db, locks, lambda s: ids.append(svc.propose_change(
        s, PIN, Product.INSTANT, AreaStatus.PILOT, reason="demand", proposer="ops-a", now=T0).id))
    assert _pincode_first(order), order
    act = {
        "approve": lambda s: svc.approve_change(s, ids[0], approver="ops-b", now=T0),
        "reject": lambda s: svc.reject_change(s, ids[0], decider="ops-b", note="not yet", now=T0),
        "withdraw": lambda s: svc.withdraw_change(s, ids[0], actor="ops-a", now=T0),
    }[decision]
    order = _in_tx(db, locks, act)
    assert order[:2] == ["pincode", "change"], order  # F6: the change row only after the pincode row


def test_suspension_and_its_confirmation_lock_the_pincode_first(pg: tuple[Database, Locks]) -> None:
    db, locks = pg
    ids: list[int] = []
    _in_tx(db, locks, lambda s: ids.append(svc.propose_change(
        s, PIN, Product.REGULAR, AreaStatus.WAITLIST, reason="demand", proposer="ops-a", now=T0).id))
    order = _in_tx(db, locks, lambda s: ids.append(svc.emergency_suspend(
        s, PIN, Product.REGULAR, reason="safety", actor="ops-a", now=T0).id))  # supersedes the pending proposal
    assert _pincode_first(order), order
    order = _in_tx(db, locks, lambda s: svc.confirm_suspension(s, ids[1], confirmer="ops-b", now=T0))
    assert order[:2] == ["pincode", "change"], order


def test_an_unknown_change_takes_no_lock(pg: tuple[Database, Locks]) -> None:
    db, locks = pg
    with pytest.raises(Exception, match="not found"):
        _in_tx(db, locks, lambda s: svc.approve_change(s, 999_999, approver="ops-b", now=T0))
    assert "pincode" not in locks.tables()


def test_approve_and_suspend_on_one_pincode_in_parallel_never_deadlock(pg: tuple[Database, Locks]) -> None:
    """The F6 race: an approval of a pending proposal and an emergency suspension of the same pincode at once."""
    db, _ = pg
    for round_ in range(5):
        with db.session_factory() as session, session.begin():
            change_id = svc.propose_change(session, PIN, Product.REGULAR, AreaStatus.PILOT, reason="demand",
                                           proposer="ops-a", now=T0).id
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def run(work: Callable[[Session], Any]) -> None:
            try:
                with db.session_factory() as s, s.begin():
                    barrier.wait()
                    work(s)
            except BaseException as exc:  # noqa: BLE001 - collected and checked below
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(lambda s: svc.approve_change(s, change_id, approver="ops-b",
                                                                                    now=T0),)),
                   threading.Thread(target=run, args=(lambda s: svc.emergency_suspend(
                       s, PIN, Product.REGULAR, reason="safety", actor="ops-c", now=T0),))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert not any("deadlock" in str(e).lower() for e in errors), (round_, errors)
        # whichever went second saw the first one's result; afterwards bring the pincode back to Live for the next round
        with db.session_factory() as session, session.begin():
            row = svc._load_pincode(session, PIN, lock=True)
            open_change = svc._open_change(session, PIN, Product.REGULAR)
            if open_change is not None:
                svc.confirm_suspension(session, open_change.id, confirmer="ops-d", now=T0)
            row.regular_status = AreaStatus.LIVE.value
