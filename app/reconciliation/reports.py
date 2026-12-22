"""S1-T5 (PROPOSED contract R1 section 6; CR-B-F1-3, 9, 10): W4 report reads for the admin console. Read only, staff
realm, mounted while KPI_REPORTS_ENABLED. No personal data beyond the masked forms named below.

    GET  /operations/reports/partner-coverage?pincode=&service=      E-162 PM, IO, DH(D2), DH(D4)
    GET  /operations/reports/instant-coverage?zone=&pincode=         E-163 IO, DH(D4), SA
    GET  /operations/system-health                                   E-164 PA, IO, DH, SA, OC
    GET  /operations/service-areas/waitlist?pincode=&product=        CR-B-F1-3 CM, DH(D1), DH(D3), DH(D4)
    GET  /operations/price-book                                      CR-B-F1-9 BO, IO, FO, FA, SA, AU, DH(D3/D4/D7)
    POST /operations/price-book/proposals {text}                     CR-B-F1-9 DH(D3): text only, recorded, no effect
    GET  /operations/receipts?from=&to=&limit=&offset=               CR-B-F1-10 FO, FA, AU

Decisions (DECISIONS T-115..): a "verified partner" is an active worker with at least one approved service pincode
(the pincodes are written only by the KYC approval); the service dimension is the worker's `service_category`.
Thresholds, estimated travel and go-live criteria answer `NOT_EVALUATED` (no thresholds, no maps adapter yet). A
waitlist entry is `withdrawn` when the newest consent of that customer, channel and purpose is an opt-out, else
`converted` when the customer has a 05 job in that pincode created after joining, else `active`. Receipts carry no
invoice number: GST treatment is OPEN (owner + accountant)."""

import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from statistics import median
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.consent.models import ConsentRecord
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.models import Customer
from app.gates.pincodes import WorkerServicePincode
from app.instant_settings import service as instant_settings
from app.jobs.models import Job
from app.payments.models import Payment
from app.pricing import price_book
from app.reconciliation.service import _aware, day_window
from app.scheduler.models import SchedulerHeartbeat
from app.service_area.status_models import ServiceAreaPincode, ServiceAreaWaitlist
from app.sos.models import SosAlert
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.teams.service import phone_masked
from app.workers.dependencies import DbSession
from app.workers.models import Worker

NOT_EVALUATED = "NOT_EVALUATED"
router = APIRouter(prefix="/operations", tags=["operations"])


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _aware(value).astimezone(UTC).isoformat()


def _masked(name: str) -> str:
    """`Ravi K.`: the first name and the initial of the last name (M)."""
    parts = name.split()
    return (parts[0] if parts else "Customer") + (f" {parts[-1][0]}." if len(parts) > 1 else "")


def _area_label(area: ServiceAreaPincode) -> str:
    """CR-B-S2-5: the first area name, else the zone."""
    names = [n for n in (area.area_names or []) if isinstance(n, str) and n.strip()]
    return names[0] if names else area.zone


def _scope(actor: StaffActor, roles: set[R], heads: tuple[Department, ...]) -> None:
    if actor.roles & roles:
        return
    if any(acts_as_head_of(actor, d) for d in heads):
        return
    raise ApiError(ErrorCode.FORBIDDEN, "You may act only for your own department.",
                   details={"reason": "department_scope", "department": "/".join(d.value for d in heads)})


# --- shared helpers (also used by the KPI snapshot) ------------------------------------------------------------------


def partner_counts(db: Session) -> dict[tuple[str, str | None], int]:
    """(pincode, service | None for all services) -> verified active partners."""
    counts: dict[tuple[str, str | None], int] = defaultdict(int)
    for pincode, service in db.execute(select(WorkerServicePincode.pincode, Worker.service_category)
                                       .join(Worker, Worker.id == WorkerServicePincode.worker_id)
                                       .where(Worker.active.is_(True))):
        counts[(pincode, None)] += 1
        counts[(pincode, service)] += 1
    return dict(counts)


