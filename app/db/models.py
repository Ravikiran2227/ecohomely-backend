"""Imports every ORM model so `Base.metadata` is complete (Alembic, tests)."""

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.customers.models import Customer
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.evidence.models import EvidenceAccessLog, EvidenceLegalHold, EvidenceUpload
from app.incidents.models import Incident, IncidentEvent, IncidentNote
from app.instant_settings.models import InstantSetting
from app.jobroom.models import JobMessage
from app.wallet.models import BankAccount, JobTip, Withdrawal
from app.jobs.completion_models import (
    CustomerConfirmation, JobChecklistItem, JobEvidence, QualityIssue, QualityReview,
)
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.maintenance.models import MaintenanceCursor, MaintenanceLock
from app.offers.models import JobOffer
from app.payments.models import Payment, PaymentAttempt, PaymentWebhookEvent, Refund
from app.scope_changes.models import ScopeChange, ScopeChangeEvent
from app.schedule.models import WorkerScheduleEntry, WorkerScheduleException, WorkerScheduleExceptionBlock
from app.staff.models import StaffMember, StaffRoleGrant
from app.territories.models import ServiceTerritory, WorkerServiceTerritory
from app.training.models import TrainingAssessment, WorkerTrainingAssignment
from app.workers.models import Worker
# Instant Cycle 3 (migration 0025)
from app.autodispatch.models import DispatchAttempt
from app.extra_work.models import ExtraWorkEvent, ExtraWorkItem
from app.notifications.models import DeviceToken, Notification
from app.onboarding.models import WorkerApplication, WorkerApplicationEvent, WorkerKycDocument
from app.otp.models import JobOtp
# Instant Cycle 4 (migration 0026)
from app.activation.models import WorkerStatusEvent
from app.alerts.models import AlertAcknowledgement, AlertEscalation
from app.notifications.models import NotificationDelivery
from app.scheduler.models import SchedulerHeartbeat
# T-B1 (migration 0027)
from app.idempotency.models import IdempotencyRecord
from app.service_area.status_models import (
    ServiceAreaAuditEvent, ServiceAreaPincode, ServiceAreaStatusChange, ServiceAreaWaitlist,
)
# T2-M1 (migration 0030): the consent ledger; `app.consent.waitlist` copies each new waitlist consent into it.
from app.consent.models import ConsentRecord
from app.consent import waitlist as _consent_waitlist  # noqa: F401 - registers the waitlist -> ledger listener
# T2-M3 (migration 0032): the generic staff audit log (E-126); department-head proposals live in app.staff.models.
from app.audit.models import StaffAuditEvent
# T-M2b (migration 0035): onboarding gates, minimal trial record, approved service pincodes, KYC upload records.
from app.gates.models import WorkerGateDecision, WorkerSubscription
from app.gates.pincodes import WorkerServicePincode
from app.kyc.models import KycUpload
# T-M2b (migration 0038): live travel tracking.
from app.tracking.models import JobLocationPoint, JobShareLink, JobShareView
# T-M3 (migration 0039): two-way ratings and two-person refund requests.
from app.ratings.models import JobRating
from app.refunds.models import RefundRequest
# T-I (migration 0040): support tickets.
from app.support.models import SupportTicket, TicketMessage
# T2-M4 (migration 0036): earnings ledger and payouts; `app.earnings.ledger` credits each completed job.
from app.earnings.models import EarningEntry
from app.payouts.models import PayoutBatch, PayoutHold, PayoutLine, PayoutWeekClosure
from app.earnings import ledger as _earnings_ledger  # noqa: F401 - registers the job.completed -> ledger listener
# T2-M5 (migration 0037): SOS alerts and notes.
from app.sos.models import SosAlert, SosNote
# T2-M6 (no migration): journey notification triggers (job, payment, refund and gate events -> outbox rows).
from app.notifications import journey as _journey_notifications  # noqa: F401 - registers the listeners
# S1-T3 (migration 0044): Team partners and subscription orders.
from app.subscriptions.models import SubscriptionOrder
from app.teams.models import WorkerTeam, WorkerTeamInvite, WorkerTeamMember
from app.tolet.models import ToletEvent, ToletListingState, ToletOrder, ToletReviewItem
from app.reconciliation.models import KpiSnapshot, ReconciliationGap, ReconciliationRun
from app.stafftools.models import RevealGrant, StaffPresence, StaffSavedView, SystemIncidentAck
from app.regular_rm.models import RegularRmBooking, RegularRmEvent
from app.ratings.moderation_models import ReviewModeration
from app.workspace.models import DepartmentHandoff, WorkItemAssignment
from app.regular_pay.models import RegularPaymentEvent, RegularPaymentOrder
from app.amc.models import CustomerSubscription, CustomerSubscriptionVisit
from app.marketing.agency_models import (
    AgencyAccessGrant, AgencyAccessNotice, AgencyAccessReview, AgencyPerson, MarketingAgency,
)
from app.marketing.campaign_models import CampaignRecipient, MarketingCampaign, MarketingSegment
from app.marketing.coupon_models import CouponAttempt, CouponRedemption, MarketingCoupon
from app.marketing.d13_models import MarketingLead, SocialCalendarEntry
from app.marketing.referral_models import CustomerReferral, CustomerReferralCode
from app.communication.models import ChatModerationDecision, ChatOversightGrant
from app.content.models import ContentCounter, ContentItem
from app.workspace.parity_models import (
    Announcement, AppVersionProposal, ExportRequest, PartnerReReview, StaffAccessProposal, StaffNotificationRead,
)

