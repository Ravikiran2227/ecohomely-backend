"""Phase 2.9A: migration 0023 makes the audit tables append-only in the
database itself (Phase 2.8E, R3).

- After the upgrade, an UPDATE or DELETE of any row of `job_events`,
  `evidence_access_log`, `incident_notes`, `incident_events` or
  `scope_change_events` is refused (PostgreSQL also refuses TRUNCATE) — by
  raw SQL and through the ORM alike — and nothing changes. INSERT works.
- The downgrade removes exactly the triggers, nothing else; re-upgrading
  restores them.
- Every flow the API offers still works with the triggers installed: the
  full recorded contract scenario (bookings, dispatch, the job lifecycle,
  evidence uploads and signed reads, incidents with notes and
  acknowledgement, scope changes and their decisions, quality reviews) runs
  unchanged on a database carrying them.

SQLite and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.session import Database
from app.evidence.models import EvidenceAccessLog
from app.incidents.models import Incident, IncidentEvent, IncidentNote
from app.jobs.events import JobEvent
from app.scope_changes.models import ScopeChange, ScopeChangeEvent
from tests.contract.scenario import firebase_api, run_scenario, scenario_api
from tests.disposable_db import assert_disposable
from tests.evidence_fakes import InMemoryEvidenceStorage
from tests.test_e2e_booking_lifecycle import Clock, _schema
from tests.test_evidence_migration import PG_URL, _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0022_scope_changes"
HEAD = "0023_append_only_audit"
T0 = datetime(2030, 1, 3, 5, 0, tzinfo=UTC)
# Table -> (model, a column an UPDATE would rewrite).
AUDIT_TABLES = {
    "job_events": (JobEvent, "event_type"),
    "evidence_access_log": (EvidenceAccessLog, "action"),
    "incident_notes": (IncidentNote, "body"),
    "incident_events": (IncidentEvent, "event_type"),
    "scope_change_events": (ScopeChangeEvent, "event_type"),
}


def _seed_audit_rows(engine: Engine) -> None:
    """One row in each audit table, written through the models (as the app does)."""
    _seed_job(engine)
    with Session(engine) as session, session.begin():
        session.add(JobEvent(job_id="job-1", event_type="requested", actor_type="system", to_status="requested",
                             created_at=T0))
        session.add(EvidenceAccessLog(job_id="job-1", action="upload_intent_issued", actor_type="worker",
                                      actor_id="w-1", created_at=T0))
        session.add(Incident(id="inc-1", worker_id="w-1", job_id="job-1", incident_type="other", severity="low",
                             status="reported", title="T", description="D", idempotency_key="key-00000001",
                             request_fingerprint="f", created_at=T0, updated_at=T0))
        session.add(ScopeChange(id="scc-1", worker_id="w-1", job_id="job-1", change_type="other", priority="low",
                                status="pending", title="T", description="D", original_scope="P",
                                requested_scope="R", idempotency_key="key-00000001", request_fingerprint="f",
                                created_at=T0, updated_at=T0))
        session.flush()
        session.add(IncidentNote(id="inn-1", incident_id="inc-1", author_type="worker", author_id="w-1", body="B",
                                 idempotency_key="key-00000002", request_fingerprint="f", created_at=T0))
        session.flush()
        session.add(IncidentEvent(incident_id="inc-1", event_type="note_added", actor_type="worker", actor_id="w-1",
                                  note_id="inn-1", created_at=T0))
        session.add(ScopeChangeEvent(scope_change_id="scc-1", event_type="requested", actor_type="worker",
                                     actor_id="w-1", created_at=T0))


def _snapshot(engine: Engine) -> dict[str, list[tuple[object, ...]]]:
    with engine.connect() as connection:
        return {table: [tuple(row) for row in connection.execute(text(f"SELECT * FROM {table} ORDER BY 1"))]
                for table in AUDIT_TABLES}


def _refused(engine: Engine, statement: str) -> None:
    with pytest.raises(IntegrityError, match="append-only"), engine.begin() as connection:
        connection.execute(text(statement))


def test_updates_and_deletes_of_audit_rows_are_refused_and_inserts_work(url: str) -> None:
    command.upgrade(_config(url), HEAD)
    engine = create_engine(url)
    _seed_audit_rows(engine)  # INSERT through the models: allowed
    before = _snapshot(engine)
    assert all(len(rows) == 1 for rows in before.values())

    for table, (_, column) in AUDIT_TABLES.items():
        _refused(engine, f"UPDATE {table} SET {column} = {column}")             # even a no-op rewrite
        _refused(engine, f"DELETE FROM {table}")
        if engine.dialect.name == "postgresql":
            _refused(engine, f"TRUNCATE {table} CASCADE")
    assert _snapshot(engine) == before

    # The ORM is refused the same way, and the transaction rolls back whole.
    for table, (model, column) in AUDIT_TABLES.items():
        with pytest.raises(IntegrityError, match="append-only"), Session(engine) as session, session.begin():
            row = session.scalars(select(model)).one()
            setattr(row, column, getattr(row, column) + "-x")
        with pytest.raises(IntegrityError, match="append-only"), Session(engine) as session, session.begin():
            session.delete(session.scalars(select(model)).one())
    assert _snapshot(engine) == before
    engine.dispose()


def test_the_downgrade_removes_only_the_triggers_and_the_upgrade_restores_them(url: str) -> None:
    config = _config(url)
    command.upgrade(config, HEAD)
    engine = create_engine(url)
    _seed_audit_rows(engine)
    tables = set(inspect(engine).get_table_names())

    command.downgrade(config, PREVIOUS)
    assert set(inspect(engine).get_table_names()) == tables
    with engine.begin() as connection:  # no longer protected: the triggers are gone
        connection.execute(text("UPDATE job_events SET actor_id = 'x'"))

    command.upgrade(config, HEAD)
    _refused(engine, "UPDATE job_events SET actor_id = 'y'")
    _refused(engine, "DELETE FROM scope_change_events")
    engine.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def migrated_scenario_db(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[tuple[Database, str]]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        database_url = PG_URL
    else:
        database_url = f"sqlite:///{tmp_path / 'scenario.db'}"
    database = Database(database_url)
    yield database, database_url
    assert_disposable(database.engine)
    Base.metadata.drop_all(database.engine)
    with database.engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
        if database.engine.dialect.name == "postgresql":
            connection.execute(text("DROP FUNCTION IF EXISTS ecohomely_refuse_audit_change()"))
    database.dispose()


def test_every_recorded_api_flow_works_with_the_triggers_installed(
        migrated_scenario_db: tuple[Database, str]) -> None:
    database, database_url = migrated_scenario_db
    _schema(database)  # the models' schema at 0022 (guarded: disposable only)
    config = _config(database_url)
    command.stamp(config, PREVIOUS)
    command.upgrade(config, HEAD)  # 0023 alone: the triggers

    clock, storage = Clock(), InMemoryEvidenceStorage()
    with scenario_api(database, clock, storage) as api, firebase_api(database) as fb_api:
        payloads = run_scenario(api, clock, fb_api, storage)
    assert payloads

    with database.session_factory() as session:
        counts = {table: session.scalar(select(func.count()).select_from(model))
                  for table, (model, _) in AUDIT_TABLES.items()}
    assert all(counts.values()), counts  # every audit table was written by the flows
    # ...and the triggers were in place all along: the rows written cannot be changed.
    for table, (_, column) in AUDIT_TABLES.items():
        _refused(database.engine, f"UPDATE {table} SET {column} = {column}")
        _refused(database.engine, f"DELETE FROM {table}")
