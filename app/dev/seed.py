"""DEVELOPMENT SEED DATA ONLY. Run: ``python -m app.dev.seed``

Mirrors the Worker App's mock data (same ids, names, phones and jobs) so
mock and remote modes show the same workers and jobs, and the app's mock
job offers (which point at job-1001/job-1003) still line up. Idempotent:
existing rows with the same ids are updated. Refuses to run in production.
No commercial/earnings values are seeded.

Dev logins (Module 20 dev auth, ENABLE_DEV_AUTH=true):
  vendor   w-1001  phone 9876543210  token dev:w-1001:vendor_worker
  employee w-2002  phone 9123456780  token dev:w-2002:employee

Dev customer accounts (Module 54 intake; the seeded jobs stay unowned):
  active    cust-1001  token dev-customer-account:cust-1001
  inactive  cust-1002  token dev-customer-account:cust-1002
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.config import get_settings
from app.customers.models import Customer
import app.db.models  # noqa: F401  - registers every model on Base.metadata
from app.db.session import Database
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.training.models import WorkerTrainingAssignment
from app.workers.models import Worker


Row = (Worker | Job | JobOffer | WorkerAvailability | WorkerCapacity | WorkerSkill | WorkerQualification
       | WorkerTrainingAssignment | Customer)


def _seed_rows(now: datetime) -> list[Row]:
    def at(days: int, hour: int, minute: int) -> datetime:
        """Local wall-clock time of `now`'s zone, stored as UTC."""
        day = now + timedelta(days=days)
        return day.replace(hour=hour, minute=minute, second=0, microsecond=0).astimezone(UTC)

    workers: list[Row] = [
        Worker(id="w-1001", workforce_type="vendor_worker", name="Ravi Kumar",
               phone="9876543210", service_category="Cleaning", active=True),
        Worker(id="w-2002", workforce_type="employee", name="Anita Sharma",
               phone="9123456780", service_category="Electrical", active=True),
    ]
    jobs: list[Row] = [
        Job(id="job-1001", assigned_worker_id="w-1001", customer_name="Priya Verma",
            service_category="Cleaning", package_name="Deep Home Cleaning",
            instructions="Please bring eco-friendly cleaning supplies.",
            address="12 Lake View Residency, 2nd Floor", area="Koramangala",
            latitude=12.9352, longitude=77.6245, scheduled_at=at(0, 11, 0),
            estimated_duration_minutes=180, priority="normal", status="offered"),
        Job(id="job-1002", assigned_worker_id="w-2002", customer_name="Arjun Nair",
            service_category="Electrical", package_name="Fan & Switchboard Repair",
            instructions="Check the tripping main switch too.",
            address="45 Palm Grove Apartments", area="Indiranagar",
            latitude=12.9719, longitude=77.6412, scheduled_at=at(0, 15, 30),
            estimated_duration_minutes=90, priority="high", status="assigned"),
        Job(id="job-1003", assigned_worker_id="w-1001", customer_name="Fatima Sheikh",
            service_category="AC Servicing", package_name="Split AC Deep Service (1 Unit)",
            instructions="Gate code is 4521.",
            address="7 Garden View Villas", area="Whitefield",
            latitude=12.9698, longitude=77.7500, scheduled_at=at(1, 10, 0),
            estimated_duration_minutes=60, priority="normal", status="offered"),
        Job(id="job-1004", assigned_worker_id="w-2002", customer_name="Rohit Desai",
            service_category="Plumbing", package_name="Bathroom Pipe Fitting",
            instructions=None,
            address="3 Jayanagar 4th Block", area="Jayanagar",
            latitude=12.9250, longitude=77.5938, scheduled_at=at(2, 9, 0),
            estimated_duration_minutes=120, priority="low", status="assigned"),
    ]
    utc_now = now.astimezone(UTC)
    offers: list[Row] = [
        JobOffer(id="offer-1001", job_id="job-1001", worker_id="w-1001",
                 offered_at=utc_now - timedelta(minutes=10), expires_at=utc_now + timedelta(hours=2),
                 status="pending", priority="normal"),
        JobOffer(id="offer-1003", job_id="job-1003", worker_id="w-1001",
                 offered_at=utc_now - timedelta(hours=1), expires_at=utc_now + timedelta(hours=6),
                 status="pending", priority="normal"),
        JobOffer(id="offer-1002", job_id="job-1002", worker_id="w-2002",
                 offered_at=utc_now - timedelta(minutes=30), expires_at=utc_now + timedelta(hours=3),
                 status="pending", priority="high"),
    ]
    # Module 25: one job waiting for dispatch (unassigned, no offer), and the
    # readiness records dispatch reads. Skills/qualifications follow the
    # services each worker already has jobs in.
    jobs.append(
        Job(id="job-1005", assigned_worker_id=None, customer_name="Meera Iyer",
            service_category="Cleaning", package_name="Kitchen Deep Clean",
            instructions=None, address="22 Brigade Road", area="Ashok Nagar",
            latitude=12.9716, longitude=77.6070, scheduled_at=at(1, 14, 0),
            estimated_duration_minutes=120, priority="normal", status="ready_for_dispatch"),
    )
    readiness: list[Row] = [
        WorkerAvailability(worker_id="w-1001", status="available"),
        WorkerAvailability(worker_id="w-2002", status="available"),
        WorkerCapacity(worker_id="w-1001", max_capacity=3),
        WorkerCapacity(worker_id="w-2002", max_capacity=3),
    ]
    for worker_id, service_ids in (("w-1001", ("cleaning", "ac servicing")),
                                   ("w-2002", ("electrical", "plumbing"))):
        for service_id in service_ids:
            key = f"{worker_id}-{service_id.replace(' ', '-')}"
            readiness.append(WorkerSkill(id=f"skill-{key}", worker_id=worker_id, service_id=service_id,
                                         level="intermediate", status="active"))
            readiness.append(WorkerQualification(id=f"qual-{key}", worker_id=worker_id, service_id=service_id,
                                                 status="approved", approved_at=utc_now))
    # Module 28: one not-yet-started course each, for a service the worker
    # is not yet qualified in (passing it is what approves that service).
    training: list[Row] = [
        WorkerTrainingAssignment(id=f"training-{worker_id}-{course_id}", worker_id=worker_id, course_id=course_id,
                                 service_id=service_id, status="not_started", progress_percent=0,
                                 assigned_at=utc_now, started_at=None, completed_at=None, assessment_ready_at=None)
        for worker_id, course_id, service_id in (("w-1001", "course-electrical-safety", "electrical"),
                                                 ("w-2002", "course-cleaning-sop", "cleaning"))
    ]
    # Module 54: test customer accounts (no job is assigned to them).
    customers: list[Row] = [
        Customer(id="cust-1001", name="Test Customer", active=True),
        Customer(id="cust-1002", name="Inactive Test Customer", active=False),
    ]
    return workers + jobs + offers + readiness + training + customers


def seed(session: Session, now: datetime | None = None) -> None:
    """Upsert the development rows. `now` must be timezone-aware."""
    now = now or datetime.now().astimezone()
    for row in _seed_rows(now):
        session.merge(row)
        session.flush()  # workers, then jobs, then offers (FKs)


def main() -> None:
    settings = get_settings()
    if settings.app_env == "production":
        raise SystemExit("Refusing to seed development data when APP_ENV=production.")
    database = Database(settings.database_url)
    with database.session_factory() as session, session.begin():
        seed(session)
    database.dispose()
    print("Seeded dev workers w-1001, w-2002 (+ availability, capacity, skills, qualifications, training); "
          "jobs job-1001..1005 (job-1005 ready for dispatch); offers offer-1001..1003; "
          "customers cust-1001 (active), cust-1002 (inactive).")


if __name__ == "__main__":
    main()
