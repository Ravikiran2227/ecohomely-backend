from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.db.models  # noqa: F401
from app.db.base import Base
from app.jobs.enums import JobPriority, JobStatus
from app.jobs.completion_models import CustomerConfirmation, QualityReview
from app.jobs.models import Job
from app.workers.models import Worker

BACKEND_ROOT = Path(__file__).resolve().parents[1]

# The Worker App's JobStatus enum, in order, snake_cased. If the app adds a
# status, this test (and the app's mapping test) must be updated together.
FLUTTER_JOB_STATUSES = [
    "payment_pending",  # Instant Cycle 2
    "requested", "validated", "ready_for_dispatch", "offered", "assigned",
    "accepted", "en_route", "arrived", "scope_confirmed", "in_progress",
    "checklist_completed", "evidence_submitted", "customer_confirmation",
    "quality_review", "re_clean_required", "quality_passed", "completed",
    "cancelled", "no_show",  # Instant Cycle 2
]


def _config(url: str) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    config.attributes["configure_logger"] = False
    return config


@pytest.fixture
def sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'migrate.db'}"


def test_enums_match_the_worker_app_one_to_one() -> None:
    assert [s.value for s in JobStatus] == FLUTTER_JOB_STATUSES
    assert [p.value for p in JobPriority] == ["low", "normal", "high", "urgent"]