__all__ = [
    "InstantSetting", "JobMessage", "BankAccount", "JobTip", "Withdrawal",
    "Customer", "CustomerConfirmation", "EvidenceAccessLog", "EvidenceLegalHold", "EvidenceUpload", "Incident", "IncidentEvent", "IncidentNote", "Job", "JobChecklistItem", "JobEvent", "JobEvidence", "JobOffer", "MaintenanceCursor", "Payment", "PaymentAttempt", "PaymentWebhookEvent", "Refund", "MaintenanceLock", "QualityIssue",
    "QualityReview", "ScopeChange", "ScopeChangeEvent", "ServiceTerritory", "StaffMember", "StaffRoleGrant", "TrainingAssessment", "Worker", "WorkerAvailability", "WorkerCapacity",
    "WorkerQualification", "WorkerScheduleEntry", "WorkerScheduleException", "WorkerScheduleExceptionBlock",
    "WorkerServiceTerritory", "WorkerSkill",
    "WorkerTrainingAssignment",
    "DeviceToken", "DispatchAttempt", "ExtraWorkEvent", "ExtraWorkItem", "JobOtp", "Notification",
    "WorkerApplication", "WorkerApplicationEvent", "WorkerKycDocument",
    "WorkerStatusEvent", "AlertAcknowledgement", "AlertEscalation", "NotificationDelivery", "SchedulerHeartbeat",
    "ServiceAreaAuditEvent", "ServiceAreaPincode", "ServiceAreaStatusChange", "ServiceAreaWaitlist", "IdempotencyRecord",
    "ConsentRecord", "StaffAuditEvent", "WorkerGateDecision", "WorkerSubscription", "WorkerServicePincode", "KycUpload",
    "JobLocationPoint", "JobShareLink", "JobShareView", "JobRating", "RefundRequest", "SupportTicket", "TicketMessage",
    "EarningEntry", "PayoutBatch", "PayoutHold", "PayoutLine", "PayoutWeekClosure", "SosAlert", "SosNote",
    "SubscriptionOrder", "WorkerTeam", "WorkerTeamInvite", "WorkerTeamMember",
    "ToletEvent", "ToletListingState", "ToletOrder", "ToletReviewItem",
    "KpiSnapshot", "ReconciliationGap", "ReconciliationRun",
    "RevealGrant", "StaffPresence", "StaffSavedView", "SystemIncidentAck", "RegularRmBooking", "RegularRmEvent", "ReviewModeration",
    "DepartmentHandoff", "WorkItemAssignment",
    "Announcement", "AppVersionProposal", "ExportRequest", "PartnerReReview", "StaffAccessProposal",
    "StaffNotificationRead", "RegularPaymentEvent", "RegularPaymentOrder",
    "CustomerSubscription", "CustomerSubscriptionVisit",
    "AgencyAccessGrant", "AgencyAccessNotice", "AgencyAccessReview", "AgencyPerson", "MarketingAgency",
    "CampaignRecipient", "MarketingCampaign", "MarketingSegment", "MarketingLead", "SocialCalendarEntry",
    "CouponAttempt", "CouponRedemption", "MarketingCoupon", "CustomerReferral", "CustomerReferralCode",
    "ChatModerationDecision", "ChatOversightGrant", "ContentCounter", "ContentItem",
]
