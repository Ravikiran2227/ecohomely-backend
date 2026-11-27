"""C1 section 3 T item 1: the twelve departments and every queue item kind a department works on.

Each kind names its department, the roles that may claim it (a DH may claim items of a department they head), and,
for two-person kinds, who proposed it: the proposer never claims or is given the item (claiming is only "I am working
on this"; the approval routes keep their own two-person checks). Items are read live from their own tables; an item
leaves the queue when its own workflow closes it."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.staff.models import StaffRole as R

DEPARTMENTS: dict[str, tuple[str, str]] = {  # code -> (name, workspace status)
    "D1": ("Customer Management", "live"),
    "D2": ("Worker / Partner Management", "live"),
    "D3": ("Booking & Service Operations", "live"),
    "D4": ("Instant Services Operations", "live"),
    "D5": ("Supplier & Vendor Management", "shell"),  # materials on hold (handover 10O): home, team, queues only
    "D6": ("Materials & Inventory Management", "shell"),
    "D7": ("Payments & Finance", "live"),
    "D8": ("Marketing & Growth", "growing"),  # grows with marketing (10N)
    "D9": ("Customer Support & Assistance", "live"),
    "D10": ("Quality, Reviews & Dispute Management", "live"),
    "D11": ("HR, Verification & Compliance", "live"),
    "D12": ("Analytics, Technology & Platform Administration", "live"),
    "D13": ("Digital Marketing & Social Media", "growing"),  # handover v1.32 10P (agency register, calendar, leads)
    "D14": ("In-house Communication & Chat", "growing"),  # handover v1.32 10P (conversations inbox, chat oversight)
}
KYC_SLA = timedelta(hours=48)
ASSIGNMENT_TARGET = timedelta(minutes=10)
WARNING = 0.8


@dataclass(frozen=True)
class Item:
    kind: str
    ref: str
    department: str
    title: str
    since: datetime
    due: datetime | None
    proposer: str | None = None  # two-person kinds: who proposed (never claims it)


@dataclass(frozen=True)
class Kind:
    code: str
    departments: tuple[str, ...]
    claim_roles: frozenset[R]
    collect: Callable[[Session, datetime, Any], list[Item]]
    two_person: bool = False
    label: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def sla_state(since: datetime, due: datetime | None, now: datetime) -> str:
    if due is None:
        return "none"
    since, due, now = aware(since), aware(due), aware(now)
    if now > due:
        return "breached"
    return "warning" if (now - since) >= (due - since) * WARNING else "ok"


# --- collectors (one per kind; read only) -----------------------------------------------------------------------------


def _tickets(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.support import service
    from app.support.models import SupportTicket, TicketStatus

    return [Item("ticket", t.id, "D9", f"{t.category}: {t.subject}", t.created_at, service.sla_due_at(t))
            for t in db.scalars(select(SupportTicket).where(SupportTicket.status.in_((
                TicketStatus.OPEN.value, TicketStatus.PENDING.value))))]


def _kyc(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.onboarding.models import ApplicationStatus, WorkerApplication

    return [Item("kyc_review", a.id, "D11", f"KYC application ({a.status})", a.created_at, aware(a.created_at) + KYC_SLA)
            for a in db.scalars(select(WorkerApplication).where(WorkerApplication.status.in_((
                ApplicationStatus.SUBMITTED.value, ApplicationStatus.UNDER_REVIEW.value))))]


def _training(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.training.models import WorkerTrainingAssignment

    return [Item("training_assessment", t.id, "D11", "Training waits for its assessment",
                 t.assessment_ready_at or t.updated_at, None)
            for t in db.scalars(select(WorkerTrainingAssignment).where(
                WorkerTrainingAssignment.status == "assessment_required"))]


def _stuck(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.jobs.enums import JobStatus
    from app.jobs.models import Job

    return [Item("stuck_job", j.id, "D4", "Waiting for a partner", j.updated_at, aware(j.updated_at) + ASSIGNMENT_TARGET)
            for j in db.scalars(select(Job).where(Job.status == JobStatus.READY_FOR_DISPATCH.value,
                                                  Job.assigned_worker_id.is_(None)))]


def _expired_orders(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.payments.models import Payment

    return [Item("balance_order_expired", pid, "D4", f"The {kind} order of {job_id} expired unpaid", expires, None)
            for pid, job_id, kind, expires in db.execute(select(
                Payment.id, Payment.job_id, Payment.kind, Payment.expires_at).where(
                Payment.kind.in_(("balance", "extra")), Payment.status == "created", Payment.expires_at <= now))]


def _activation(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.gates.service import latest_decision
    from app.workers.models import Worker

    out = []
    for w in db.scalars(select(Worker).where(Worker.active.is_(False), Worker.auth_subject.is_not(None))):
        d5 = latest_decision(db, w.auth_subject or "", 5)
        if d5 is not None and d5.outcome == "passed":
            out.append(Item("activation", w.id, "D4", "Partner passed training: awaiting activation (gate 6)",
                            d5.decided_at, None))
    return out


def _sos(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.sos.models import SosAlert

    minutes = int(getattr(settings, "sos_ack_minutes", 2))
    return [Item("sos", f"sos-{s.id}", "D4", "SOS on a job", s.created_at,
                 aware(s.created_at) + timedelta(minutes=minutes) if s.acknowledged_at is None else None)
            for s in db.scalars(select(SosAlert).where(SosAlert.status.in_(("open", "acknowledged"))))]


def _quality(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.jobs.enums import JobStatus
    from app.jobs.models import Job

    return [Item("quality_review", j.id, "D10", "Job waits for a quality decision", j.updated_at, None)
            for j in db.scalars(select(Job).where(Job.status == JobStatus.QUALITY_REVIEW.value))]


def _refunds(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.refunds.models import RefundRequest, RequestState

    return [Item("refund_approval", r.id, "D7", f"Refund of {r.amount_minor} waits for a second person",
                 r.requested_at, None, proposer=r.requested_by)
            for r in db.scalars(select(RefundRequest).where(RefundRequest.state == RequestState.PENDING.value))]


def _payouts(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.payouts.models import PayoutBatch

    return [Item("payout_approval", f"pb-{b.id}", "D7", f"Payout batch of week {b.week} waits for approval",
                 b.proposed_at, None, proposer=b.proposed_by)
            for b in db.scalars(select(PayoutBatch).where(PayoutBatch.state == "pending"))]


def _gaps(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.reconciliation.models import ReconciliationGap

    return [Item("reconciliation_gap", g.id, "D7", f"Reconciliation gap ({g.kind}, {g.scope})", g.created_at,
                 aware(g.created_at) + timedelta(days=1))
            for g in db.scalars(select(ReconciliationGap).where(ReconciliationGap.status == "open"))]


def _pincodes(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.service_area.status_models import ChangeState, Product, ServiceAreaStatusChange

    return [Item("pincode_approval", f"ps-{c.id}", "D4" if c.product == Product.INSTANT.value else "D3",
                 f"{c.pincode} {c.product}: {c.from_status} -> {c.to_status}", c.proposed_at, c.confirm_by,
                 proposer=c.proposed_by)
            for c in db.scalars(select(ServiceAreaStatusChange).where(ServiceAreaStatusChange.state.in_((
                ChangeState.PENDING.value, ChangeState.UNCONFIRMED.value))))]


def _tolet(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.tolet.models import ReviewStatus, ToletReviewItem

    return [Item("tolet_review", t.id, "D1", f"ToLet listing {t.event}: {t.title}", t.created_at, None)
            for t in db.scalars(select(ToletReviewItem).where(ToletReviewItem.status == ReviewStatus.OPEN.value))]


def _incidents(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.stafftools.router import incidents

    return [Item("system_incident", i["incident_id"], "D12", f"Scheduler task failing: {i['task']}",
                 datetime.fromisoformat(i["since"]) if i["since"] else now, None)
            for i in incidents(db) if not i["acknowledged"]]


def _re_reviews(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.workspace.parity_models import PartnerReReview

    return [Item("re_review", f"rr-{r.id}", "D11", f"Partner edit waits for re-review ({r.trigger})", r.created_at,
                 r.due_at, proposer=r.created_by)
            for r in db.scalars(select(PartnerReReview).where(PartnerReReview.state == "open"))]


def _app_versions(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.workspace.parity_models import AppVersionProposal

    return [Item("app_version_approval", f"av-{p.id}", "D12",
                 f"Minimum {p.app} app version on {p.platform}: {p.min_version}", p.proposed_at, None,
                 proposer=p.proposed_by)
            for p in db.scalars(select(AppVersionProposal).where(AppVersionProposal.state == "pending"))]


def _announcements(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.workspace.parity_models import Announcement

    return [Item("announcement_approval", f"an-{a.id}", "D9", f"Announcement to {a.audience}: {a.title}",
                 a.proposed_at, None, proposer=a.proposed_by)
            for a in db.scalars(select(Announcement).where(Announcement.state == "pending"))]


def _staff_access(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.workspace.parity_models import StaffAccessProposal

    return [Item("staff_access_approval", f"sp-{p.id}", "D12", f"Staff access change ({p.action})", p.proposed_at,
                 None, proposer=p.proposed_by)
            for p in db.scalars(select(StaffAccessProposal).where(StaffAccessProposal.state == "pending"))]


def _agency_grants(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.marketing.agency_models import AgencyAccessGrant

    return [Item("agency_access_grant", f"ag-grant-{g.id}", "D13",
                 f"Agency access for {', '.join(g.channels)} until {g.to_date.isoformat()}", g.proposed_at, None,
                 proposer=g.proposed_by)
            for g in db.scalars(select(AgencyAccessGrant).where(AgencyAccessGrant.state == "pending"))]


def _campaigns(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.marketing.campaign_models import MarketingCampaign

    return [Item("campaign", c.id, "D8", f"{c.channel.upper()} campaign to ~{c.audience_estimate} people",
                 c.created_at, None, proposer=c.proposed_by)
            for c in db.scalars(select(MarketingCampaign).where(MarketingCampaign.status == "proposed"))]


def _leads(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.marketing.d13 import first_contact_due
    from app.marketing.d13_models import MarketingLead

    return [Item("lead", row.id, "D13", f"Lead from {row.source} ({row.status})", row.created_at,
                 first_contact_due(row, settings) if row.status == "new" else None)
            for row in db.scalars(select(MarketingLead).where(MarketingLead.status.in_(("new", "contacted"))))]


def _chat_reports(db: Session, now: datetime, settings: Any) -> list[Item]:
    if not getattr(settings, "communication_hub_enabled", False):
        return []
    from app.communication.models import REPORT_CATEGORIES, ChatModerationDecision
    from app.support.models import SupportTicket

    decided = select(ChatModerationDecision.ticket_id)
    return [Item("chat_report", t.id, "D14", f"Chat report ({t.category}) on a job", t.created_at, None)
            for t in db.scalars(select(SupportTicket).where(
                SupportTicket.category.in_(REPORT_CATEGORIES), SupportTicket.job_id.is_not(None),
                SupportTicket.status.in_(("open", "pending")), SupportTicket.id.not_in(decided)))]


def _content_reviews(db: Session, now: datetime, settings: Any) -> list[Item]:
    if not getattr(settings, "dynamic_content_enabled", False):
        return []
    from app.content.models import ContentItem

    return [Item("content_review", c.id, "D13", f"App content '{c.title}' ({c.slot})", c.submitted_at or c.created_at,
                 None, proposer=c.created_by)
            for c in db.scalars(select(ContentItem).where(ContentItem.status == "in_review"))]


def _coupons(kind: str) -> Any:
    def items(db: Session, now: datetime, settings: Any) -> list[Item]:
        if not getattr(settings, "coupons_enabled", False):
            return []
        from app.marketing.coupon_models import MarketingCoupon

        offer = kind == "coupon_offer"
        open_side = MarketingCoupon.offer_decided_by if offer else MarketingCoupon.budget_decided_by
        return [Item(kind, c.id, "D8" if offer else "D7",
                     f"Coupon {c.code}: {'offer' if offer else 'budget'} approval", c.created_at, None,
                     proposer=c.proposed_by)
                for c in db.scalars(select(MarketingCoupon).where(MarketingCoupon.status == "proposed",
                                                                  open_side.is_(None)))]
    return items


EXPORT_DEPARTMENT = {"customers": "D1", "partners": "D2", "jobs": "D4", "regular_bookings": "D3"}


def _exports(db: Session, now: datetime, settings: Any) -> list[Item]:
    from app.workspace.parity_models import ExportRequest

    return [Item("export_approval", f"ex-{e.id}", EXPORT_DEPARTMENT[e.dataset],
                 f"Export of {e.row_count} {e.dataset} rows waits for a second approver", e.requested_at, None,
                 proposer=e.requested_by)
            for e in db.scalars(select(ExportRequest).where(ExportRequest.state == "pending"))]


KINDS: dict[str, Kind] = {k.code: k for k in (
    Kind("ticket", ("D9",), frozenset({R.CS}), _tickets, label="Support ticket"),
    Kind("kyc_review", ("D11",), frozenset({R.VO}), _kyc, label="KYC review"),
    Kind("training_assessment", ("D11",), frozenset({R.TR}), _training, label="Training assessment"),
    Kind("stuck_job", ("D4",), frozenset({R.IO, R.OC}), _stuck, label="Job waiting for a partner"),
    Kind("balance_order_expired", ("D4",), frozenset({R.IO, R.OC}), _expired_orders, label="Expired payment order"),
    Kind("activation", ("D4",), frozenset({R.IO}), _activation, label="Partner activation (gate 6)"),
    Kind("sos", ("D4",), frozenset({R.IO, R.OC}), _sos, label="SOS"),
    Kind("quality_review", ("D10",), frozenset({R.QR}), _quality, label="Quality decision"),
    Kind("refund_approval", ("D7",), frozenset({R.FA}), _refunds, two_person=True, label="Refund approval"),
    Kind("payout_approval", ("D7",), frozenset({R.FA}), _payouts, two_person=True, label="Payout batch approval"),
    Kind("reconciliation_gap", ("D7",), frozenset({R.FO}), _gaps, label="Reconciliation gap"),
    Kind("pincode_approval", ("D3", "D4"), frozenset({R.SA}), _pincodes, two_person=True,
         label="Pincode status approval"),
    Kind("tolet_review", ("D1",), frozenset({R.CM}), _tolet, label="ToLet listing review"),
    Kind("system_incident", ("D12",), frozenset({R.PA}), _incidents, label="System incident"),
    Kind("re_review", ("D11",), frozenset({R.VO}), _re_reviews, two_person=True, label="Partner re-review"),
    Kind("app_version_approval", ("D12",), frozenset({R.SA}), _app_versions, two_person=True,
         label="Minimum app version approval"),
    Kind("announcement_approval", ("D9",), frozenset({R.SA}), _announcements, two_person=True,
         label="Announcement approval"),
    Kind("staff_access_approval", ("D12",), frozenset({R.SA}), _staff_access, two_person=True,
         label="Staff access approval"),
    Kind("export_approval", ("D1", "D2", "D3", "D4"), frozenset({R.SA}), _exports, two_person=True,
         label="Export approval"),
    Kind("agency_access_grant", ("D13",), frozenset(), _agency_grants, two_person=True,
         label="Agency access grant"),  # contract 17.5 E-393, moved to D13 (10P): only the head of D13 decides
    Kind("campaign", ("D8",), frozenset(), _campaigns, two_person=True,
         label="Campaign approval"),  # contract 17.1 E-352
    Kind("lead", ("D13",), frozenset({R.SM}), _leads, label="Lead to contact"),  # 10P D13 (CR-T81)
    Kind("chat_report", ("D14",), frozenset({R.CO}), _chat_reports, label="Chat report to decide"),  # 10P D14
    Kind("content_review", ("D13",), frozenset(), _content_reviews, two_person=True,
         label="App content to publish"),  # 10P item 4: the heads of D13 (D8 heads decide by route, CR-T86)
    Kind("coupon_offer", ("D8",), frozenset(), _coupons("coupon_offer"), two_person=True,
         label="Coupon offer approval"),  # contract 17.2 E-361: the head of D8
    Kind("coupon_budget", ("D7",), frozenset({R.FA}), _coupons("coupon_budget"), two_person=True,
         label="Coupon budget approval"),  # contract 17.2 E-361: FA
)}

# Records a handoff may link to (the console's record types; T-141 map) plus every queue kind.
HANDOFF_ITEM_TYPES = frozenset(KINDS) | frozenset({
    "job", "customer", "partner", "refund", "payout_batch", "review", "tolet_listing", "pincode", "application",
    "regular_booking", "team"})


def kinds_of(department: str) -> list[Kind]:
    return [k for k in KINDS.values() if department in k.departments]


def open_items(db: Session, now: datetime, settings: Any, department: str, kind: str | None = None) -> list[Item]:
    out: list[Item] = []
    for k in kinds_of(department):
        if kind is None or k.code == kind:
            out.extend(i for i in k.collect(db, now, settings) if i.department == department)
    return out


def find_item(db: Session, now: datetime, settings: Any, kind: str, ref: str) -> Item | None:
    spec = KINDS.get(kind)
    if spec is None:
        return None
    return next((i for i in spec.collect(db, now, settings) if i.ref == ref), None)
