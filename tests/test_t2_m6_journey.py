"""T2-M6: journey notification triggers (`app.notifications.journey`) and the subscription rule (trial or expiry blocks
NEW offers only). File-backed SQLite with the dev seed; outbox rows only (mock providers, nothing is sent)."""

import ast
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.db.models  # noqa: F401
from app.consent.models import ConsentSource, SubjectType
from app.consent.service import record as record_consent
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.dev.seed import seed
from app.gates.models import WorkerGateDecision, WorkerSubscription
from app.jobs.events import SYSTEM, JobEventType, record_job_event
from app.jobs.models import Job
from app.notifications import journey
from app.notifications.models import Notification
from app.notifications.service import NOTIFICATIONS_SESSION_FLAG
from app.payments.models import Payment, Refund
from app.workers.models import Worker
from tests.conftest import make_settings

NOW = datetime(2030, 1, 8, 5, 0, tzinfo=UTC)
CUSTOMER = "cust-1001"
SUBJECT = "fb-uid-w1001"
APP_ROOT = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'm6.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        seed(session, now=NOW - timedelta(days=1))
        for job in session.scalars(select(Job)):
            job.customer_id = CUSTOMER
        worker = session.get(Worker, "w-1001")
        assert worker is not None
        worker.auth_provider, worker.auth_subject = "firebase", SUBJECT
    yield db
    db.dispose()


def _session(database: Database, *, enabled: bool = True) -> Session:
    session = database.session_factory()
    session.info[NOTIFICATIONS_SESSION_FLAG] = enabled
    return session


def _rows(database: Database, category: str | None = None) -> list[Notification]:
    with database.session_factory() as session:
        query = select(Notification).order_by(Notification.created_at, Notification.id)
        if category is not None:
            query = query.where(Notification.category == category)
        rows = list(session.scalars(query))
        session.expunge_all()
        return rows


def _event(session: Session, job_id: str, event: JobEventType, metadata: dict[str, object] | None = None) -> None:
    record_job_event(session, job_id=job_id, event_type=event, actor=SYSTEM, now=NOW, metadata=metadata)


def test_direct_assignment_tells_the_partner_and_only_when_enabled(database: Database) -> None:
    with _session(database, enabled=False) as off, off.begin():
        _event(off, "job-1001", JobEventType.ASSIGNED)
    assert _rows(database) == []
    with _session(database) as session, session.begin():
        _event(session, "job-1001", JobEventType.ASSIGNED)
    [row] = _rows(database)
    assert (row.recipient_type, row.recipient_id, row.category, row.job_id) == ("worker", "w-1001", "offer_new", "job-1001")
    assert row.delivery_status == "pending" and row.channel == "push" and row.data == {"assigned": True}
    assert "Priya" not in row.body and "job-1001" not in row.body  # generic text, no customer name


def test_a_rolled_back_change_never_notifies(database: Database) -> None:
    with _session(database) as session:
        session.begin()
        _event(session, "job-1001", JobEventType.ASSIGNED)
        session.rollback()
    assert _rows(database) == []


def test_partner_changed_only_when_a_partner_was_released(database: Database) -> None:
    with _session(database) as session, session.begin():
        _event(session, "job-1002", JobEventType.DISPATCH_REOPENED, {"reason": "offer_rejected"})
        _event(session, "job-1003", JobEventType.DISPATCH_REOPENED,
               {"reason": "released", "unassigned_worker_id": "w-1001"})
    [row] = _rows(database, "partner_changed")
    assert (row.recipient_type, row.recipient_id, row.job_id, row.delivery_status) == (
        "customer", CUSTOMER, "job-1003", "pending")


def test_rating_request_needs_the_feedback_consent_and_booking_update_is_unchanged(database: Database) -> None:
    with _session(database) as session, session.begin():
        _event(session, "job-1001", JobEventType.QUALITY_PASSED)
    [suppressed] = _rows(database, "rating_request")
    assert (suppressed.delivery_status, suppressed.last_error) == ("suppressed", "consent_missing")
    [update] = _rows(database, "booking_update")  # Session T's Cycle 3 producer, untouched (decision T2-39)
    assert update.data == {"event": "quality_passed"} and update.delivery_status == "pending"

    with _session(database) as session, session.begin():
        record_consent(session, subject_type=SubjectType.CUSTOMER, subject_id=CUSTOMER, channel="push",
                       purpose="service_feedback", opt_in=True, text_version="t-1", source=ConsentSource.APP,
                       recorded_by=CUSTOMER, now=NOW)
        _event(session, "job-1002", JobEventType.QUALITY_PASSED)
    allowed = [r for r in _rows(database, "rating_request") if r.job_id == "job-1002"]
    assert [r.delivery_status for r in allowed] == ["pending"]


def _payment(kind: str, sequence: int = 1) -> Payment:
    return Payment(id=f"pay-{kind}-{sequence}", job_id="job-1001", kind=kind, sequence=sequence, provider="mock",
                   provider_order_id=f"order-{kind}-{sequence}", receipt=f"rcpt-{kind}-{sequence}", amount_minor=50_000,
                   currency="INR", status="created", expires_at=NOW + timedelta(minutes=15))


def test_balance_payment_tells_the_customer_balance_due(database: Database) -> None:
    with _session(database) as session, session.begin():
        session.add(_payment("advance"))
        session.flush()
        session.add(_payment("balance"))
    [row] = _rows(database)
    assert (row.category, row.recipient_id, row.job_id) == ("balance_due", CUSTOMER, "job-1001")
    assert "500" not in row.body  # never an amount


