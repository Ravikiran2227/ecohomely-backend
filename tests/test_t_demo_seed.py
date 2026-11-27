"""Session T (20 Nov 2026): the local demo seed `app.dev.demo_seed`. It must refuse to run outside the local profile
(production, a staff realm other than local, dev auth off, a database that is not on loopback) before it opens any
database; in the local profile it fills a fresh database with the demo set and a second run adds nothing.
SQLite only (file-backed, full schema)."""

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.session import Database
from app.dev import demo_seed

CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"
NOW = datetime(2026, 11, 20, 6, 30, tzinfo=UTC)
LOCAL = dict(app_env="development", staff_auth_provider="local", enable_dev_auth=True,
             database_url="postgresql+psycopg://u@127.0.0.1:55433/ecohomely_dev")


def _settings(**change: Any) -> SimpleNamespace:
    return SimpleNamespace(**{**LOCAL, "payout_minimum_minor": 10_000, **change})


@pytest.mark.parametrize(("change", "reason"), [
    ({"app_env": "production"}, "APP_ENV=production"),
    ({"staff_auth_provider": "entra"}, "STAFF_AUTH_PROVIDER"),
    ({"staff_auth_provider": "firebase"}, "STAFF_AUTH_PROVIDER"),
    ({"enable_dev_auth": False}, "ENABLE_DEV_AUTH"),
    ({"database_url": "postgresql+psycopg://u@db.example.com:5432/ecohomely"}, "loopback"),
    ({"database_url": "postgresql+psycopg://u@10.0.0.5:5432/ecohomely_dev"}, "loopback"),
    ({"database_url": "postgresql+psycopg:///ecohomely_dev"}, "loopback"),  # no host: socket / default host
    ({"database_url": "not a url"}, "loopback"),
])
def test_refuses_outside_the_local_profile(change: dict[str, Any], reason: str) -> None:
    why = demo_seed.refusal(_settings(**change))
    assert why is not None and reason in why


def test_the_local_profile_is_accepted() -> None:
    assert demo_seed.refusal(_settings()) is None
    assert demo_seed.refusal(_settings(database_url="sqlite:///demo.db")) is None


@pytest.mark.parametrize("change", [{"app_env": "production"}, {"staff_auth_provider": "entra"},
                                    {"database_url": "postgresql+psycopg://u@db.example.com:5432/ecohomely"}])
def test_the_command_refuses_before_touching_any_database(monkeypatch: pytest.MonkeyPatch,
                                                          capsys: pytest.CaptureFixture[str],
                                                          change: dict[str, Any]) -> None:
    monkeypatch.setattr(demo_seed, "get_settings", lambda: _settings(**change))

    def never(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the demo seed opened a database although it must refuse")

    monkeypatch.setattr(demo_seed, "Database", never)
    assert demo_seed.main([]) == 2
    err = capsys.readouterr().err
    assert err.startswith("Refused: the demo seed runs only in the local profile")
    assert "example.com" not in err and "55433" not in err  # never echoes the database URL


def _count(db: Database, model: Any, *where: Any) -> int:
    with db.session_factory() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where)) or 0


def test_the_demo_set_is_complete_and_a_second_run_adds_nothing(tmp_path: Path) -> None:
    from app.customers.models import Customer
    from app.incidents.models import Incident
    from app.jobs.enums import JobStatus
    from app.jobs.models import Job
    from app.marketing.agency_models import AgencyPerson
    from app.marketing.coupon_models import MarketingCoupon
    from app.payouts.models import PayoutBatch
    from app.reconciliation.models import KpiSnapshot
    from app.refunds.models import RefundRequest
    from app.sos.models import SosAlert
    from app.staff.models import Department, StaffDepartmentAssignment, StaffMember
    from app.teams.models import WorkerTeam
    from app.workers.models import Worker

    db = Database(f"sqlite:///{tmp_path / 'demo.db'}")
    Base.metadata.create_all(db.engine)
    try:
        settings = _settings(database_url=f"sqlite:///{tmp_path / 'demo.db'}")
        with db.session_factory() as session, session.begin():
            first = demo_seed.seed_demo(session, settings=settings, now=NOW, area_csv=CSV)
        assert first["customers"] == 40 and first["partners"] == 20 and first["teams"] == 2
        assert _count(db, Customer, Customer.id.like("demo-%")) == 40
        assert _count(db, Worker, Worker.id.like("demo-%")) == 20
        assert _count(db, WorkerTeam) == 2
        demo_jobs = Job.id.like("demo-job-%")
        with db.session_factory() as s:
            statuses = set(s.scalars(select(Job.status).where(demo_jobs)))
            phones = list(s.scalars(select(Customer.phone_e164).where(Customer.id.like("demo-%"))))
            partner_phones = list(s.scalars(select(Worker.phone).where(Worker.id.like("demo-%"))))
            heads = set(s.scalars(select(StaffDepartmentAssignment.department).where(
                StaffDepartmentAssignment.is_head.is_(True),
                StaffDepartmentAssignment.staff_id.like("stf-demo-%"))))
        assert statuses == {s.value for s in JobStatus}, "every Instant status has a demo job"
        assert all(p.startswith("+91980000") for p in phones)  # the synthetic test range only
        assert all(p.startswith("980000") for p in partner_phones)
        stuck = _count(db, Job, demo_jobs, Job.status == "ready_for_dispatch", Job.assigned_worker_id.is_(None),
                       Job.priority == "high")
        assert stuck == 2
        assert _count(db, Job, Job.id.like("demo-sched-%"), Job.booking_timing == "scheduled") == 4
        assert _count(db, SosAlert, SosAlert.status == "acknowledged") == 1
        assert _count(db, Incident, Incident.incident_type.in_(("customer_dispute", "scope_dispute"))) == 2
        assert _count(db, RefundRequest, RefundRequest.state == "pending") == 3
        assert _count(db, PayoutBatch, PayoutBatch.state == "pending") == 1
        assert _count(db, MarketingCoupon, MarketingCoupon.id.like("demo-%")) == 2
        assert _count(db, AgencyPerson, AgencyPerson.agency_id == "demo-agency-1") == 3
        assert _count(db, KpiSnapshot) >= 30
        assert _count(db, StaffMember, StaffMember.entra_object_id.like("demo-%")) >= 2 * len(Department)
        assert heads == {d.value for d in Department}, "every department code has a demo head"
        with db.session_factory() as session, session.begin():
            second = demo_seed.seed_demo(session, settings=settings, now=NOW, area_csv=CSV)
        assert second == {}, f"a second run must add nothing, added {second}"
    finally:
        db.dispose()