def test_upgrade_creates_tables_index_and_foreign_key(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    inspector = inspect(create_engine(sqlite_url))

    assert set(inspector.get_table_names()) == {
        "instant_settings",
        "alembic_version", "workers", "jobs", "job_offers", "job_checklist_items", "job_evidence",
        "customer_confirmations", "quality_reviews", "quality_issues", "job_events", "worker_availability", "worker_capacity", "worker_skills", "worker_qualifications",
        "worker_training_assignments", "training_assessments", "service_territories", "worker_service_territories",
        "worker_schedule_entries", "worker_schedule_exceptions", "worker_schedule_exception_blocks",
        "customers",  # Module 54
        "staff_members", "staff_role_grants",  # Phase 2
        "evidence_uploads", "evidence_access_log", "evidence_legal_holds",  # Phase 2.5B
        "maintenance_locks",  # Phase 2.6
        "maintenance_cursors",  # Phase 2.7.1
        "incidents", "incident_notes", "incident_events",  # Phase 2.8C
        "scope_changes", "scope_change_events",  # Phase 2.8D
        "payments", "payment_attempts", "refunds", "payment_webhook_events",  # Instant Cycle 2 (0024)
        "job_otps", "device_tokens", "notifications", "extra_work_items", "extra_work_events",  # Instant Cycle 3
        "dispatch_attempts", "worker_applications", "worker_kyc_documents", "worker_application_events",  # (0025)
        "notification_deliveries", "worker_status_events", "alert_acknowledgements",  # Instant Cycle 4
        "alert_escalations", "scheduler_heartbeats",  # (0026)
            "service_area_pincodes", "service_area_status_changes", "service_area_audit_events",  # T-B1 (0027)
            "service_area_waitlist", "idempotency_records",  # T-M1a (0028)
            "consent_records",  # T2-M1 (0030)
            "staff_department_assignments",  # T2-M2 (0031)
            "staff_audit_events", "department_head_proposals",  # T2-M3 (0032)
            "kyc_uploads", "worker_gate_decisions", "worker_subscriptions", "worker_service_pincodes",  # T-M2b (0035)
            "earning_entries", "payout_holds", "payout_week_closures", "payout_batches", "payout_lines",  # T2-M4 (0036)
            "sos_alerts", "sos_notes",  # T2-M5 (0037)
            "job_location_points", "job_share_links", "job_share_views",  # T-M2b (0038)
            "job_ratings", "refund_requests",  # T-M3 (0039)
            "support_tickets", "ticket_messages",  # T-I (0040)
        "job_messages", "job_tips", "partner_bank_accounts", "partner_withdrawals",  # job room (0065) and wallet (0066)
        "consent_erasure_requests", "payout_hold_proposals",  # T2 G4 / 10I (0041)
        "payout_line_entries", "contact_reveal_grants",  # T2 REVIEW_S1 H1 / H5 (0043)
        "worker_teams", "worker_team_members", "worker_team_invites", "subscription_orders",  # T S1-T3 (0044)
        "tolet_orders", "tolet_listing_states", "tolet_review_items", "tolet_events",  # T S1-T4 (0045)
        "reconciliation_runs", "reconciliation_gaps", "kpi_snapshots",  # T S1-T5 (0046)
        "reveal_grants", "staff_saved_views", "staff_presence", "system_incident_acks",  # T S1-T6 (0047)
        "regular_rm_bookings", "regular_rm_events",  # T ANL-RM-001 (0048)
        "review_moderation",  # T console list (0049)
        "work_item_assignments", "department_handoffs",  # T C1 department workspaces (0050)
        "staff_notification_reads", "partner_re_reviews", "app_version_proposals", "announcements",  # T C1 (0051)
        "staff_access_proposals", "export_requests",  # T C1 (0051)
        "regular_payment_orders", "regular_payment_events",  # T FIN-PAY-006 (0052)
        "customer_subscriptions", "customer_subscription_visits",  # T CUS-SUB-001 (0053)
        "marketing_agencies", "agency_people", "agency_access_grants", "agency_access_reviews",  # T 10N (0055)
        "agency_access_notices", "marketing_segments", "marketing_campaigns", "campaign_recipients",  # 0055, 0056
        "social_calendar_entries", "marketing_leads",  # 0058
        "chat_oversight_grants", "chat_moderation_decisions",  # 0059
        "content_items", "content_counters",  # 0060
        "marketing_coupons", "coupon_redemptions", "coupon_attempts",  # 0061
        "customer_referral_codes", "customer_referrals",  # 0062
    }
    assert {"ix_jobs_assigned_worker_id_scheduled_at"} <= {
        ix["name"] for ix in inspector.get_indexes("jobs")
    }
    job_fks = {fk["referred_table"]: fk for fk in inspector.get_foreign_keys("jobs")}
    # customers: Module 54; jobs / quality_issues: Phase 2.4C re-clean links.
    assert set(job_fks) == {"workers", "service_territories", "customers", "jobs", "quality_issues"}
    assert job_fks["jobs"]["constrained_columns"] == ["re_clean_of_job_id"]
    assert job_fks["quality_issues"]["constrained_columns"] == ["re_clean_issue_id"]
    fk = job_fks["workers"]
    offer_fks = {fk["referred_table"]: fk["constrained_columns"] for fk in inspector.get_foreign_keys("job_offers")}
    assert offer_fks == {"jobs": ["job_id"], "workers": ["worker_id"]}
    offer_indexes = {ix["name"]: ix for ix in inspector.get_indexes("job_offers")}
    assert {"ix_job_offers_worker_id_offered_at", "ix_job_offers_job_id"} <= set(offer_indexes)
    assert offer_indexes["uq_job_offers_job_id_accepted"]["unique"]
    assert {"arrived_at", "arrival_latitude", "arrival_longitude", "arrival_accuracy_meters",
            "scope_confirmed_at"} <= {c["name"] for c in inspector.get_columns("jobs")}
    assert fk["constrained_columns"] == ["assigned_worker_id"]
    assert fk["referred_table"] == "workers"
    assert any(uq["column_names"] == ["phone"] for uq in inspector.get_unique_constraints("workers"))


def test_migration_matches_the_orm_models(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    with create_engine(sqlite_url).connect() as connection:
        diff = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    assert diff == []


def test_migration_is_reversible(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0002_workers_and_jobs")
    inspector = inspect(create_engine(sqlite_url))
    assert "job_offers" not in inspector.get_table_names()
    assert "arrived_at" not in {c["name"] for c in inspector.get_columns("jobs")}
    command.downgrade(config, "0001_baseline")
    assert set(inspect(create_engine(sqlite_url)).get_table_names()) == {"alembic_version"}
    command.upgrade(config, "head")
    assert {"workers", "jobs"} <= set(inspect(create_engine(sqlite_url)).get_table_names())


def test_postgresql_ddl_renders_offline(capsys: pytest.CaptureFixture[str]) -> None:
    command.upgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), "head", sql=True)
    ddl = capsys.readouterr().out
    for expected in (
        "CREATE TABLE workers",
        "CREATE TABLE jobs",
        "TIMESTAMP WITH TIME ZONE",
        "DOUBLE PRECISION",
        "CONSTRAINT fk_jobs_assigned_worker_id_workers FOREIGN KEY(assigned_worker_id) REFERENCES workers (id)",
        "CREATE INDEX ix_jobs_assigned_worker_id_scheduled_at ON jobs (assigned_worker_id, scheduled_at)",
        "CONSTRAINT ck_jobs_status_valid CHECK",
        "CREATE TABLE job_offers",
        "CREATE UNIQUE INDEX uq_job_offers_job_id_accepted ON job_offers (job_id) WHERE status = 'accepted'",
        "CONSTRAINT ck_job_offers_rejection_has_reason CHECK",
        "ALTER TABLE jobs ADD COLUMN arrived_at TIMESTAMP WITH TIME ZONE",
    ):
        assert expected in ddl, expected


def test_check_constraint_rejects_unknown_status(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    engine = create_engine(sqlite_url)
    with Session(engine) as session:
        session.add(Worker(id="w-1", workforce_type="employee", name="A", phone="1",
                           service_category="Cleaning", active=True))
        session.add(Job(id="j-1", assigned_worker_id="w-1", customer_name="C",
                        service_category="Cleaning", package_name="P", address="A",
                        area="B", latitude=0.0, longitude=0.0,
                        scheduled_at=datetime.now(UTC), estimated_duration_minutes=60,
                        priority="normal", status="half_done"))
        with pytest.raises(IntegrityError):
            session.commit()


def test_completion_tables_have_keys_indexes_and_constraints(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    inspector = inspect(create_engine(sqlite_url))

    def fks(table: str) -> dict[str, list[str]]:
        return {fk["referred_table"]: fk["constrained_columns"] for fk in inspector.get_foreign_keys(table)}

    assert inspector.get_pk_constraint("job_checklist_items")["constrained_columns"] == ["job_id", "item_id"]
    assert fks("job_checklist_items") == {"jobs": ["job_id"]}
    assert fks("job_evidence") == {"jobs": ["job_id"], "workers": ["worker_id"],
                                   "evidence_uploads": ["evidence_upload_id"]}  # Phase 2.5B
    assert fks("customer_confirmations") == {"jobs": ["job_id"]}
    assert fks("quality_issues") == {"jobs": ["job_id"]}
    assert fks("quality_reviews") == {"jobs": ["job_id"], "quality_issues": ["issue_id"]}
    assert "ix_job_evidence_job_id" in {ix["name"] for ix in inspector.get_indexes("job_evidence")}
    assert "ix_quality_issues_job_id" in {ix["name"] for ix in inspector.get_indexes("quality_issues")}
    # One confirmation and one review per job.
    for table in ("customer_confirmations", "quality_reviews"):
        assert any(uq["column_names"] == ["job_id"] for uq in inspector.get_unique_constraints(table))
    assert {"checklist_completed_at", "evidence_submitted_at"} <= {c["name"] for c in inspector.get_columns("jobs")}


def test_completion_migration_downgrades_cleanly(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0003_job_actions_and_offers")  # through 0005 and 0004
    inspector = inspect(create_engine(sqlite_url))
    assert set(inspector.get_table_names()) == {"alembic_version", "workers", "jobs", "job_offers"}
    assert "checklist_completed_at" not in {c["name"] for c in inspector.get_columns("jobs")}
    command.upgrade(config, "head")
    assert "quality_reviews" in inspect(create_engine(sqlite_url)).get_table_names()


def test_completion_ddl_renders_for_postgresql(capsys: pytest.CaptureFixture[str]) -> None:
    command.upgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), "head", sql=True)
    ddl = capsys.readouterr().out
    for expected in (
        "CREATE TABLE job_checklist_items",
        "CONSTRAINT pk_job_checklist_items PRIMARY KEY (job_id, item_id)",
        "CREATE INDEX ix_job_evidence_job_id ON job_evidence (job_id)",
        "CONSTRAINT uq_customer_confirmations_job_id UNIQUE (job_id)",
        "CONSTRAINT ck_quality_reviews_failure_has_reason_and_issue CHECK",
        "CONSTRAINT fk_quality_reviews_issue_id_quality_issues FOREIGN KEY(issue_id) REFERENCES quality_issues (id)",
        "ALTER TABLE jobs ADD COLUMN checklist_completed_at TIMESTAMP WITH TIME ZONE",
    ):
        assert expected in ddl, expected


def _seed_job(session: Session) -> None:
    session.add(Worker(id="w-1", workforce_type="employee", name="A", phone="1",
                       service_category="Cleaning", active=True))
    session.add(Job(id="j-1", assigned_worker_id="w-1", customer_name="C", service_category="Cleaning",
                    package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
                    scheduled_at=datetime.now(UTC), estimated_duration_minutes=60,
                    priority="normal", status="quality_review"))
    session.flush()


@pytest.mark.parametrize(
    "row",
    [
        # A decline must carry the customer's reason.
        lambda: CustomerConfirmation(id="c-1", job_id="j-1", status="declined",
                                     requested_at=datetime.now(UTC), decided_at=datetime.now(UTC)),
        # A failed review must carry a reason and a linked issue.
        lambda: QualityReview(id="r-1", job_id="j-1", status="failed", reviewed_at=datetime.now(UTC),
                              note="Streaks left"),
        # A decided review must record when.
        lambda: QualityReview(id="r-2", job_id="j-1", status="passed"),
    ],
)
def test_completion_check_constraints_reject_incomplete_decisions(sqlite_url: str, row) -> None:  # type: ignore[no-untyped-def]
    command.upgrade(_config(sqlite_url), "head")
    with Session(create_engine(sqlite_url)) as session:
        _seed_job(session)
        session.add(row())
        with pytest.raises(IntegrityError):
            session.commit()


def test_job_events_table_keys_and_index(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    inspector = inspect(create_engine(sqlite_url))
    [fk] = inspector.get_foreign_keys("job_events")
    assert (fk["referred_table"], fk["constrained_columns"]) == ("jobs", ["job_id"])
    assert fk["options"].get("ondelete") == "RESTRICT"
    indexes = {ix["name"]: ix["column_names"] for ix in inspector.get_indexes("job_events")}
    assert indexes["ix_job_events_job_id_created_at"] == ["job_id", "created_at", "id"]
    assert {c["name"] for c in inspector.get_columns("job_events")} == {
        "id", "job_id", "event_type", "from_status", "to_status", "actor_type", "actor_id", "created_at",
        "metadata",
    }


def test_job_events_migration_downgrades_and_reupgrades(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0004_job_completion")
    tables = set(inspect(create_engine(sqlite_url)).get_table_names())
    assert "job_events" not in tables and "quality_reviews" in tables
    command.upgrade(config, "head")
    assert "job_events" in inspect(create_engine(sqlite_url)).get_table_names()


def test_job_events_ddl_renders_for_postgresql(capsys: pytest.CaptureFixture[str]) -> None:
    command.upgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), "head", sql=True)
    ddl = capsys.readouterr().out
    for expected in (
        "CREATE TABLE job_events",
        "id SERIAL NOT NULL",
        "metadata JSON",
        "CONSTRAINT fk_job_events_job_id_jobs FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE RESTRICT",
        "CONSTRAINT ck_job_events_actor_type_valid CHECK",
        "CREATE INDEX ix_job_events_job_id_created_at ON job_events (job_id, created_at, id)",
    ):
        assert expected in ddl, expected


@pytest.mark.parametrize(
    "values",
    [
        {"event_type": "teleported", "actor_type": "system"},
        {"event_type": "accepted", "actor_type": "admin"},
        {"event_type": "accepted", "actor_type": "worker"},  # a worker event must name the worker
        {"event_type": "accepted", "actor_type": "system", "to_status": "half_done"},
    ],
)
def test_job_events_check_constraints(sqlite_url: str, values: dict[str, str]) -> None:
    from app.jobs.events import JobEvent

    command.upgrade(_config(sqlite_url), "head")
    with Session(create_engine(sqlite_url)) as session:
        _seed_job(session)
        session.add(JobEvent(job_id="j-1", created_at=datetime.now(UTC), **values))
        with pytest.raises(IntegrityError):
            session.commit()


def test_dispatch_foundation_tables_keys_and_indexes(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    inspector = inspect(create_engine(sqlite_url))
    for table in ("worker_availability", "worker_capacity", "worker_skills", "worker_qualifications"):
        [fk] = inspector.get_foreign_keys(table)
        assert (fk["referred_table"], fk["constrained_columns"]) == ("workers", ["worker_id"]), table
    assert inspector.get_pk_constraint("worker_availability")["constrained_columns"] == ["worker_id"]
    assert inspector.get_pk_constraint("worker_capacity")["constrained_columns"] == ["worker_id"]
    for table in ("worker_skills", "worker_qualifications"):
        assert any(uq["column_names"] == ["worker_id", "service_id"]
                   for uq in inspector.get_unique_constraints(table)), table
    assert "ix_worker_skills_service_id" in {ix["name"] for ix in inspector.get_indexes("worker_skills")}
    pending = {ix["name"]: ix for ix in inspector.get_indexes("job_offers")}["uq_job_offers_job_id_worker_id_pending"]
    assert pending["unique"] and pending["column_names"] == ["job_id", "worker_id"]


def test_dispatch_migration_downgrades_and_reupgrades(sqlite_url: str) -> None:
    from app.jobs.events import JobEvent

    config = _config(sqlite_url)
    command.upgrade(config, "head")
    engine = create_engine(sqlite_url)
    with Session(engine) as session:  # 'offered' is a valid event type at head
        _seed_job(session)
        session.add(JobEvent(job_id="j-1", event_type="offered", actor_type="system", created_at=datetime.now(UTC)))
        session.commit()
    command.downgrade(config, "0005_job_events")
    inspector = inspect(create_engine(sqlite_url))
    assert not {"worker_availability", "worker_capacity", "worker_skills", "worker_qualifications"} & set(
        inspector.get_table_names())
    assert "uq_job_offers_job_id_worker_id_pending" not in {ix["name"] for ix in inspector.get_indexes("job_offers")}
    command.upgrade(config, "head")
    assert "worker_skills" in inspect(create_engine(sqlite_url)).get_table_names()
    with create_engine(sqlite_url).connect() as connection:
        diff = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    assert diff == []


def test_dispatch_ddl_renders_for_postgresql(capsys: pytest.CaptureFixture[str]) -> None:
    command.upgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), "head", sql=True)
    ddl = capsys.readouterr().out
    for expected in (
        "CREATE TABLE worker_availability",
        "CREATE TABLE worker_capacity",
        "CREATE TABLE worker_skills",
        "CREATE TABLE worker_qualifications",
        "CONSTRAINT uq_worker_skills_worker_id_service_id UNIQUE (worker_id, service_id)",
        "CREATE UNIQUE INDEX uq_job_offers_job_id_worker_id_pending ON job_offers (job_id, worker_id) "
        "WHERE status = 'pending'",
        "ALTER TABLE job_events DROP CONSTRAINT ck_job_events_type_valid",
        "ALTER TABLE job_events ADD CONSTRAINT ck_job_events_type_valid CHECK (event_type IN ('offered'",
    ):
        assert expected in ddl, expected


def test_training_tables_keys_and_constraints(sqlite_url: str) -> None:
    from app.training.models import WorkerTrainingAssignment

    command.upgrade(_config(sqlite_url), "head")
    engine = create_engine(sqlite_url)
    inspector = inspect(engine)
    [fk] = inspector.get_foreign_keys("worker_training_assignments")
    assert (fk["referred_table"], fk["constrained_columns"]) == ("workers", ["worker_id"])
    assert any(uq["column_names"] == ["worker_id", "course_id"]
               for uq in inspector.get_unique_constraints("worker_training_assignments"))
    [fk] = inspector.get_foreign_keys("training_assessments")
    assert (fk["referred_table"], fk["constrained_columns"]) == ("worker_training_assignments", ["assignment_id"])
    assert "ix_training_assessments_assignment_id" in {
        ix["name"] for ix in inspector.get_indexes("training_assessments")}
    with Session(engine) as session:
        session.add(Worker(id="w-1", name="A", phone="1", workforce_type="employee", service_category="Cleaning",
                           active=True))
        session.commit()
        for status, progress in (("certified", 0), ("in_progress", 101)):
            session.add(WorkerTrainingAssignment(
                id=f"t-{status}", worker_id="w-1", course_id=f"c-{status}", service_id="cleaning", status=status,
                progress_percent=progress, assigned_at=datetime.now(UTC)))
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()


def test_training_migration_downgrades_and_reupgrades(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0006_dispatch_foundation")
    tables = set(inspect(create_engine(sqlite_url)).get_table_names())
    assert not {"worker_training_assignments", "training_assessments"} & tables
    assert "worker_qualifications" in tables
    command.upgrade(config, "head")
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def _config_x(url: str, **x: str) -> Config:
    """`_config` plus `alembic -x key=value` arguments."""
    from argparse import Namespace

    config = _config(url)
    config.cmd_opts = Namespace(x=[f"{key}={value}" for key, value in x.items()])  # type: ignore[assignment]
    return config


def _seed_0008_events(engine) -> None:  # type: ignore[no-untyped-def]
    """j-1 with one 0007-valid event and one `dispatch_reopened` (head only)."""
    from app.jobs.events import JobEvent

    with Session(engine) as session:
        _seed_job(session)
        session.add(JobEvent(job_id="j-1", event_type="offered", from_status="ready_for_dispatch",
                             to_status="offered", actor_type="system", created_at=datetime.now(UTC)))
        session.add(JobEvent(job_id="j-1", event_type="dispatch_reopened", from_status="offered",
                             to_status="ready_for_dispatch", actor_type="system", created_at=datetime.now(UTC),
                             details={"offer_id": "o-1", "worker_id": "w-1", "reason": "offer_rejected"}))
        session.commit()


def _event_types(url: str) -> list[str]:
    from sqlalchemy import text

    with create_engine(url).connect() as connection:
        return list(connection.execute(text("SELECT event_type FROM job_events ORDER BY id")).scalars())


def _revision(url: str) -> str | None:
    with create_engine(url).connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def _has_pending_index(url: str) -> bool:
    return "uq_job_offers_job_id_pending" in {
        ix["name"] for ix in inspect(create_engine(url)).get_indexes("job_offers")}


def test_reassignment_migration_upgrade(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    engine = create_engine(sqlite_url)
    pending = {ix["name"]: ix for ix in inspect(engine).get_indexes("job_offers")}["uq_job_offers_job_id_pending"]
    assert pending["unique"] and pending["column_names"] == ["job_id"]
    _seed_0008_events(engine)  # 'dispatch_reopened' is a valid event type at head
    assert _event_types(sqlite_url) == ["offered", "dispatch_reopened"]


def test_reassignment_migration_downgrades_and_reupgrades_without_reopened_events(sqlite_url: str) -> None:
    from app.jobs.events import JobEvent

    config = _config(sqlite_url)
    command.upgrade(config, "head")
    with Session(create_engine(sqlite_url)) as session:
        _seed_job(session)
        session.add(JobEvent(job_id="j-1", event_type="offered", actor_type="system", created_at=datetime.now(UTC)))
        session.commit()
    command.downgrade(config, "0007_training_assessment")
    assert not _has_pending_index(sqlite_url)
    assert _event_types(sqlite_url) == ["offered"]  # nothing to discard, nothing lost
    with Session(create_engine(sqlite_url)) as session:  # the 0007 constraint is back in force
        session.add(JobEvent(job_id="j-1", event_type="dispatch_reopened", actor_type="system",
                             created_at=datetime.now(UTC)))
        with pytest.raises(IntegrityError):
            session.commit()
    command.upgrade(config, "head")
    assert _has_pending_index(sqlite_url)
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


@pytest.mark.parametrize("x", [{}, {"discard_dispatch_reopened_events": "false"}])
def test_reassignment_downgrade_refuses_to_drop_reopened_events(sqlite_url: str, x: dict[str, str]) -> None:
    """No silent audit loss: refused before any change, still at 0008."""
    config = _config_x(sqlite_url, **x)
    command.upgrade(config, "head")
    _seed_0008_events(create_engine(sqlite_url))
    with pytest.raises(RuntimeError, match="1 'dispatch_reopened' job event"):
        command.downgrade(config, "0007_training_assessment")
    assert _revision(sqlite_url) == "0008_dispatch_reassignment"
    assert _has_pending_index(sqlite_url)
    assert _event_types(sqlite_url) == ["offered", "dispatch_reopened"]


def test_reassignment_downgrade_discards_reopened_events_only_when_told(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    _seed_0008_events(create_engine(sqlite_url))
    command.downgrade(_config_x(sqlite_url, discard_dispatch_reopened_events="true"), "0007_training_assessment")
    assert _revision(sqlite_url) == "0007_training_assessment"
    assert not _has_pending_index(sqlite_url)
    assert _event_types(sqlite_url) == ["offered"]  # only the unstorable type is gone
    command.upgrade(_config(sqlite_url), "head")
    assert _has_pending_index(sqlite_url)
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


@pytest.mark.parametrize(("x", "deletes"), [({}, False), ({"discard_dispatch_reopened_events": "true"}, True)])
def test_reassignment_offline_downgrade_deletes_only_when_told(capsys: pytest.CaptureFixture[str],
                                                               x: dict[str, str], deletes: bool) -> None:
    """Offline the data can't be inspected: without the flag no DELETE is
    emitted, so the 0007 check constraint fails the apply if such rows exist."""
    config = _config_x("postgresql://user:pass@localhost/ecohomely", **x)
    command.downgrade(config, "0008_dispatch_reassignment:0007_training_assessment", sql=True)
    ddl = capsys.readouterr().out
    assert ("DELETE FROM job_events WHERE event_type = 'dispatch_reopened'" in ddl) is deletes
    assert "DROP INDEX uq_job_offers_job_id_pending" in ddl


# --- 0008: pre-existing duplicate PENDING offers -------------------------------------------

_TS = "'2030-01-01 00:00:00'"


def _pre_0008_offers(url: str, assigned_worker: str | None, offers: list[tuple[str, str, str]]) -> None:
    """Writes raw 0007-era rows: workers w-1..w-3, job j-a (OFFERED) and
    `offers` as (id, worker_id, offered_at), all PENDING."""
    from sqlalchemy import text

    with create_engine(url).begin() as connection:
        for worker_id in ("w-1", "w-2", "w-3"):
            connection.execute(text(
                "INSERT INTO workers (id, workforce_type, name, phone, service_category, active, created_at, "
                f"updated_at) VALUES (:w, 'employee', :w, :w, 'Cleaning', 1, {_TS}, {_TS})"), {"w": worker_id})
        connection.execute(text(
            "INSERT INTO jobs (id, assigned_worker_id, customer_name, service_category, package_name, address, "
            "area, latitude, longitude, scheduled_at, estimated_duration_minutes, priority, status, created_at, "
            f"updated_at) VALUES ('j-a', :w, 'C', 'Cleaning', 'P', 'A', 'B', 0, 0, '2030-01-02 00:00:00', 60, "
            f"'normal', 'offered', {_TS}, {_TS})"), {"w": assigned_worker})
        connection.execute(text(
            "INSERT INTO job_events (job_id, event_type, from_status, to_status, actor_type, created_at) "
            f"VALUES ('j-a', 'offered', 'ready_for_dispatch', 'offered', 'system', {_TS})"))
        for offer_id, worker_id, offered_at in offers:
            connection.execute(text(
                "INSERT INTO job_offers (id, job_id, worker_id, offered_at, expires_at, status, priority, "
                "created_at, updated_at) VALUES (:id, 'j-a', :w, :at, '2030-01-03 00:00:00', 'pending', "
                f"'normal', {_TS}, {_TS})"), {"id": offer_id, "w": worker_id, "at": offered_at})


def _offer_rows(url: str) -> dict[str, tuple[str, object]]:
    from sqlalchemy import text

    with create_engine(url).connect() as connection:
        return {row.id: (row.status, row.response_at) for row in connection.execute(
            text("SELECT id, status, response_at FROM job_offers"))}


def _event_count(url: str) -> int:
    from sqlalchemy import text

    with create_engine(url).connect() as connection:
        return connection.execute(text("SELECT COUNT(*) FROM job_events")).scalar_one()


def test_0008_clean_upgrade_leaves_a_single_pending_offer_alone(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "0007_training_assessment")
    _pre_0008_offers(sqlite_url, None, [("o-1", "w-1", "2030-01-01 01:00:00")])
    command.upgrade(config, "head")
    assert _offer_rows(sqlite_url) == {"o-1": ("pending", None)}


def test_0008_upgrade_keeps_the_earliest_of_duplicate_pending_offers(sqlite_url: str) -> None:
    """Job A, pending offers to W1 and W2 (and W3): the earliest stays
    PENDING, the others are CANCELLED; nothing is deleted, no event changes."""
    config = _config(sqlite_url)
    command.upgrade(config, "0007_training_assessment")
    _pre_0008_offers(sqlite_url, None, [("o-2", "w-2", "2030-01-01 02:00:00"),
                                        ("o-1", "w-1", "2030-01-01 01:00:00"),
                                        ("o-3", "w-3", "2030-01-01 02:00:00")])
    events = _event_count(sqlite_url)
    command.upgrade(config, "head")
    assert _offer_rows(sqlite_url) == {
        "o-1": ("pending", None), "o-2": ("cancelled", None), "o-3": ("cancelled", None)}
    assert _event_count(sqlite_url) == events
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_0008_upgrade_keeps_the_assigned_workers_offer_first(sqlite_url: str) -> None:
    """A pre-assigned job can only be accepted by its worker, so their offer
    is kept even though another one is older."""
    config = _config(sqlite_url)
    command.upgrade(config, "0007_training_assessment")
    _pre_0008_offers(sqlite_url, "w-2", [("o-1", "w-1", "2030-01-01 01:00:00"),
                                         ("o-2", "w-2", "2030-01-01 02:00:00")])
    command.upgrade(config, "head")
    assert _offer_rows(sqlite_url) == {"o-1": ("cancelled", None), "o-2": ("pending", None)}


def test_0008_cleanup_survives_downgrade_and_reupgrade(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "0007_training_assessment")
    _pre_0008_offers(sqlite_url, None, [("o-1", "w-1", "2030-01-01 01:00:00"),
                                        ("o-2", "w-2", "2030-01-01 02:00:00")])
    command.upgrade(config, "head")
    command.downgrade(config, "0007_training_assessment")
    assert "uq_job_offers_job_id_pending" not in {
        ix["name"] for ix in inspect(create_engine(sqlite_url)).get_indexes("job_offers")}
    # The cancellation is not reversed: re-upgrading finds nothing to clean.
    assert _offer_rows(sqlite_url) == {"o-1": ("pending", None), "o-2": ("cancelled", None)}
    command.upgrade(config, "head")
    assert _offer_rows(sqlite_url) == {"o-1": ("pending", None), "o-2": ("cancelled", None)}
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


# --- 0009: service territories ---------------------------------------------------------------


def test_territory_migration_keeps_existing_jobs_and_round_trips(sqlite_url: str) -> None:
    from sqlalchemy import text

    config = _config(sqlite_url)
    command.upgrade(config, "0008_dispatch_reassignment")
    with create_engine(sqlite_url).begin() as connection:  # a pre-0009 job, raw (the ORM is at head)
        connection.execute(text(
            f"INSERT INTO workers (id, workforce_type, name, phone, service_category, active, created_at, "
            f"updated_at) VALUES ('w-1', 'employee', 'A', '1', 'Cleaning', 1, {_TS}, {_TS})"))
        connection.execute(text(
            "INSERT INTO jobs (id, assigned_worker_id, customer_name, service_category, package_name, address, "
            "area, latitude, longitude, scheduled_at, estimated_duration_minutes, priority, status, created_at, "
            f"updated_at) VALUES ('j-1', 'w-1', 'C', 'Cleaning', 'P', 'A', 'B', 0, 0, {_TS}, 60, 'normal', "
            f"'quality_review', {_TS}, {_TS})"))
    command.upgrade(config, "head")
    inspector = inspect(create_engine(sqlite_url))
    assert {"service_territories", "worker_service_territories"} <= set(inspector.get_table_names())
    assert "ix_jobs_territory_id" in {ix["name"] for ix in inspector.get_indexes("jobs")}
    assert {"uq_worker_service_territories_worker_id_territory_id"} <= {
        uq["name"] for uq in inspector.get_unique_constraints("worker_service_territories")}
    with create_engine(sqlite_url).connect() as connection:  # existing job: valid, no territory
        assert connection.execute(text("SELECT status, territory_id FROM jobs WHERE id = 'j-1'")).one() == (
            "quality_review", None)
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    command.downgrade(config, "0008_dispatch_reassignment")
    inspector = inspect(create_engine(sqlite_url))
    assert not {"service_territories", "worker_service_territories"} & set(inspector.get_table_names())
    assert "territory_id" not in {c["name"] for c in inspector.get_columns("jobs")}
    with create_engine(sqlite_url).connect() as connection:
        assert connection.execute(text("SELECT status FROM jobs WHERE id = 'j-1'")).scalar_one() == "quality_review"
    command.upgrade(config, "head")
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_territory_assignment_is_unique_per_worker_and_territory(sqlite_url: str) -> None:
    from app.territories.models import ServiceTerritory, WorkerServiceTerritory

    command.upgrade(_config(sqlite_url), "head")
    with Session(create_engine(sqlite_url)) as session:
        _seed_job(session)
        session.add(ServiceTerritory(id="t-1", name="North", code="N", active=True))
        session.flush()
        session.add(WorkerServiceTerritory(id="a-1", worker_id="w-1", territory_id="t-1", active=True))
        session.flush()
        session.add(WorkerServiceTerritory(id="a-2", worker_id="w-1", territory_id="t-1", active=False))
        with pytest.raises(IntegrityError):
            session.flush()


def test_territory_ddl_renders_for_postgresql(capsys: pytest.CaptureFixture[str]) -> None:
    command.upgrade(_config("postgresql://user:pass@localhost/ecohomely"),
                    "0008_dispatch_reassignment:0009_service_territories", sql=True)
    ddl = capsys.readouterr().out
    for expected in ("CREATE TABLE service_territories", "CREATE TABLE worker_service_territories",
                     "ALTER TABLE jobs ADD COLUMN territory_id VARCHAR(64)",
                     "CREATE INDEX ix_jobs_territory_id ON jobs (territory_id)"):
        assert expected in ddl, expected


# --- Module 54: customer job intake (0012) ------------------------------------------------------------


def _pre_0012_job(url: str) -> None:
    from sqlalchemy import text

    with create_engine(url).begin() as connection:  # raw, 0011-era (the ORM is at head)
        connection.execute(text(
            "INSERT INTO jobs (id, assigned_worker_id, customer_name, service_category, package_name, address, "
            "area, latitude, longitude, scheduled_at, estimated_duration_minutes, priority, status, created_at, "
            f"updated_at) VALUES ('j-legacy', NULL, 'C', 'Cleaning', 'P', 'A', 'B', 1, 1, {_TS}, 60, 'normal', "
            f"'ready_for_dispatch', {_TS}, {_TS})"))


def _intake_rows(url: str) -> None:
    from sqlalchemy import text

    with create_engine(url).begin() as connection:
        connection.execute(text(
            f"INSERT INTO customers (id, name, active, created_at, updated_at) VALUES ('c-1', 'C', 1, {_TS}, {_TS})"))
        connection.execute(text(
            "INSERT INTO jobs (id, customer_id, idempotency_key, request_fingerprint, customer_name, "
            "service_category, package_name, address, area, latitude, longitude, scheduled_at, "
            "estimated_duration_minutes, priority, status, created_at, updated_at) VALUES ('j-c', 'c-1', "
            f"'key-00001', 'f', 'C', 'Cleaning', 'P', 'A', 'B', 1, 1, {_TS}, 60, 'normal', 'requested', {_TS}, {_TS})"))
        connection.execute(text(
            "INSERT INTO job_events (job_id, event_type, to_status, actor_type, actor_id, created_at) "
            f"VALUES ('j-c', 'requested', 'requested', 'customer', 'c-1', {_TS})"))


def test_intake_migration_keeps_legacy_jobs_unowned_and_matches_the_models(sqlite_url: str) -> None:
    from sqlalchemy import text

    config = _config(sqlite_url)
    command.upgrade(config, "0011_worker_schedule_exceptions")
    _pre_0012_job(sqlite_url)
    command.upgrade(config, "head")
    inspector = inspect(create_engine(sqlite_url))
    assert "customers" in inspector.get_table_names()
    indexes = {ix["name"]: ix for ix in inspector.get_indexes("jobs")}
    assert indexes["uq_jobs_customer_id_idempotency_key"]["unique"]
    assert indexes["ix_jobs_customer_id_created_at"]["column_names"] == ["customer_id", "created_at"]
    with create_engine(sqlite_url).connect() as connection:
        assert connection.execute(text(
            "SELECT status, customer_id, idempotency_key, request_fingerprint FROM jobs WHERE id = 'j-legacy'"
        )).one() == ("ready_for_dispatch", None, None, None)
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_intake_idempotency_key_is_unique_per_customer_in_the_database(sqlite_url: str) -> None:
    from sqlalchemy import text

    command.upgrade(_config(sqlite_url), "head")
    _intake_rows(sqlite_url)
    insert = ("INSERT INTO jobs (id, customer_id, idempotency_key, customer_name, service_category, package_name, "
              "address, area, latitude, longitude, scheduled_at, estimated_duration_minutes, priority, status, "
              f"created_at, updated_at) VALUES ('{{id}}', {{customer}}, {{key}}, 'C', 'Cleaning', 'P', 'A', 'B', 1, 1, "
              f"{_TS}, 60, 'normal', 'requested', {_TS}, {_TS})")
    engine = create_engine(sqlite_url)
    with pytest.raises(IntegrityError), engine.begin() as connection:  # same customer + key
        connection.execute(text(insert.format(id="j-dup", customer="'c-1'", key="'key-00001'")))
    with engine.begin() as connection:  # NULL keys (legacy rows) never collide
        connection.execute(text(insert.format(id="j-n1", customer="'c-1'", key="NULL")))
        connection.execute(text(insert.format(id="j-n2", customer="'c-1'", key="NULL")))
        connection.execute(text(
            f"INSERT INTO customers (id, name, active, created_at, updated_at) VALUES ('c-2', 'D', 1, {_TS}, {_TS})"))
        connection.execute(text(insert.format(id="j-c2", customer="'c-2'", key="'key-00001'")))  # other customer


def test_intake_migration_downgrade_refuses_while_intake_data_exists(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "head")
    _intake_rows(sqlite_url)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0012"):
        command.downgrade(config, "0011_worker_schedule_exceptions")
    inspector = inspect(create_engine(sqlite_url))  # nothing changed
    assert "customers" in inspector.get_table_names()
    assert "customer_id" in {c["name"] for c in inspector.get_columns("jobs")}


def test_intake_migration_downgrade_with_the_flag_discards_and_round_trips(sqlite_url: str) -> None:
    from sqlalchemy import text

    config = _config(sqlite_url)
    command.upgrade(config, "head")
    _intake_rows(sqlite_url)
    config.cmd_opts = type("Opts", (), {"x": ["discard_customer_job_intake=true"]})()
    command.downgrade(config, "0011_worker_schedule_exceptions")
    inspector = inspect(create_engine(sqlite_url))
    assert "customers" not in inspector.get_table_names()
    assert not {"customer_id", "idempotency_key", "request_fingerprint"} & {
        c["name"] for c in inspector.get_columns("jobs")}
    with create_engine(sqlite_url).connect() as connection:  # the job stays; its intake event is gone
        assert connection.execute(text("SELECT status FROM jobs WHERE id = 'j-c'")).scalar_one() == "requested"
        assert connection.execute(text("SELECT COUNT(*) FROM job_events")).scalar_one() == 0
    config.cmd_opts = None
    command.upgrade(config, "head")
    with create_engine(sqlite_url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_intake_ddl_renders_for_postgresql(capsys: pytest.CaptureFixture[str]) -> None:
    command.upgrade(_config("postgresql://user:pass@localhost/ecohomely"),
                    "0011_worker_schedule_exceptions:0012_customer_job_intake", sql=True)
    ddl = capsys.readouterr().out
    for expected in ("CREATE TABLE customers", "ALTER TABLE jobs ADD COLUMN customer_id VARCHAR(64)",
                     "ALTER TABLE jobs ADD COLUMN idempotency_key VARCHAR(128)",
                     "CREATE INDEX ix_jobs_customer_id_created_at ON jobs (customer_id, created_at)",
                     "CREATE UNIQUE INDEX uq_jobs_customer_id_idempotency_key ON jobs (customer_id, idempotency_key) "
                     "WHERE idempotency_key IS NOT NULL",
                     "'requested', 'validated', 'dispatch_ready'"):
        assert expected in ddl, expected
