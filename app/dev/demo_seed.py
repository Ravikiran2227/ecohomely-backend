"""LOCAL DEMO SEED (Session T, 20 Nov 2026; owner request "a realistic demo"). DEVELOPMENT ONLY.

    python -m app.dev.demo_seed            (after loading _local\\scripts\\local_profile_05.ps1)

Fills the local database with a realistic, fully SYNTHETIC picture for the Admin console and the app previews:
~40 customers and 20 partners (14 Solo, 2 Teams of 3) with names from a fixed synthetic list and +91980000xxxx
numbers, Wave 1 pincodes, the real Instant service and packages (Bathroom Cleaning), Instant jobs in every status
(2 stuck in dispatch, 1 SOS acknowledged), scheduled jobs, Regular read-model bookings, tickets with an SLA spread,
2 disputes, refunds waiting for approval, a prepared payout batch, ToLet listings, 2 coupons, referrals, an agency
with 3 people, social calendar entries, 3 content banners, staff for every department code with roles, and 30 days
of KPI snapshots.

Safety (same rules as `app.dev.local_seed`, plus the local profile): refused with APP_ENV=production, without
STAFF_AUTH_PROVIDER=local, without ENABLE_DEV_AUTH=true, or against a database that is not on a loopback host. It
runs the local seed first (staff keys, pincodes, territories) and then adds only rows whose ids start with `demo-`
(integer-keyed rows are matched on a `demo` natural key). Idempotent: a second run adds nothing. Nothing is sent and
no provider is called; every amount comes from the code's price book / fee table (PROVISIONAL test values).

Every name, phone number, address and amount here is synthetic. Numbers are +91 980000 1xxx (customers) and
+91 980000 2xxx (partners), the project's synthetic test range (G7)."""

import argparse
import hashlib
import random
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

import app.db.models  # noqa: F401  - registers every model on Base.metadata
from app.auth.local_staff import LOCAL_TENANT
from app.core.config import get_settings
from app.db.session import Database
from app.dev.local_seed import DEFAULT_AREA_CSV, database_is_loopback, seed_local

IST = __import__("zoneinfo").ZoneInfo("Asia/Kolkata")
SEED = 20261120  # fixed: the same database content on every machine
GST_BPS = 1800

CUSTOMER_NAMES = (
    "Aarav Sharma", "Ananya Reddy", "Vihaan Rao", "Diya Naidu", "Arjun Varma", "Isha Patnaik", "Kabir Menon",
    "Meera Iyer", "Rohan Pillai", "Saanvi Kumar", "Aditya Raju", "Kavya Srinivas", "Krishna Murthy", "Lakshmi Devi",
    "Nikhil Chowdary", "Pooja Gupta", "Rahul Prasad", "Sneha Joshi", "Tarun Bhat", "Uma Shankar", "Varun Nair",
    "Yamini Rao", "Harsha Vardhan", "Divya Teja", "Manoj Kumar", "Swathi Priya", "Ravi Teja", "Bhavana Reddy",
    "Siddharth Das", "Anjali Mishra", "Gopal Krishna", "Hema Latha", "Karthik Subramanian", "Nandini Rao",
    "Prakash Babu", "Revathi Naidu", "Suresh Kumar", "Tejaswini Rao", "Venkat Raman", "Zoya Khan",
)
PARTNER_NAMES = (
    "Ramesh Babu", "Sita Kumari", "Appa Rao", "Durga Prasad", "Lakshmana Rao", "Padma Devi", "Satyanarayana M",
    "Kumari Lata", "Srinivas Rao", "Jyothi B", "Nageswara Rao", "Sunitha K", "Venkatesh P", "Rani Devi",
    "Chinna Rao", "Mahalakshmi S", "Raju Naik", "Bhagya Lakshmi", "Simhachalam G", "Annapurna V",
)
STAFF_NAMES = (
    "Asha Verma", "Bharat Rao", "Chitra Nair", "Deepak Jain", "Esha Kapoor", "Farhan Ali", "Gayatri Rao",
    "Hari Prasad", "Indira Menon", "Jagadeesh K", "Kiran Reddy", "Leela Krishnan", "Mohan Das", "Neha Saxena",
    "Omkar Patil", "Pallavi Rao", "Qadir Hussain", "Radhika Iyer", "Sanjay Mehta", "Tanvi Shah", "Uday Kiran",
    "Vandana Rao", "Wasim Akhtar", "Yashwant Rao", "Zara Fernandes", "Abhinav Gupta", "Bindu Madhavi",
    "Chandra Sekhar", "Dhanya Pillai", "Eshwar Rao", "Girish Babu", "Harini Devi",
)
STREETS = ("Beach Road", "Dwaraka Nagar Main Road", "Siripuram Junction", "Asilmetta Road", "MVP Colony Sector 4",
           "Seethammadhara Road", "Akkayyapalem Highway", "Daba Gardens", "Waltair Uplands", "Rama Talkies Road")
PACKAGES = (("bathroom-basic", "Basic Bathroom Cleaning", 60), ("bathroom-full-deep", "Full Deep Bathroom Cleaning", 120),
            ("bathroom-heavy-duty", "Heavy-Duty Bathroom Cleaning", 180))
PROFESSIONS = ("Plumber", "Electrician", "Carpenter", "AC Technician", "Painter", "Pest Control")

