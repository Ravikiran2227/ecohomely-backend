"""T-M2b (contract E-56): what the customer may be told about the assigned partner beyond their first name: whether they are
VERIFIED (an approved KYC application: gate 3 passed) and which verified KYC photo file shows them. Never a phone number,
a document, or any other personal data."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.kyc.models import KycUpload, KycUploadStatus
from app.onboarding.models import ApplicationStatus, WorkerApplication, WorkerKycDocument


def verification_of(session: Session, worker_id: str) -> tuple[bool, str | None]:
    """(verified, photo upload id). A worker with no application (created before onboarding existed) is not verified."""
    application = session.scalar(select(WorkerApplication).where(
        WorkerApplication.worker_id == worker_id, WorkerApplication.status == ApplicationStatus.APPROVED.value))
    if application is None:
        return False, None
    upload_id = session.scalar(select(WorkerKycDocument.upload_id).where(
        WorkerKycDocument.application_id == application.id, WorkerKycDocument.doc_type == "photo",
        WorkerKycDocument.status == "verified"))
    if upload_id is None:
        return True, None
    upload = session.get(KycUpload, upload_id)
    if upload is None or upload.status != KycUploadStatus.VERIFIED.value:  # deleted after retention: no photo
        return True, None
    return True, upload_id