def waitlist_entries(db: Session, pincode: str | None = None,
                     product: str | None = None) -> list[tuple[ServiceAreaWaitlist, str]]:
    query = select(ServiceAreaWaitlist)
    if pincode is not None:
        query = query.where(ServiceAreaWaitlist.pincode == pincode)
    if product is not None:
        query = query.where(ServiceAreaWaitlist.product == product)
    rows = list(db.scalars(query.order_by(ServiceAreaWaitlist.created_at, ServiceAreaWaitlist.id)))
    out: list[tuple[ServiceAreaWaitlist, str]] = []
    for row in rows:
        newest = db.scalar(select(ConsentRecord.opt_in).where(
            ConsentRecord.subject_type == "customer", ConsentRecord.subject_id == row.customer_id,
            ConsentRecord.channel == row.consent_channel.strip().lower(),
            ConsentRecord.purpose == row.consent_purpose.strip().lower())
            .order_by(ConsentRecord.recorded_at.desc(), ConsentRecord.id.desc()).limit(1))
        if newest is False:
            out.append((row, "withdrawn"))
        elif db.scalar(select(Job.id).where(Job.customer_id == row.customer_id, Job.service_pincode == row.pincode,
                                            Job.created_at >= row.created_at).limit(1)) is not None:
            out.append((row, "converted"))
        else:
            out.append((row, "active"))
    return out


# --- E-162 partner coverage -------------------------------------------------------------------------------------------


@router.get("/reports/partner-coverage")
def partner_coverage(actor: Annotated[StaffActor, Depends(require_staff_role(R.PM, R.IO, R.DH))], db: DbSession,
                     pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None,
                     service: Annotated[str | None, Query(max_length=100)] = None) -> dict[str, Any]:
    _scope(actor, {R.PM, R.IO}, (Department.D2, Department.D4))
    labels = {a.pincode: _area_label(a) for a in db.scalars(select(ServiceAreaPincode))}
    items = [{"pincode": pin, "area_label": labels.get(pin), "service": svc, "verified_active_partners": n,
              "below_threshold": NOT_EVALUATED}
             for (pin, svc), n in sorted(partner_counts(db).items(), key=lambda i: (i[0][0], i[0][1] or ""))
             if svc is not None and (pincode is None or pin == pincode) and (service is None or svc == service)]
    out: dict[str, Any] = {"items": items, "threshold": NOT_EVALUATED}
    if pincode is not None:  # drill-down: masked names only
        query = (select(Worker.id, Worker.name, Worker.service_category)
                 .join(WorkerServicePincode, WorkerServicePincode.worker_id == Worker.id)
                 .where(WorkerServicePincode.pincode == pincode, Worker.active.is_(True)))
        if service is not None:
            query = query.where(Worker.service_category == service)
        out["partners"] = [{"worker_id": wid, "name_masked": _masked(name), "service": svc}
                           for wid, name, svc in db.execute(query.order_by(Worker.id))]
    return out


# --- E-163 Instant coverage -------------------------------------------------------------------------------------------


@router.get("/reports/instant-coverage")
def instant_coverage(actor: Annotated[StaffActor, Depends(require_staff_role(R.IO, R.SA, R.DH))], db: DbSession,
                     now: Now, zone: Annotated[str | None, Query(max_length=64)] = None,
                     pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None) -> dict[str, Any]:
    """Per pincode over the last 7 days: Instant status, verified partners, jobs, fill rate, median time to assign."""
    from app.reconciliation.kpis import Window, _assignments

    _scope(actor, {R.IO, R.SA}, (Department.D4,))
    query = select(ServiceAreaPincode)
    if zone is not None:
        query = query.where(ServiceAreaPincode.zone == zone)
    if pincode is not None:
        query = query.where(ServiceAreaPincode.pincode == pincode)
    areas = list(db.scalars(query.order_by(ServiceAreaPincode.pincode)))
    window = Window(now - timedelta(days=7), now, None)
    found = _assignments(db, window)
    pins = dict(db.execute(select(Job.id, Job.service_pincode).where(Job.id.in_(list(found)))).all()) if found else {}
    jobs = dict(db.execute(select(Job.service_pincode, func.count()).where(
        Job.created_at >= window.start, Job.created_at < now).group_by(Job.service_pincode)).all())
    partners = partner_counts(db)
    items = []
    for area in areas:
        mine = [d for j, d in found.items() if pins.get(j) == area.pincode]
        done = [d for d in mine if d is not None]
        items.append({"pincode": area.pincode, "area_label": _area_label(area), "zone": area.zone,
                      "instant_status": area.instant_status,
                      "verified_partners": partners.get((area.pincode, None), 0),
                      "jobs_7d": jobs.get(area.pincode, 0), "released_7d": len(mine),
                      "fill_rate_7d": round(len(done) / len(mine), 4) if mine else None,
                      "time_to_assign_minutes_median_7d": round(median(d.total_seconds() for d in done) / 60, 1)
                      if done else None,
                      "estimated_travel": NOT_EVALUATED, "go_live_criteria": NOT_EVALUATED})
    return {"items": items, "window_days": 7, "generated_at": _iso(now)}


