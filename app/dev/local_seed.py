"""LOCAL PROFILE SEED (T-M1b, development only). Run: ``python -m app.dev.local_seed [--area-csv PATH]``

What the Admin console and the app previews need on a fresh local database:

- Local staff (tenant `local-dev`, see `app/auth/local_staff.py`), one per P4 role plus a second department head, so the
  two-person rules can be exercised with two different people. The login key is the staff key below.
- Two customers for the dev customer token `dev-customer-account:<id>`: `cust-1` and `cust-2`.
- The Partner app's dev workers `w-1001` (`dev:w-1001:vendor_worker`) and `w-2002` (`dev:w-2002:employee`) with their
  sample jobs, from `app.dev.seed` (also the dev customer accounts `cust-1001` and `cust-1002`).
- The per-pincode service-area table from the owner's area list (SHA-256 checked, audited, loaded once).

Idempotent: what exists is left alone; a second run changes nothing. Refuses to run in production, without
`STAFF_AUTH_PROVIDER=local`, and (T2-M3, finding F4) against a database that is not on a loopback host. It touches only the database `DATABASE_URL` names (the local development container)."""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.models  # noqa: F401  - registers every model on Base.metadata
from app.auth.local_staff import LOCAL_TENANT
from app.core.config import get_settings
from app.customers.models import Customer
from app.db.session import Database
from app.dev.seed import seed as dev_seed
from app.gates.pincodes import WorkerServicePincode
from app.service_area.status_models import ServiceAreaPincode
from app.territories.models import ServiceTerritory
from app.service_area.table import load_service_area_table, seed_service_area_table
from app.staff.models import Department, StaffMember, StaffRole, StaffRoleGrant
from app.staff.service import assign_department

# staff key -> P4 role. Two department heads: the second person for two-person approvals.
LOCAL_STAFF: dict[str, StaffRole] = {
    "cs1": StaffRole.CS, "cm1": StaffRole.CM, "pm1": StaffRole.PM, "bo1": StaffRole.BO, "io1": StaffRole.IO,
    "qr1": StaffRole.QR, "vo1": StaffRole.VO, "tr1": StaffRole.TR, "fo1": StaffRole.FO, "fa1": StaffRole.FA,
    "dh1": StaffRole.DH, "dh2": StaffRole.DH, "pa1": StaffRole.PA, "sa1": StaffRole.SA, "au1": StaffRole.AU,
    "oc1": StaffRole.OC,
    "vt1": StaffRole.VO,  # also holds TR (EXTRA_GRANTS): the E2E proof shows the three-person rule with one person in two roles
}
EXTRA_GRANTS: dict[str, tuple[StaffRole, ...]] = {"vt1": (StaffRole.TR,)}
LOCAL_CUSTOMERS = {"cust-1": "Local Customer One", "cust-2": "Local Customer Two"}
# Synthetic, never a real number: the SOS contact reveal (E-105) needs a customer phone to show.
LOCAL_CUSTOMER_PHONES = {"cust-1": "+919000000031", "cust-2": "+919000000032"}
DEFAULT_AREA_CSV = Path(__file__).resolve().parents[3].parent / "00_PROJECT_DOCUMENTATION" / "VIZAG_SERVICE_AREAS_v1.csv"