# Department code -> (roles of the officers, staff count). Every department code the backend knows gets a head (DH)
# plus its officers. D5 and D6 have no role of their own, so they get a head only.
DEPARTMENT_STAFF: dict[str, tuple[str, ...]] = {
    "D1": ("cm",), "D2": ("pm",), "D3": ("bo",), "D4": ("io", "oc"), "D5": (), "D6": (), "D7": ("fo", "fa"), "D8": ("mk",),
    "D9": ("cs", "cs"), "D10": ("qr",), "D11": ("vo", "tr"), "D12": ("pa", "sa", "au"), "D13": ("sm",),
    "D14": ("co",),
}

# Every Instant status, with how many demo jobs sit in it (cancellations and completions carry more detail).
JOB_PLAN: tuple[tuple[str, int], ...] = (
    ("payment_pending", 2), ("requested", 1), ("validated", 1), ("ready_for_dispatch", 3), ("offered", 1),
    ("assigned", 1), ("accepted", 2), ("en_route", 2), ("arrived", 1), ("scope_confirmed", 1), ("in_progress", 2),
    ("checklist_completed", 1), ("evidence_submitted", 1), ("customer_confirmation", 1), ("quality_review", 2),
    ("re_clean_required", 1), ("quality_passed", 1), ("completed", 8), ("cancelled", 4), ("no_show", 1),
)
ASSIGNED_STATES = {"assigned", "accepted", "en_route", "arrived", "scope_confirmed", "in_progress",
                   "checklist_completed", "evidence_submitted", "customer_confirmation", "quality_review",
                   "re_clean_required", "quality_passed", "completed", "no_show"}
ARRIVED_STATES = {"arrived", "scope_confirmed", "in_progress", "checklist_completed", "evidence_submitted",
                  "customer_confirmation", "quality_review", "re_clean_required", "quality_passed", "completed"}
SCOPED_STATES = ARRIVED_STATES - {"arrived"}
STARTED_STATES = SCOPED_STATES - {"scope_confirmed"}
CHECKLIST_STATES = STARTED_STATES - {"in_progress"}
EVIDENCE_STATES = CHECKLIST_STATES - {"checklist_completed"}


def refusal(settings: Any) -> str | None:
    """Why the demo seed must not run here, or None. Local profile only: never production, local staff sign-in,
    dev auth on, and a loopback database."""
    if settings.app_env == "production":
        return "APP_ENV=production"
    if settings.staff_auth_provider != "local":
        return "STAFF_AUTH_PROVIDER is not local (the local profile only)"
    if not getattr(settings, "enable_dev_auth", False):
        return "ENABLE_DEV_AUTH is not true (the local profile only)"
    if not database_is_loopback(settings.database_url):
        return "the database is not on a loopback host (127.0.0.1, localhost or ::1)"
    return None