# --- E-164 system health ----------------------------------------------------------------------------------------------


@router.get("/system-health")
def system_health(actor: Annotated[StaffActor, Depends(require_staff_role(R.PA, R.IO, R.DH, R.SA, R.OC))],
                  db: DbSession, now: Now) -> dict[str, Any]:
    tasks = []
    failing = 0
    for beat in db.scalars(select(SchedulerHeartbeat).order_by(SchedulerHeartbeat.task)):
        lag = max(0, int((_aware(now) - _aware(beat.next_run_at)).total_seconds())) if beat.next_run_at else None
        failing += 1 if beat.consecutive_failures else 0
        tasks.append({"task": beat.task, "last_run_at": _iso(beat.last_finished_at or beat.last_started_at),
                      "last_status": beat.last_status, "consecutive_failures": beat.consecutive_failures,
                      "lag_seconds": lag})
    open_sos = db.scalar(select(func.count()).select_from(SosAlert).where(
        SosAlert.status.in_(("open", "acknowledged")))) or 0
    alerts = {"sos_open": open_sos, "scheduler_task_failing": failing}
    from app.stafftools.router import incidents  # S1-T6 (CR-B-F1-4): acknowledge with POST /operations/system-alerts/{id}/…

    return {"health": "degraded" if failing else "ok", "ready": True, "scheduler_tasks": tasks,
            "open_alerts_by_kind": alerts, "incidents": incidents(db), "error_tracker": "not_configured",
            "generated_at": _iso(now)}


# --- CR-B-F1-3 waitlist -----------------------------------------------------------------------------------------------


