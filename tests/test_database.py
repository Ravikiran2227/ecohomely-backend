from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Column, Integer, MetaData, Table, select, text
from sqlalchemy.exc import OperationalError

from app.core.config import get_settings
from app.core.errors import ApiError, ErrorCode
from app.db.base import NAMING_CONVENTION, Base
from app.db.session import Database, get_db

BACKEND_ROOT = Path(__file__).resolve().parents[1]


class _Request:
    """Minimal stand-in exposing `app.state.database` like a FastAPI request."""

    def __init__(self, database: Database) -> None:
        self.app = type("App", (), {"state": type("State", (), {"database": database})()})()


def _items_table(database: Database) -> Table:
    table = Table("items", MetaData(), Column("id", Integer, primary_key=True))
    table.create(database.engine)
    return table


def test_engine_connects_and_reports_reachable() -> None:
    database = Database("sqlite://")
    with database.engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar_one() == 1
    assert database.is_reachable() is True


def test_get_db_commits_and_rolls_back(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'test.db'}")
    table = _items_table(database)

    gen = get_db(_Request(database))  # type: ignore[arg-type]
    session = next(gen)
    session.execute(table.insert().values(id=1))
    with pytest.raises(StopIteration):
        next(gen)

    gen = get_db(_Request(database))  # type: ignore[arg-type]
    session = next(gen)
    session.execute(table.insert().values(id=2))
    with pytest.raises(RuntimeError):
        gen.throw(RuntimeError("boom"))

    with database.session_factory() as check:
        assert check.execute(select(table.c.id)).scalars().all() == [1]


def test_get_db_maps_connection_errors_to_unavailable(tmp_path: Path) -> None:
    gen = get_db(_Request(Database(f"sqlite:///{tmp_path / 'x.db'}")))  # type: ignore[arg-type]
    next(gen)
    with pytest.raises(ApiError) as raised:
        gen.throw(OperationalError("SELECT 1", {}, Exception("down")))
    assert raised.value.code == ErrorCode.UNAVAILABLE
    assert raised.value.status_code == 503


def test_unreachable_postgres_is_reported_not_raised() -> None:
    database = Database("postgresql+psycopg://u:p@127.0.0.1:1/none", connect_timeout_seconds=1)
    assert database.is_reachable() is False


def test_base_metadata_uses_naming_convention_and_only_domain_tables() -> None:
    import app.db.models  # noqa: F401

    for key, pattern in NAMING_CONVENTION.items():
        assert Base.metadata.naming_convention[key] == pattern
    assert set(Base.metadata.tables) == {
        "instant_settings",
        "workers", "jobs", "job_offers", "job_checklist_items", "job_evidence",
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


def _alembic_config() -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return config


def test_alembic_has_a_single_linear_head() -> None:
    script = ScriptDirectory.from_config(_alembic_config())
    # One linear head. The head name is not pinned here: every session that adds a migration (Sessions T and T2,
    # MIGRATION_QUEUE.md) would have to edit this line; `test_readiness` pins the expected head.
    assert len(script.get_heads()) == 1
    assert "0029_payment_kinds_and_split" in [r.revision for r in script.iterate_revisions(script.get_heads()[0], "base")]
    assert script.get_revision("0029_payment_kinds_and_split").down_revision == "0028_service_area_routes"
    assert script.get_revision("0028_service_area_routes").down_revision == "0027_service_area_status"
    assert script.get_revision("0027_service_area_status").down_revision == "0026_instant_cycle4"
    assert script.get_revision("0026_instant_cycle4").down_revision == "0025_instant_cycle3"
    assert script.get_revision("0025_instant_cycle3").down_revision == "0024_instant_batch_a"
    assert script.get_revision("0024_instant_batch_a").down_revision == "0023_append_only_audit"
    assert script.get_revision("0023_append_only_audit").down_revision == "0022_scope_changes"
    assert script.get_revision("0022_scope_changes").down_revision == "0021_incidents"
    assert script.get_revision("0021_incidents").down_revision == "0020_maintenance_cursors"
    assert script.get_revision("0020_maintenance_cursors").down_revision == "0019_access_denials_maint_locks"
    assert script.get_revision("0019_access_denials_maint_locks").down_revision == "0018_evidence_raw_lifecycle"
    assert script.get_revision("0018_evidence_raw_lifecycle").down_revision == "0017_evidence_storage"
    assert script.get_revision("0017_evidence_storage").down_revision == "0016_re_clean_follow_up"
    assert script.get_revision("0016_re_clean_follow_up").down_revision == "0015_worker_and_staff_identity"
    assert script.get_revision("0015_worker_and_staff_identity").down_revision == "0014_job_package_fields"
    assert script.get_revision("0014_job_package_fields").down_revision == "0013_customer_identity_mapping"
    assert script.get_revision("0013_customer_identity_mapping").down_revision == "0012_customer_job_intake"
    assert script.get_revision("0012_customer_job_intake").down_revision == "0011_worker_schedule_exceptions"
    assert script.get_revision("0011_worker_schedule_exceptions").down_revision == "0010_worker_schedules"
    assert script.get_revision("0007_training_assessment").down_revision == "0006_dispatch_foundation"
    assert script.get_revision("0006_dispatch_foundation").down_revision == "0005_job_events"
    assert script.get_revision("0005_job_events").down_revision == "0004_job_completion"
    assert script.get_revision("0004_job_completion").down_revision == "0003_job_actions_and_offers"
    assert script.get_revision("0003_job_actions_and_offers").down_revision == "0002_workers_and_jobs"
    assert script.get_revision("0002_workers_and_jobs").down_revision == "0001_baseline"


def test_alembic_offline_upgrade_renders_without_a_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/none")
    get_settings.cache_clear()
    try:
        command.upgrade(_alembic_config(), "head", sql=True)
    finally:
        get_settings.cache_clear()
    assert "alembic_version" in capsys.readouterr().out