def test_refund_processed_is_told_once(database: Database) -> None:
    with _session(database) as session, session.begin():
        session.add(_payment("advance"))
        session.flush()
        session.add(Refund(id="rf-1", payment_id="pay-advance-1", amount_minor=10_000, reason="cancellation",
                           status="pending", requested_by_type="system"))
    assert _rows(database) == []
    with _session(database) as session, session.begin():
        session.get(Refund, "rf-1").status = "processed"  # type: ignore[union-attr]
    with _session(database) as session, session.begin():
        session.get(Refund, "rf-1").provider_refund_id = "rfnd-mock-1"  # type: ignore[union-attr]
    with _session(database) as session, session.begin():
        session.add(Refund(id="rf-2", payment_id="pay-advance-1", amount_minor=5_000, reason="goodwill",
                           status="processed", requested_by_type="system"))
    rows = _rows(database, "refund_processed")
    assert len(rows) == 2 and {r.recipient_id for r in rows} == {CUSTOMER}


def _decision(gate: int, outcome: str, subject: str = SUBJECT) -> WorkerGateDecision:
    return WorkerGateDecision(auth_subject=subject, gate=gate, outcome=outcome, decided_by=f"stf-{gate}", role="vo",
                              decided_at=NOW)


def test_gate_decisions_tell_the_partner(database: Database) -> None:
    with _session(database) as session, session.begin():
        session.add_all([_decision(1, "passed"), _decision(3, "failed"), _decision(5, "passed"),
                         _decision(6, "failed"), _decision(6, "passed"), _decision(3, "passed", "fb-no-worker-yet")])
    got = sorted((r.category, r.recipient_id, (r.data or {}).get("gate")) for r in _rows(database))
    assert got == [("assessment_result", "w-1001", 5), ("instant_activated", "w-1001", 6),
                   ("kyc_decision", "fb-no-worker-yet", 3), ("kyc_decision", "w-1001", 3)]


def _trial(sub_id: str, subject: str, ends: datetime, *, status: str = "trial", worker: str | None = None) -> WorkerSubscription:
    return WorkerSubscription(id=sub_id, auth_subject=subject, worker_id=worker, plan="solo", status=status,
                              trial_started_at=ends - timedelta(days=7), trial_ends_at=ends, created_at=NOW,
                              updated_at=NOW)


def test_trial_reminders_once_each(database: Database) -> None:
    with database.session_factory() as session, session.begin():
        session.add_all([_trial("sub-1", SUBJECT, NOW + timedelta(hours=10)),
                         _trial("sub-2", "fb-later", NOW + timedelta(days=3), worker="w-2002"),
                         _trial("sub-3", "fb-paid", NOW + timedelta(hours=1), status="active")])
    with database.session_factory() as session, session.begin():
        first = journey.trial_reminders(session, now=NOW, notice_hours=24)
    with database.session_factory() as session, session.begin():
        again = journey.trial_reminders(session, now=NOW + timedelta(hours=1), notice_hours=24)
    with database.session_factory() as session, session.begin():
        ended = journey.trial_reminders(session, now=NOW + timedelta(hours=11), notice_hours=24)
    with database.session_factory() as session, session.begin():
        ended_again = journey.trial_reminders(session, now=NOW + timedelta(hours=12), notice_hours=24)
    assert first == [{"recipient": "w-1001", "category": "trial_ending"}]
    assert again == [] and ended_again == []
    assert ended == [{"recipient": "w-1001", "category": "trial_expired"}]
    assert [r.delivery_status for r in _rows(database)] == ["pending", "pending"]


def test_trial_reminders_scheduler_task(database: Database) -> None:
    with database.session_factory() as session, session.begin():
        session.add(_trial("sub-1", SUBJECT, NOW + timedelta(hours=2)))
    settings = make_settings(instant_notifications_enabled=True, trial_ending_notice_hours=3)
    code, report = journey.run_trial_reminders(database, settings, clock=lambda: NOW)
    assert (code, report["queued"]) == (0, [{"recipient": "w-1001", "category": "trial_ending"}])
    assert journey.run_trial_reminders(database, settings, clock=lambda: NOW)[1]["queued"] == []


def test_trial_reminders_cli_refuses_while_notifications_are_off(monkeypatch: pytest.MonkeyPatch,
                                                                 capsys: pytest.CaptureFixture[str]) -> None:
    import app.core.config as config

    monkeypatch.setattr(config, "get_settings", lambda: make_settings(instant_notifications_enabled=False))
    assert journey.main(["trial-reminders"]) == 3
    assert "nothing to do" in capsys.readouterr().out


def test_subscription_blocks_new_offers_only() -> None:
    """The trial or expiry rule (E-10/E-11) is applied only where NEW offers are chosen (dispatch candidates); no worker
    job action, payout or SOS path calls it, so a partner whose trial ends keeps the jobs already accepted."""
    # ``subscription_state`` is also used to display a partner's status in
    # subscription and workspace read models.  It does not decide whether a
    # new offer can be made, so only inspect the two enforcement helpers.
    checks = {"subscription_valid", "workers_with_valid_subscription"}  # app/gates/service.py
    callers = set()
    for path in APP_ROOT.rglob("*.py"):
        if path.parent.name == "gates":
            continue  # the definitions and the E-11 read itself
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        names = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(tree)
                 if isinstance(n, ast.Attribute | ast.Name)}
        names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        if names & checks:
            callers.add(path.relative_to(APP_ROOT).as_posix())
    assert callers == {"dispatch/service.py"}