@router.get("/service-areas/waitlist")
def waitlist(actor: Annotated[StaffActor, Depends(require_staff_role(R.CM, R.DH))], db: DbSession,
             pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None,
             product: Literal["regular", "instant"] | None = None,
             limit: Annotated[int, Query(ge=1, le=100)] = 50,
             offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """Per-pincode counts always; entries (masked) only for one pincode."""
    _scope(actor, {R.CM}, (Department.D1, Department.D3, Department.D4))
    entries = waitlist_entries(db, pincode, product)
    counts: dict[str, dict[str, int]] = defaultdict(lambda: {"active": 0, "withdrawn": 0, "converted": 0})
    for row, status in entries:
        counts[row.pincode][status] += 1
    out: dict[str, Any] = {"counts": [{"pincode": p, **c} for p, c in sorted(counts.items())]}
    if pincode is not None:
        page = entries[offset:offset + limit]
        phones = dict(db.execute(select(Customer.id, Customer.phone_e164).where(
            Customer.id.in_([r.customer_id for r, _ in page]))).all()) if page else {}
        out["items"] = [{"entry_id": row.id, "pincode": row.pincode, "product": row.product, "status": status,
                         "phone_masked": phone_masked(phones[row.customer_id]) if phones.get(row.customer_id) else None,
                         "consent": {"channel": row.consent_channel, "purpose": row.consent_purpose,
                                     "text_version": row.consent_text_version},
                         "consent_at": _iso(row.created_at)} for row, status in page]
        out.update(limit=limit, offset=offset, has_more=offset + limit < len(entries))
    return out


# --- CR-B-F1-9 price book ---------------------------------------------------------------------------------------------

PriceReader = Annotated[StaffActor, Depends(require_staff_role(R.BO, R.IO, R.FO, R.FA, R.SA, R.AU, R.DH))]
AMOUNT = re.compile(r"(?i)₹|\brs\.?(?=\s|\d|$)|\binr\b|\brupees?\b|\bpaise\b|\d{2,}")


@router.get("/price-book")
def read_price_book(actor: PriceReader, request: Request, db: DbSession) -> dict[str, Any]:
    _scope(actor, {R.BO, R.IO, R.FO, R.FA, R.SA, R.AU}, (Department.D3, Department.D4, Department.D7))
    settings = request.app.state.settings
    items = [{"package_id": e.package_id, "version": e.version, "currency": e.currency, "base_minor": e.base_minor,
              "additional_unit_minor": e.additional_unit_minor, "price_status": e.status}
             for e in (instant_settings.price_for(db, b.package_id, b.version) for b in price_book._all(None))]
    fees = [{"code": f"tolet.{code}", "amount_minor": getattr(settings, f"tolet_{code}_price_minor", None),
             "price_status": "provisional"} for code in ("weekly", "monthly")]
    return {"version": instant_settings.book_version(db), "gst_rate_bps": settings.instant_gst_rate_bps,
            "split_rule": price_book.SPLIT_RULE, "items": items, "fees": fees,
            "all_final": all(e.status == "final" for e in price_book._all(None))}


class ProposalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


@router.post("/price-book/proposals", status_code=201)
def propose(body: ProposalBody, actor: Annotated[StaffActor, Depends(require_staff_role(R.DH))], db: DbSession,
            now: Now) -> dict[str, Any]:
    """Recorded in the audit log with no effect (Release 1). Amounts are refused: prices are the owner's decision."""
    _scope(actor, set(), (Department.D3,))
    if AMOUNT.search(body.text):
        raise ApiError(ErrorCode.VALIDATION, "A proposal may not name an amount; prices are the owner's decision.",
                       details={"reason": "amount_not_allowed"})
    row = audit(db, kind="price_book.proposal", actor=actor.subject, subject=price_book.PRICE_BOOK_VERSION, now=now,
                roles=tuple(sorted(r.value for r in actor.roles)), department="D3", after={"text": body.text})
    return {"proposal_id": getattr(row, "id", None), "status": "recorded", "effect": "none",
            "recorded_at": _iso(now)}


# --- CR-B-F1-10 receipts ----------------------------------------------------------------------------------------------


@router.get("/receipts")
def receipts(actor: Annotated[StaffActor, Depends(require_staff_role(R.FO, R.FA, R.AU))], db: DbSession,
             from_: Annotated[date | None, Query(alias="from")] = None,
             to: Annotated[date | None, Query()] = None,
             limit: Annotated[int, Query(ge=1, le=100)] = 50,
             offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """Captured Instant payments with their receipt reference; `from` / `to` are IST capture dates (inclusive)."""
    query = (select(Payment, Job.customer_id).join(Job, Job.id == Payment.job_id)
             .where(Payment.captured_at.is_not(None)))
    if from_ is not None:
        query = query.where(Payment.captured_at >= day_window(from_)[0])
    if to is not None:
        query = query.where(Payment.captured_at < day_window(to)[1])
    rows = list(db.execute(query.order_by(Payment.captured_at.desc(), Payment.id).offset(offset).limit(limit + 1)))
    names = dict(db.execute(select(Customer.id, Customer.name).where(
        Customer.id.in_([c for _, c in rows]))).all()) if rows else {}
    items = [{"payment_id": p.id, "receipt": p.receipt, "job_id": p.job_id, "kind": p.kind,
              "amount_minor": p.amount_minor, "refunded_minor": p.refunded_minor, "currency": p.currency,
              "status": p.status, "captured_at": _iso(p.captured_at),
              "customer_label": _masked(names.get(c) or "Customer"), "invoice_number": None}
             for p, c in rows[:limit]]
    return {"items": items, "limit": limit, "offset": offset, "has_more": len(rows) > limit,
            "invoice_status": "not_built_gst_open"}