class Seeder:
    def __init__(self, session: Session, now: datetime, settings: Any) -> None:
        self.s, self.now, self.settings = session, now, settings
        self.rng = random.Random(SEED)
        self.added: dict[str, int] = {}

    # --- plumbing -----------------------------------------------------------------------------------------------
    def once(self, model: Any, key: Any, label: str, /, **values: Any) -> Any:
        row = self.s.get(model, key)
        if row is None:
            row = model(**values)
            self.s.add(row)
            self.s.flush()
            self.added[label] = self.added.get(label, 0) + 1
        return row

    def once_where(self, model: Any, label: str, where: tuple[Any, ...], /, **values: Any) -> Any:
        row = self.s.scalar(select(model).where(*where).limit(1))
        if row is None:
            row = model(**values)
            self.s.add(row)
            self.s.flush()
            self.added[label] = self.added.get(label, 0) + 1
        return row

    def ago(self, **kw: float) -> datetime:
        return self.now - timedelta(**kw)

    def ahead(self, **kw: float) -> datetime:
        return self.now + timedelta(**kw)

    # --- people -------------------------------------------------------------------------------------------------
    def staff(self) -> None:
        from app.staff.models import Department, StaffMember, StaffRoleGrant
        from app.staff.service import assign_department

        names = iter(STAFF_NAMES)
        self.staff_ids: dict[str, str] = {}  # "<dept>-<role>[n]" -> staff member id
        for dept, roles in DEPARTMENT_STAFF.items():
            for n, role in enumerate(("dh", *roles)):
                key = f"demo-{dept.lower()}-{role}{n}"
                member = self.once_where(StaffMember, "staff", (StaffMember.entra_tenant_id == LOCAL_TENANT,
                                                                StaffMember.entra_object_id == key),
                                         id=f"stf-{key}", entra_tenant_id=LOCAL_TENANT, entra_object_id=key,
                                         display_name=f"{next(names)} ({role.upper()}, {dept})", active=True)
                self.once_where(StaffRoleGrant, "staff_grants", (StaffRoleGrant.staff_id == member.id,
                                                                 StaffRoleGrant.role == role),
                                id=f"grant-{key}", staff_id=member.id, role=role, granted_by="demo seed")
                if assign_department(self.s, member, Department(dept), head=(role == "dh"), granted_by="demo seed"):
                    self.added["department_assignments"] = self.added.get("department_assignments", 0) + 1
                self.staff_ids.setdefault(f"{dept}-{role}", member.id)

    def sid(self, dept: str, role: str) -> str:
        return self.staff_ids[f"{dept}-{role}"]

    def pincodes(self) -> None:
        from app.service_area.status_models import AreaStatus, ServiceAreaPincode

        rows = list(self.s.scalars(select(ServiceAreaPincode).where(ServiceAreaPincode.instant_status.in_(
            (AreaStatus.PILOT.value, AreaStatus.LIVE.value))).order_by(ServiceAreaPincode.pincode)))
        if not rows:
            raise RuntimeError("No Wave 1 (pilot/live) pincode: run `python -m app.dev.local_seed` with the area list.")
        self.pins = [(r.pincode, (r.area_names or [f"Area {r.pincode}"])[0]) for r in rows]

    def place(self, n: int) -> tuple[str, str, str, float, float]:
        pin, area = self.pins[n % len(self.pins)]
        lat = 17.68 + (n % 9) * 0.006
        lon = 83.21 + (n % 7) * 0.007
        return pin, area, f"{10 + n} {STREETS[n % len(STREETS)]}", round(lat, 5), round(lon, 5)

    def customers(self) -> None:
        from app.customers.models import Customer

        self.cust = []
        for n, name in enumerate(CUSTOMER_NAMES, 1):
            cid = f"demo-cust-{n:02d}"
            self.once(Customer, cid, "customers", id=cid, name=name, active=n != 40,
                      phone_e164=f"+91980000{1000 + n}")
            self.cust.append((cid, name))

    def partners(self) -> None:
        from app.availability.models import WorkerAvailability, WorkerCapacity
        from app.eligibility.models import WorkerQualification, WorkerSkill
        from app.gates.models import WorkerGateDecision, WorkerSubscription
        from app.gates.service import grant_pincodes
        from app.teams.models import WorkerTeam, WorkerTeamMember
        from app.workers.models import Worker

        self.workers: list[str] = []
        pins = [p for p, _ in self.pins]
        deciders = {1: ("D2", "pm"), 3: ("D11", "vo"), 5: ("D11", "tr"), 6: ("D4", "io")}
        for n, name in enumerate(PARTNER_NAMES, 1):
            wid, subject = f"demo-w-{n:02d}", f"uid-demo-p{n:02d}"
            self.once(Worker, wid, "partners", id=wid, workforce_type="vendor_worker", name=name,
                      phone=f"980000{2000 + n}", service_category="Bathroom Cleaning", active=n not in (19, 20),
                      auth_provider="firebase", auth_subject=subject)
            self.workers.append(wid)
            status = "available" if n % 4 else ("on_break" if n % 8 else "unavailable")
            self.once(WorkerAvailability, wid, "availability", worker_id=wid, status=status)
            self.once(WorkerCapacity, wid, "capacity", worker_id=wid, max_capacity=2 + n % 2)
            self.once(WorkerSkill, f"skill-{wid}", "skills", id=f"skill-{wid}", worker_id=wid,
                      service_id="bathroom cleaning", level=("basic", "intermediate", "advanced")[n % 3], status="active")
            self.once(WorkerQualification, f"qual-{wid}", "qualifications", id=f"qual-{wid}", worker_id=wid,
                      service_id="bathroom cleaning", status="approved", approved_at=self.ago(days=40 - n))
            grant_pincodes(self.s, wid, pins[: 3 + n % 5], "demo seed", self.now)
            for gate, (dept, role) in deciders.items():
                if n in (19, 20) and gate == 6:
                    continue  # two partners verified and trained, not yet activated
                self.once_where(WorkerGateDecision, "gate_decisions", (WorkerGateDecision.auth_subject == subject,
                                                                        WorkerGateDecision.gate == gate),
                                auth_subject=subject, gate=gate, outcome="passed", decided_by=self.sid(dept, role),
                                role=role, reason_code="demo", decided_at=self.ago(days=45 - n, hours=-gate))
            team_owner = n in (15, 18)
            plan, sub_status = ("team" if team_owner else "solo"), ("trial" if n in (6, 12) else "active")
            self.once(WorkerSubscription, f"sub-{wid}", "subscriptions", id=f"sub-{wid}", auth_subject=subject,
                      worker_id=wid, plan=plan, status=sub_status, created_at=self.ago(days=30), updated_at=self.ago(days=1),
                      trial_started_at=self.ago(days=3) if sub_status == "trial" else None,
                      trial_ends_at=self.ahead(days=4) if sub_status == "trial" else None,
                      period_start=self.ago(days=20) if sub_status == "active" else None,
                      expires_at=self.ahead(days=10) if sub_status == "active" else None)
        # Two Teams: owner 15 with members 16, 17; owner 18 with members 19 (not yet active), 20 (not yet active).
        for owner, members in ((15, (16, 17)), (18, (19, 20))):
            tid, osub = f"demo-team-{owner:02d}", f"uid-demo-p{owner:02d}"
            self.once(WorkerTeam, tid, "teams", id=tid, owner_subject=osub, created_at=self.ago(days=20),
                      updated_at=self.ago(days=20))
            for m in (owner, *members):
                mid = f"demo-tm-{m:02d}"
                self.once(WorkerTeamMember, mid, "team_members", id=mid, team_id=tid, auth_subject=f"uid-demo-p{m:02d}",
                          role="owner" if m == owner else "member", status="active", joined_at=self.ago(days=19))

    # --- Instant jobs -------------------------------------------------------------------------------------------
    def jobs(self) -> None:
        from app.jobs.models import Job
        from app.offers.models import JobOffer
        from app.payments.models import Payment
        from app.pricing.price_book import PRICE_BOOK_VERSION, price_for, quote

        self.jobs_by_status: dict[str, list[str]] = {}
        n = 0
        solo = [w for i, w in enumerate(self.workers, 1) if i <= 14 or i in (15, 18)]
        for status, count in JOB_PLAN:
            for k in range(count):
                n += 1
                jid = f"demo-job-{n:03d}"
                self.jobs_by_status.setdefault(status, []).append(jid)
                cid, cname = self.cust[n % 39]
                pin, area, address, lat, lon = self.place(n)
                pkg_id, pkg_name, minutes = PACKAGES[n % 3]
                q = quote(price_for(pkg_id, 1), 1, GST_BPS)
                worker = solo[n % len(solo)] if status in ASSIGNED_STATES else None
                if status == "completed":  # the first five finish in the closed week (payout batch), the rest now
                    when = self.ago(days=8 + k % 3, hours=2) if k < 5 else self.ago(days=1 + k % 2, hours=3)
                elif status in ("cancelled", "no_show"):
                    when = self.ago(days=2, hours=k)
                elif status == "ready_for_dispatch" and k < 2:
                    when = self.ago(hours=3 + k)  # STUCK: waiting for a partner far beyond the 10-minute target
                else:
                    when = self.ago(minutes=20 + 15 * n % 200)
                scheduled_at = when + timedelta(hours=2) if status not in ("payment_pending", "requested") else self.ahead(hours=2)
                cancelled = status == "cancelled"
                values: dict[str, Any] = dict(
                    id=jid, assigned_worker_id=worker, customer_name=cname, service_category="Bathroom Cleaning",
                    package_name=pkg_name, instructions=("Please use the side entrance." if n % 5 == 0 else None),
                    address=address, area=area, latitude=lat, longitude=lon, scheduled_at=scheduled_at,
                    estimated_duration_minutes=minutes, priority="high" if status == "ready_for_dispatch" and k < 2 else "normal",
                    status=status, territory_id=f"terr-{pin}", customer_id=cid, service_pincode=pin, booking_timing="asap",
                    package_id=pkg_id, package_version=1, quantity=1, price_book_version=PRICE_BOOK_VERSION,
                    price_status=q.price_status, subtotal_minor=q.subtotal_minor, gst_rate_bps=GST_BPS,
                    gst_minor=q.gst_minor, total_minor=q.total_minor, advance_minor=q.advance_minor,
                    balance_minor=q.balance_minor, price_currency=q.currency,
                    arrived_at=when + timedelta(minutes=30) if status in ARRIVED_STATES else None,
                    arrival_latitude=lat if status in ARRIVED_STATES else None,
                    arrival_longitude=lon if status in ARRIVED_STATES else None,
                    arrival_accuracy_meters=12.0 if status in ARRIVED_STATES else None,
                    scope_confirmed_at=when + timedelta(minutes=40) if status in SCOPED_STATES else None,
                    checklist_completed_at=when + timedelta(minutes=50 + minutes) if status in CHECKLIST_STATES else None,
                    evidence_submitted_at=when + timedelta(minutes=55 + minutes) if status in EVIDENCE_STATES else None,
                    cancelled_at=when if cancelled else None,
                    cancellation_reason=("changed_mind", "schedule_conflict", "found_alternative", "price")[k] if cancelled else None,
                    cancelled_by_type=("customer", "customer", "operations", "system")[k] if cancelled else None,
                    no_show_at=when + timedelta(minutes=45) if status == "no_show" else None,
                    created_at=when, updated_at=when)
                self.once(Job, jid, "instant_jobs", **values)
                # Payments: the advance (and, from scope confirmation, the balance) at the price-book split.
                unpaid = status == "payment_pending" or (cancelled and k == 3)
                adv_status = "created" if status == "payment_pending" else ("cancelled" if unpaid else "captured")
                self._payment(Payment, jid, "advance", q.advance_minor, adv_status, when)
                if status in SCOPED_STATES:
                    self._payment(Payment, jid, "balance", q.balance_minor,
                                  "created" if status == "scope_confirmed" else "captured", when + timedelta(minutes=41))
                if status == "offered":
                    self.once(JobOffer, f"demo-offer-{jid}", "offers", id=f"demo-offer-{jid}", job_id=jid,
                              worker_id=solo[0], offered_at=self.ago(minutes=2), expires_at=self.ahead(minutes=3),
                              status="pending", priority="normal")
        self._scheduled(Job, Payment, quote, price_for, PRICE_BOOK_VERSION)

    def _payment(self, Payment: Any, jid: str, kind: str, amount: int, status: str, at: datetime) -> None:
        pid = f"demo-pay-{jid}-{kind}"
        captured = status == "captured"
        self.once(Payment, pid, "payments", id=pid, job_id=jid, kind=kind, sequence=1, provider="mock",
                  provider_order_id=f"order_demo_{jid}_{kind}", receipt=f"rcpt_demo_{jid}_{kind}", amount_minor=amount,
                  currency="INR", status=status, provider_payment_id=f"pay_demo_{jid}_{kind}" if captured else None,
                  captured_at=at + timedelta(minutes=1) if captured else None, refunded_minor=0,
                  expires_at=(self.ahead(minutes=12) if status == "created" else at + timedelta(minutes=15)),
                  created_at=at, updated_at=at)

    def _scheduled(self, Job: Any, Payment: Any, quote: Any, price_for: Any, version: str) -> None:
        """Scheduled bookings: paid and held until 24 h before the start (S1-T2), 2 to 9 days ahead."""
        for k, days in enumerate((2, 3, 5, 9)):
            n = 100 + k
            jid = f"demo-sched-{k + 1:02d}"
            cid, cname = self.cust[(7 * k + 3) % 39]
            pin, area, address, lat, lon = self.place(n)
            pkg_id, pkg_name, minutes = PACKAGES[k % 3]
            q = quote(price_for(pkg_id, 1), 1, GST_BPS)
            start = datetime.combine((self.now + timedelta(days=days)).astimezone(IST).date(), time(10 + k, 0), IST)
            when = self.ago(hours=6 + k)
            self.once(Job, jid, "scheduled_jobs", id=jid, customer_name=cname, service_category="Bathroom Cleaning",
                      package_name=pkg_name, instructions=None, address=address, area=area, latitude=lat,
                      longitude=lon, scheduled_at=start.astimezone(UTC), estimated_duration_minutes=minutes,
                      priority="normal", status="validated" if k % 2 else "requested", territory_id=f"terr-{pin}",
                      customer_id=cid, service_pincode=pin, booking_timing="scheduled", package_id=pkg_id,
                      package_version=1, quantity=1, price_book_version=version, price_status=q.price_status,
                      subtotal_minor=q.subtotal_minor, gst_rate_bps=GST_BPS, gst_minor=q.gst_minor,
                      total_minor=q.total_minor, advance_minor=q.advance_minor, balance_minor=q.balance_minor,
                      price_currency=q.currency, created_at=when, updated_at=when)
            self._payment(Payment, jid, "advance", q.advance_minor, "captured", when)

    def sos_and_disputes(self) -> None:
        from app.incidents.models import Incident, IncidentEvent
        from app.jobs.models import Job
        from app.sos.models import SosAlert, SosNote

        jid = self.jobs_by_status["en_route"][0]
        job = self.s.get(Job, jid)
        sos = self.once_where(SosAlert, "sos", (SosAlert.job_id == jid,), job_id=jid, reporter_type="customer",
                              reporter_id=job.customer_id, worker_id=job.assigned_worker_id, latitude=job.latitude,
                              longitude=job.longitude, note="Customer pressed SOS: partner vehicle breakdown nearby",
                              status="acknowledged", created_at=self.ago(minutes=18), acknowledged_at=self.ago(minutes=16),
                              acknowledged_by=self.sid("D4", "oc"))
        self.once_where(SosNote, "sos_notes", (SosNote.sos_id == sos.id,), sos_id=sos.id, author=self.sid("D4", "oc"),
                        body="Called the customer back; partner safe, arriving 15 minutes late.",
                        created_at=self.ago(minutes=14))
        for k, (jid, kind, sev, status) in enumerate((
                (self.jobs_by_status["quality_review"][0], "customer_dispute", "medium", "reported"),
                (self.jobs_by_status["completed"][6], "scope_dispute", "high", "acknowledged"))):
            job = self.s.get(Job, jid)
            iid = f"demo-dispute-{k + 1}"
            self.once(Incident, iid, "disputes", id=iid, worker_id=job.assigned_worker_id, job_id=jid,
                      incident_type=kind, severity=sev, status=status,
                      title=("Customer disputes the finish" if k == 0 else "Extra tiles cleaned, scope disagreement"),
                      description=("Customer says the floor corners were not cleaned." if k == 0 else
                                   "Partner cleaned the balcony tiles on request; customer disputes the extra item."),
                      idempotency_key=f"demo-dispute-{k + 1}", request_fingerprint=hashlib.sha256(iid.encode()).hexdigest(),
                      created_at=self.ago(hours=5 + k), updated_at=self.ago(hours=4 + k),
                      acknowledged_at=self.ago(hours=4) if status == "acknowledged" else None)
            self.once_where(IncidentEvent, "dispute_events", (IncidentEvent.incident_id == iid,), incident_id=iid,
                            event_type="reported", actor_type="worker", actor_id=job.assigned_worker_id,
                            created_at=self.ago(hours=5 + k))

    def refunds(self) -> None:
        from app.payments.models import Payment
        from app.refunds.models import RefundRequest

        for k, jid in enumerate(self.jobs_by_status["cancelled"][:3]):
            pay = self.s.get(Payment, f"demo-pay-{jid}-advance")
            rid = f"demo-refund-{k + 1}"
            self.once(RefundRequest, rid, "refund_requests_pending", id=rid, payment_id=pay.id, job_id=jid,
                      amount_minor=pay.amount_minor if k < 2 else pay.amount_minor // 2,
                      reason=("cancellation", "cancellation", "service_issue")[k],
                      note="Waiting for the finance approver (two-person rule).", state="pending",
                      requested_by=self.sid("D9", "cs") if k != 1 else self.sid("D7", "fo"),
                      requested_role="cs" if k != 1 else "fo", requested_at=self.ago(hours=10 - 3 * k))

    def tickets(self) -> None:
        from app.support.models import SupportTicket, TicketMessage

        # (category, hours since created, first-response target h, resolution target h, state): breached, due
        # soon, answered, resolved; the SLA board shows the spread.
        plan = (("booking", 30, 4, 24, "open"), ("payment", 6, 4, 24, "open"), ("refund", 3.5, 4, 48, "open"),
                ("safety", 0.2, 0.25, 4, "open"), ("partner_conduct", 26, 4, 24, "pending"),
                ("account", 2, 4, 24, "pending"), ("booking", 50, 4, 24, "resolved"), ("payment", 1, 4, 24, "open"),
                ("other", 72, 8, 72, "closed"), ("customer_conduct", 5, 4, 24, "open"),
                ("mpin_reset", 0.5, 2, 8, "open"), ("refund", 20, 4, 48, "resolved"))
        for k, (cat, age, frt, rt, state) in enumerate(plan):
            tid = f"demo-ticket-{k + 1:02d}"
            partner = cat in ("customer_conduct", "mpin_reset")
            owner = self.workers[k % 14] if partner else self.cust[(k * 3) % 39][0]
            created = self.ago(hours=age)
            answered = state in ("pending", "resolved", "closed")
            jid = None if cat in ("account", "mpin_reset", "other") else self.jobs_by_status["completed"][k % 8]
            self.once(SupportTicket, tid, "tickets", id=tid, owner_type="partner" if partner else "customer",
                      owner_id=owner, job_id=jid, category=cat, subject=f"{cat.replace('_', ' ').capitalize()} question",
                      description="Synthetic demo ticket.", status=state,
                      assignee_id=self.sid("D9", "cs") if k % 3 else None, created_by=owner,
                      first_response_due_at=created + timedelta(hours=frt),
                      resolution_due_at=created + timedelta(hours=rt),
                      first_response_at=created + timedelta(hours=min(frt * 0.5, age)) if answered else None,
                      resolved_at=created + timedelta(hours=min(rt * 0.6, age)) if state in ("resolved", "closed") else None,
                      created_at=created, updated_at=created)
            self.once_where(TicketMessage, "ticket_messages", (TicketMessage.ticket_id == tid,), ticket_id=tid,
                            author_type="partner" if partner else "customer", author_id=owner,
                            body="Hello, I need help with this, please.", created_at=created)

    def payouts(self) -> None:
        from app.earnings.fee_table import CURRENCY, FEE_TABLE_VERSION, fee_for
        from app.earnings.ledger import week_of
        from app.earnings.models import EarningEntry
        from app.jobs.models import Job
        from app.payouts.models import PayoutBatch, PayoutLine, PayoutLineEntry, PayoutWeekClosure

        fee = fee_for("instant")
        entries: dict[str, dict[str, list[int]]] = {}
        for jid in self.jobs_by_status["completed"]:
            job = self.s.get(Job, jid)
            week = week_of(job.updated_at)
            entry = self.once_where(EarningEntry, "earning_entries", (EarningEntry.job_id == jid,), worker_id=job.assigned_worker_id,
                                    job_id=jid, kind="job_fee", fee_minor=fee.fee_minor, currency=CURRENCY,
                                    fee_table_version=FEE_TABLE_VERSION, fee_status=fee.status, model="instant",
                                    service_category=job.service_category, package_id=job.package_id, week=week,
                                    earned_at=job.updated_at, created_at=job.updated_at)
            entries.setdefault(week, {}).setdefault(job.assigned_worker_id, []).append(entry.id)
        closed = week_of(self.ago(days=8))
        if closed not in entries:
            return
        self.once(PayoutWeekClosure, closed, "payout_week_closed", week=closed, closed_at=self.ago(days=1),
                  closed_by="system:demo", minimum_minor=self.settings.payout_minimum_minor)
        if self.s.scalar(select(PayoutBatch.id).where(PayoutBatch.week == closed)) is not None:
            return
        per_worker = entries[closed]
        total = sum(len(ids) * fee.fee_minor for ids in per_worker.values())
        batch = PayoutBatch(week=closed, state="pending", total_minor=total, line_count=len(per_worker),
                            proposed_by=self.sid("D7", "fo"), proposed_at=self.ago(hours=20),
                            reason_code="weekly_payout")
        self.s.add(batch)
        self.s.flush()
        self.added["payout_batch_pending"] = 1
        for worker, ids in per_worker.items():
            amount = len(ids) * fee.fee_minor
            line = PayoutLine(week=closed, worker_id=worker, earned_minor=amount, carried_in_minor=0,
                              amount_minor=amount, carry_forward_minor=0, state="payable", batch_id=batch.id)
            self.s.add(line)
            self.s.flush()
            for eid in ids:
                self.s.add(PayoutLineEntry(entry_id=eid, line_id=line.id, late=False))
            self.added["payout_lines"] = self.added.get("payout_lines", 0) + 1
        self.s.flush()

    # --- Regular, ToLet, marketing ------------------------------------------------------------------------------
    def regular(self) -> None:
        from app.regular_rm.models import RegularRmBooking

        statuses = (("requested", "unpaid"), ("accepted", "unpaid"), ("working", "unpaid"), ("completed", "paid"),
                    ("completed", "paid"), ("completed", "unpaid"), ("cancelled", "unpaid"), ("accepted", "unpaid"),
                    ("completed", "paid"), ("requested", "unpaid"), ("completed", "paid"), ("cancelled", "unpaid"))
        for k, (status, paid) in enumerate(statuses):
            bid = f"demo-rb-{k + 1:02d}"
            at = self.ago(days=k % 6, hours=k)
            amount = (35_000, 50_000, 80_000, 120_000)[k % 4]
            self.once(RegularRmBooking, bid, "regular_bookings", booking_id=bid, seq=4, last_event_id=f"rb-{bid}-4",
                      last_action=status, occurred_at=at, customer_uid=f"demo-cust-{(k % 39) + 1:02d}",
                      partner_uid=None if status == "requested" else f"uid-demo-regular-{k % 5 + 1}", status=status,
                      job_stage=status, profession=PROFESSIONS[k % len(PROFESSIONS)], city="Visakhapatnam",
                      scheduled_at=at + timedelta(days=1), time_slot_hour=9 + k % 8, booked_at=at,
                      price_source="server" if k % 3 else "legacy", amount_minor=amount, additional_work_minor=0,
                      total_minor=amount, payment_status=paid,
                      payment_source=("online" if k % 2 else "cash") if paid == "paid" else None,
                      customer_payment_confirmed=paid == "paid",
                      cancelled_by="customer" if status == "cancelled" else None,
                      cancellation_reason_code="changed_mind" if status == "cancelled" else None,
                      invoice_linked=paid == "paid", completed_with_otp=status == "completed", received_at=at)

    def tolet(self) -> None:
        from app.tolet.models import ToletListingState, ToletOrder

        for k, (plan, amount, days, order_status, moderation) in enumerate((
                ("monthly", 49_900, 30, "captured", "visible"), ("weekly", 14_900, 7, "captured", "visible"),
                ("monthly", 49_900, 30, "created", "visible"), ("weekly", 14_900, 7, "captured", "hidden"))):
            lid, owner = f"demo-listing-{k + 1}", f"demo-cust-{k + 20:02d}"
            captured = order_status == "captured"
            until = self.ahead(days=days - 3) if captured else None
            self.once(ToletListingState, lid, "tolet_listings", listing_id=lid, owner_uid=owner, active_until=until,
                      moderation_state=moderation, moderation_reason="misleading_photos" if moderation == "hidden" else None,
                      moderated_by=self.sid("D3", "bo") if moderation == "hidden" else None,
                      moderated_at=self.ago(hours=6) if moderation == "hidden" else None,
                      created_at=self.ago(days=3), updated_at=self.ago(days=3))
            oid = f"demo-tolet-order-{k + 1}"
            self.once(ToletOrder, oid, "tolet_orders", id=oid, listing_id=lid, owner_uid=owner, plan_code=plan,
                      amount_minor=amount, currency="INR", duration_days=days, provider="mock",
                      provider_order_id=f"order_demo_tolet_{k + 1}",
                      provider_payment_id=f"pay_demo_tolet_{k + 1}" if captured else None,
                      status=order_status, expires_at=self.ago(days=3) + timedelta(minutes=15),
                      captured_at=self.ago(days=3) if captured else None, active_until=until,
                      created_at=self.ago(days=3), updated_at=self.ago(days=3))

    def marketing(self) -> None:
        from app.content.models import ContentItem
        from app.marketing.agency_models import AgencyAccessGrant, AgencyPerson, MarketingAgency
        from app.marketing.coupon_models import MarketingCoupon
        from app.marketing.d13_models import SocialCalendarEntry
        from app.marketing.referral_models import CustomerReferral, CustomerReferralCode

        mk, dh8, fa = self.sid("D8", "mk"), self.sid("D8", "dh"), self.sid("D7", "fa")
        common = dict(valid_from=self.ago(days=5), valid_to=self.ahead(days=40), min_order_minor=0, version=1,
                      created_at=self.ago(days=6), updated_at=self.ago(days=5), proposed_by=mk)
        self.once(MarketingCoupon, "demo-coupon-1", "coupons", id="demo-coupon-1", code="VIZAGFRESH10",
                  discount_type="percent", value=10, eligible={"products": ["instant"]}, per_person_limit=1,
                  total_budget_minor=500_000, spent_minor=0, status="live", offer_decided_by=dh8,
                  offer_decided_at=self.ago(days=5), budget_decided_by=fa, budget_decided_at=self.ago(days=5), **common)
        self.once(MarketingCoupon, "demo-coupon-2", "coupons", id="demo-coupon-2", code="FIRSTCLEAN100",
                  discount_type="fixed", value=10_000, eligible={"products": ["instant"]}, per_person_limit=1,
                  total_budget_minor=200_000, spent_minor=0, status="proposed", **common)
        codes = ("EHVZG23456", "EHVZG789AB", "EHVZGCDEFG", "EHVZGHJKLM", "EHVZGNPQRS")  # no 0/O/1/I (T-196)
        for k, code in enumerate(codes):
            cid = self.cust[k][0]
            self.once(CustomerReferralCode, cid, "referral_codes", customer_id=cid, code=code, created_at=self.ago(days=20))
        completed = self.jobs_by_status["completed"]
        for k, (referrer, referred, status, reason, job) in enumerate((
                (0, 30, "pending", None, None), (1, 31, "held", None, completed[5]),
                (2, 32, "refused", "self_referral", None), (0, 33, "pending", None, None))):
            ref_id = self.cust[referred][0]
            self.once_where(CustomerReferral, "referrals", (CustomerReferral.referred_id == ref_id,),
                            referrer_id=self.cust[referrer][0], referred_id=ref_id, status=status, refuse_reason=reason,
                            job_id=job, available_from=self.ahead(days=12) if status == "held" else None,
                            created_at=self.ago(days=10 - k), updated_at=self.ago(days=2))
        today = self.now.astimezone(IST).date()
        self.once(MarketingAgency, "demo-agency-1", "agencies", id="demo-agency-1", name="Coastline Digital (synthetic)",
                  contract_start=today - timedelta(days=30), contract_end=today + timedelta(days=150),
                  contact_name="Agency Contact", contact_email="contact@agency.invalid", created_by=mk, version=1,
                  created_at=self.ago(days=30), updated_at=self.ago(days=30))
        for k, (name, status) in enumerate((("Ritu Sen", "active"), ("Arvind Kumar", "grant_pending"),
                                            ("Sana Mirza", "no_access"))):
            pid = f"demo-agency-person-{k + 1}"
            self.once(AgencyPerson, pid, "agency_people", id=pid, agency_id="demo-agency-1", name=name,
                      postiz_username=f"coastline.{name.split()[0].lower()}", channels=["instagram", "facebook"],
                      from_date=today - timedelta(days=20), to_date=today + timedelta(days=90), status=status,
                      version=1, created_at=self.ago(days=20), updated_at=self.ago(days=2))
            if status in ("active", "grant_pending"):
                approved = status == "active"
                self.once_where(AgencyAccessGrant, "agency_grants", (AgencyAccessGrant.person_id == pid,), person_id=pid,
                                channels=["instagram", "facebook"], from_date=today - timedelta(days=20),
                                to_date=today + timedelta(days=90), reason_code="campaign_support",
                                state="approved" if approved else "pending", proposed_by=mk,
                                proposed_at=self.ago(days=19 if approved else 1),
                                decided_by=dh8 if approved else None, decided_at=self.ago(days=18) if approved else None)
        sm = self.sid("D13", "sm")
        for k, (title, days, status) in enumerate((
                ("Monsoon bathroom hygiene tips", -6, "published"), ("Meet our verified partners", -2, "published"),
                ("Weekend deep-clean offer", 1, "planned"), ("Customer story: Dwaraka Nagar", 3, "planned"),
                ("Diwali home readiness", 9, "planned"), ("Old teaser (replaced)", -1, "cancelled"))):
            eid = f"demo-social-{k + 1}"
            self.once(SocialCalendarEntry, eid, "social_calendar", id=eid, title=title,
                      channels=["instagram", "facebook"] if k % 2 else ["instagram"], planned_at=self.ahead(days=days),
                      status=status, agency_id="demo-agency-1" if k < 3 else None, note=None, created_by=sm,
                      updated_by=sm, version=1, created_at=self.ago(days=10), updated_at=self.ago(days=1))
        for k, (slot, title, status) in enumerate((
                ("customer_home_hero", "Sparkling bathrooms in 2 hours", "published"),
                ("partner_home_banner", "Complete your training to get more jobs", "in_review"),
                ("customer_home_strip", "Now live in Wave 1 Vizag pincodes", "draft"))):
            cid = f"demo-banner-{k + 1}"
            published = status == "published"
            self.once(ContentItem, cid, "content_banners", id=cid, content_type="banner", slot=slot, title=title,
                      body="Synthetic demo banner.", image_url=None, link_url=None, pincodes=None, services=None,
                      start_at=self.ago(days=1), end_at=self.ahead(days=30), priority=50, status=status, created_by=sm,
                      submitted_by=sm if status != "draft" else None,
                      submitted_at=self.ago(hours=30) if status != "draft" else None,
                      reviewed_by=self.sid("D13", "dh") if published else None,
                      reviewed_at=self.ago(hours=26) if published else None, version=1,
                      created_at=self.ago(days=2), updated_at=self.ago(hours=26))

    # --- KPIs ---------------------------------------------------------------------------------------------------
    def kpis(self) -> None:
        from app.reconciliation.kpis import DEFINITION_VERSION, KPIS, PERIOD_DAYS
        from app.reconciliation.models import KpiSnapshot

        today = self.now.astimezone(IST).date()
        ranges = {"ratio": (0.62, 0.98), "minutes": (4.0, 35.0), "hours": (2.0, 30.0), "count": (0.0, 25.0),
                  "minor": (0.0, 250_000.0)}
        for back in range(30, 0, -1):
            day = today - timedelta(days=back - 1)
            end = datetime.combine(day, time(0, 0), IST).astimezone(UTC)
            if self.s.scalar(select(func.count()).select_from(KpiSnapshot).where(KpiSnapshot.period_end == end)):
                continue
            day_rng = random.Random(f"{SEED}-{day.isoformat()}")
            for kpi in KPIS:
                base = dict(kpi_code=kpi.code, department=kpi.department, period=kpi.period,
                            period_start=end - timedelta(days=PERIOD_DAYS[kpi.period]), period_end=end, unit=kpi.unit,
                            definition_version=DEFINITION_VERSION, computed_at=end + timedelta(hours=3))
                if kpi.compute is None:
                    self.s.add(KpiSnapshot(**base, status="not_available", not_available_reason=kpi.not_available_reason))
                else:
                    low, high = ranges.get(kpi.unit, (0.0, 1.0))
                    value = round(day_rng.uniform(low, high), 3 if kpi.unit == "ratio" else 1)
                    if kpi.unit in ("count", "minor"):
                        value = float(int(value))
                    den = 100 if kpi.unit == "ratio" else None
                    num = int(round(value * 100)) if kpi.unit == "ratio" else None
                    self.s.add(KpiSnapshot(**base, value=value, numerator=num, denominator=den, status="ok"))
                self.added["kpi_snapshots"] = self.added.get("kpi_snapshots", 0) + 1
        self.s.flush()

    def run(self) -> dict[str, int]:
        self.staff()
        self.pincodes()
        self.customers()
        self.partners()
        self.jobs()
        self.sos_and_disputes()
        self.refunds()
        self.tickets()
        self.payouts()
        self.regular()
        self.tolet()
        self.marketing()
        self.kpis()
        return self.added


def seed_demo(session: Session, *, settings: Any, now: datetime, area_csv: Path | None) -> dict[str, int]:
    """The local seed, then the demo rows. Returns what was added (empty on a repeat run)."""
    seed_local(session, area_csv=area_csv, now=now)
    return Seeder(session, now, settings).run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.dev.demo_seed", description=__doc__.split("\n")[0])
    parser.add_argument("--area-csv", type=Path, default=DEFAULT_AREA_CSV)
    args = parser.parse_args(argv)
    settings = get_settings()
    why = refusal(settings)
    if why:
        print(f"Refused: the demo seed runs only in the local profile ({why}).", file=sys.stderr)
        return 2
    database = Database(settings.database_url)
    try:
        with database.session_factory() as session, session.begin():
            added = seed_demo(session, settings=settings, now=datetime.now(UTC), area_csv=args.area_csv)
    finally:
        database.dispose()
    print("demo seed: " + (", ".join(f"{n} {k}" for k, n in sorted(added.items())) or "nothing new (already seeded)"))
    print("demo staff keys: demo-<dept>-<role><n>, e.g. demo-d4-io1, demo-d7-fa2, demo-d8-mk1 (local staff sign-in)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