def seed_local(session: Session, *, area_csv: Path | None, now: datetime) -> dict[str, int]:
    added = {"staff": 0, "grants": 0, "customers": 0, "pincodes": 0}
    for key, role in LOCAL_STAFF.items():
        member = session.scalar(select(StaffMember).where(StaffMember.entra_tenant_id == LOCAL_TENANT,
                                                          StaffMember.entra_object_id == key))
        if member is None:
            member = StaffMember(id=f"stf-local-{key}", entra_tenant_id=LOCAL_TENANT, entra_object_id=key,
                                 display_name=f"Local {role.value.upper()} ({key})", active=True)
            session.add(member)
            session.flush()
            added["staff"] += 1
        for granted in (role, *EXTRA_GRANTS.get(key, ())):
            if session.scalar(select(StaffRoleGrant).where(StaffRoleGrant.staff_id == member.id,
                                                           StaffRoleGrant.role == granted.value)) is None:
                session.add(StaffRoleGrant(id=f"grant-local-{key}-{granted.value}", staff_id=member.id,
                                           role=granted.value, granted_by="local seed"))
                added["grants"] += 1
    # Department heads (OPEN-T2-5/6): a DH acts only for a department they head. dh1 heads Instant Ops (D4); dh2 heads D4
    # and Booking & Service Operations (D3), so the two-person pincode flows work for both models with two people.
    for key, department in (("dh1", Department.D4), ("dh2", Department.D4), ("dh2", Department.D3),
                            ("dh2", Department.D7)):  # D7 = Payments & Finance: refund and payout decisions
        member = session.scalar(select(StaffMember).where(StaffMember.entra_tenant_id == LOCAL_TENANT,
                                                          StaffMember.entra_object_id == key))
        if member is not None and assign_department(session, member, department, head=True, granted_by="local seed"):
            added["head_assignments"] = added.get("head_assignments", 0) + 1
    for customer_id, name in LOCAL_CUSTOMERS.items():
        existing = session.get(Customer, customer_id)
        if existing is None:
            session.add(Customer(id=customer_id, name=name, active=True, phone_e164=LOCAL_CUSTOMER_PHONES[customer_id]))
            added["customers"] += 1
        elif existing.phone_e164 is None:
            existing.phone_e164 = LOCAL_CUSTOMER_PHONES[customer_id]  # an earlier seed had no phone
    if area_csv is not None and not session.scalar(select(func.count()).select_from(ServiceAreaPincode)):
        added["pincodes"] = seed_service_area_table(session, load_service_area_table(area_csv),
                                                    actor="local-seed", now=now)
    # One active service territory per pincode (`T-<pincode>`): the boundary config of the local profile
    # (`_local\scripts\make_local_service_area.py`) names them, and a booking is accepted only into an active territory.
    for pincode in session.scalars(select(ServiceAreaPincode.pincode).order_by(ServiceAreaPincode.pincode)).all():
        code = f"T-{pincode}"
        if session.scalar(select(ServiceTerritory.id).where(ServiceTerritory.code == code)) is None:
            session.add(ServiceTerritory(id=f"terr-{pincode}", name=f"Local territory {pincode}", code=code, active=True))
            added["territories"] = added.get("territories", 0) + 1
    # The Partner app's dev workers and the jobs of `app.dev.seed` (tokens `dev:w-1001:vendor_worker`,
    # `dev:w-2002:employee`); idempotent (rows with the same ids are updated).
    dev_seed(session, now=now)
    session.flush()
    # T-M2b: the Partner app's dev workers carry what the MVP gates would have given them: an approved service pincode for
    # every Instant-servable pincode and an active subscription, so dispatch (which filters by both while the gates are
    # enforced) can offer them jobs. Partners created through the onboarding journey earn the same rows from the gates.
    from app.gates.models import WorkerSubscription
    from app.gates.service import grant_pincodes
    from app.service_area.status_models import AreaStatus
    from app.workers.models import Worker

    servable = list(session.scalars(select(ServiceAreaPincode.pincode).where(
        ServiceAreaPincode.instant_status.in_((AreaStatus.PILOT.value, AreaStatus.LIVE.value)))
        .order_by(ServiceAreaPincode.pincode)))
    for worker_id in ("w-1001", "w-2002"):
        if session.get(Worker, worker_id) is None:
            continue
        before = session.scalar(select(func.count()).select_from(WorkerServicePincode)
                                .where(WorkerServicePincode.worker_id == worker_id)) or 0
        grant_pincodes(session, worker_id, servable, "local seed", now)
        if len(servable) - before > 0:
            added["service_pincodes"] = added.get("service_pincodes", 0) + len(servable) - before
        if session.get(WorkerSubscription, f"sub-local-{worker_id}") is None:
            session.add(WorkerSubscription(id=f"sub-local-{worker_id}", auth_subject=f"local-seed-{worker_id}",
                                           worker_id=worker_id, plan="solo", status="active", expires_at=None,
                                           created_at=now, updated_at=now))
            added["subscriptions"] = added.get("subscriptions", 0) + 1
    session.flush()
    return added


LOOPBACK_DATABASE_HOSTS = ("127.0.0.1", "localhost", "::1")


def database_is_loopback(url: str) -> bool:
    """T2-M3 / finding F4: True for a database on a loopback host (or a local SQLite file). A URL that cannot be
    parsed, a host-less server URL (socket / default host) or any other host is refused."""
    try:
        parsed = make_url(url)
    except Exception:  # noqa: BLE001 - never echo the URL
        return False
    if parsed.get_backend_name() == "sqlite":
        return True
    return (parsed.host or "").strip().lower().strip("[]") in LOOPBACK_DATABASE_HOSTS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.dev.local_seed", description=__doc__.split("\n")[0])
    parser.add_argument("--area-csv", type=Path, default=DEFAULT_AREA_CSV,
                        help="the owner's area list (default: 00_PROJECT_DOCUMENTATION/VIZAG_SERVICE_AREAS_v1.csv)")
    args = parser.parse_args(argv)
    settings = get_settings()
    if settings.app_env == "production" or settings.staff_auth_provider != "local":
        print("Refused: the local seed runs only with APP_ENV=development/test and STAFF_AUTH_PROVIDER=local.",
              file=sys.stderr)
        return 2
    if not database_is_loopback(settings.database_url):  # T2-M3 / finding F4
        print("Refused: the local seed writes staff grants (incl. SA) and runs only against a loopback database "
              "(127.0.0.1, localhost or ::1).", file=sys.stderr)
        return 2
    database = Database(settings.database_url)
    try:
        with database.session_factory() as session, session.begin():
            added = seed_local(session, area_csv=args.area_csv, now=datetime.now(UTC))
    finally:
        database.dispose()
    print("local seed: " + ", ".join(f"{n} {k} added" for k, n in added.items()))
    print("staff keys: " + ", ".join(LOCAL_STAFF))
    return 0


if __name__ == "__main__":
    sys.exit(main())
