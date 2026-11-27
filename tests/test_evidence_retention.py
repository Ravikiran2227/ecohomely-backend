"""Evidence retention policy (read-only; nothing deletes evidence).

- normal job: 180 days from its successful quality-review resolution;
- re-clean chain: 180 days from the resolution of the entire chain;
- open review, quality issue, follow-up or legal hold: blocked;
- unresolved / stuck: flagged for Operations review, never deletable;
- the job's last-update time is not an anchor."""

from datetime import datetime, timedelta

import pytest

from app.customers.models import Customer
from app.db.session import Database
from app.evidence.models import EvidenceLegalHold, EvidenceUpload
from app.evidence.retention import RetentionBlocker as B
from app.evidence.retention import deletion_blockers, needs_operations_review
from app.jobs.completion_models import QualityIssue, QualityReview
from app.jobs.models import Job
from tests.test_evidence_lifecycle import T0, WORKER_ID, database  # noqa: F401 - `database` is a fixture

DAYS = 180
PASSED_AT = T0 + timedelta(days=2)


def _job(session, job_id: str, status: str = "completed", **extra) -> None:  # type: ignore[no-untyped-def]
    session.add(Job(id=job_id, customer_name="C", service_category="Cleaning", package_name="Deep Home Cleaning",
                    address="1 Test Street", area="Indiranagar", latitude=12.97, longitude=77.59, scheduled_at=T0,
                    estimated_duration_minutes=60, priority="normal", status=status, assigned_worker_id=WORKER_ID,
                    created_at=T0, updated_at=T0, **extra))
    session.flush()


def _review(session, job_id: str, status: str, at: datetime | None,  # type: ignore[no-untyped-def]
            issue_id: str | None = None) -> None:
    session.add(QualityReview(id=f"qr-{job_id}", job_id=job_id, status=status,
                              reviewer_id="stf-quality" if at else None, reviewed_at=at,
                              note=None if status != "failed" else "Not clean.", issue_id=issue_id))
    session.flush()


def _upload(session, upload_id: str, job_id: str, status: str = "verified",  # type: ignore[no-untyped-def]
            rejected_reason: str | None = None) -> None:
    verified = status == "verified"
    session.add(EvidenceUpload(
        id=upload_id, job_id=job_id, worker_id=WORKER_ID, evidence_type="after", client_upload_id=f"c-{upload_id}",
        status=status, declared_content_type="image/jpeg", declared_size_bytes=10,
        incoming_key=f"incoming/{job_id}/{upload_id}", expires_at=T0,
        storage_key=f"evidence/{job_id}/{upload_id}.jpg" if verified else None,
        content_type="image/jpeg" if verified else None, size_bytes=10 if verified else None,
        width_px=640 if verified else None, height_px=480 if verified else None,
        sha256=upload_id.ljust(64, "0") if verified else None, source_sha256="b" * 64 if verified else None,
        verified_at=T0 if verified else None, rejected_reason=rejected_reason, created_at=T0, updated_at=T0))
    session.flush()


def _blockers(db: Database, upload_id: str = "eup-1", now: datetime | None = None) -> list[B]:
    with db.session_factory() as session:
        return deletion_blockers(session, session.get(EvidenceUpload, upload_id),
                                 now=now or PASSED_AT + timedelta(days=DAYS + 1), retention_days=DAYS)


@pytest.fixture
def seeded(database: Database) -> Database:
    """job-1 (customer cust-1), passed review at PASSED_AT, one verified photo."""
    with database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-1", name="Asha", active=True))
        session.flush()
        _job(session, "job-1", customer_id="cust-1")
        _review(session, "job-1", "passed", PASSED_AT)
        _upload(session, "eup-1", "job-1")
    return database


def test_a_normal_job_is_kept_180_days_from_its_passed_review(seeded: Database) -> None:
    assert _blockers(seeded, now=PASSED_AT + timedelta(days=DAYS - 1)) == [B.WITHIN_RETENTION_PERIOD]
    assert _blockers(seeded, now=PASSED_AT + timedelta(days=DAYS)) == []


def test_the_jobs_last_update_is_not_an_anchor(seeded: Database) -> None:
    with seeded.session_factory() as session, session.begin():
        session.get(Job, "job-1").updated_at = PASSED_AT + timedelta(days=100)  # type: ignore[union-attr]
    assert _blockers(seeded) == []


@pytest.mark.parametrize("status, review", [
    ("quality_review", "pending"),         # review open
    ("evidence_submitted", None),          # never reviewed (stuck)
    ("completed", None),                   # completed without a recorded passed review
])
def test_unresolved_jobs_are_flagged_for_operations_and_never_deletable(
        database: Database, status: str, review: str | None) -> None:
    with database.session_factory() as session, session.begin():
        _job(session, "job-1", status=status)
        if review:
            _review(session, "job-1", review, None)
        _upload(session, "eup-1", "job-1")
    blockers = _blockers(database, now=T0 + timedelta(days=3650))
    assert B.OPERATIONS_REVIEW_REQUIRED in blockers and needs_operations_review(blockers)
    assert (B.REVIEW_OPEN in blockers) == (review == "pending")


def _chain(db: Database, *, follow_up_status: str, follow_up_review: tuple[str, datetime | None] | None,
           issue_status: str) -> None:
    """job-1 failed review -> issue -> follow-up job-2; photo eup-1 on job-1, eup-2 on job-2."""
    with db.session_factory() as session, session.begin():
        _job(session, "job-1", status="re_clean_required")
        session.add(QualityIssue(id="qi-1", job_id="job-1", issue_type="re_clean_required", status=issue_status,
                                 description="Missed a corner.",
                                 resolved_at=T0 + timedelta(days=9) if issue_status == "resolved" else None))
        session.flush()
        _review(session, "job-1", "failed", T0 + timedelta(days=1), issue_id="qi-1")
        _job(session, "job-2", status=follow_up_status, re_clean_of_job_id="job-1", re_clean_issue_id="qi-1")
        if follow_up_review:
            _review(session, "job-2", *follow_up_review)
        _upload(session, "eup-1", "job-1")
        _upload(session, "eup-2", "job-2")


def test_a_re_clean_chain_is_kept_180_days_from_the_whole_chains_resolution(database: Database) -> None:
    chain_resolved = T0 + timedelta(days=10)
    _chain(database, follow_up_status="completed", follow_up_review=("passed", chain_resolved),
           issue_status="resolved")
    for upload_id in ("eup-1", "eup-2"):  # the original job's photos follow the chain, not its own failed review
        assert _blockers(database, upload_id, now=chain_resolved + timedelta(days=DAYS - 1)) == [
            B.WITHIN_RETENTION_PERIOD]
        assert _blockers(database, upload_id, now=chain_resolved + timedelta(days=DAYS)) == []


def test_an_open_follow_up_or_issue_blocks_the_whole_chain(database: Database) -> None:
    _chain(database, follow_up_status="assigned", follow_up_review=None, issue_status="open")
    for upload_id in ("eup-1", "eup-2"):
        blockers = _blockers(database, upload_id, now=T0 + timedelta(days=3650))
        assert blockers == [B.OPERATIONS_REVIEW_REQUIRED, B.QUALITY_ISSUE_OPEN, B.FOLLOW_UP_OPEN]


def test_legal_holds_on_the_job_chain_or_customer_block_until_released(seeded: Database) -> None:
    with seeded.session_factory() as session, session.begin():
        session.add(EvidenceLegalHold(id="hold-c", customer_id="cust-1", reason="Dispute", placed_by_staff_id="stf",
                                      placed_at=T0))
    assert _blockers(seeded) == [B.LEGAL_HOLD_ACTIVE]
    with seeded.session_factory() as session, session.begin():
        hold = session.get(EvidenceLegalHold, "hold-c")
        hold.released_at, hold.released_by_staff_id, hold.release_reason = T0, "stf", "Settled"  # type: ignore[union-attr]
        session.add(EvidenceLegalHold(id="hold-j", job_id="job-1", reason="Claim", placed_by_staff_id="stf",
                                      placed_at=T0))
    assert _blockers(seeded) == [B.LEGAL_HOLD_ACTIVE]


def test_only_verified_evidence_is_considered(seeded: Database) -> None:
    with seeded.session_factory() as session, session.begin():
        _upload(session, "eup-2", "job-1", status="rejected", rejected_reason="corrupted_image")
    assert _blockers(seeded, "eup-2") == [B.NOT_VERIFIED_EVIDENCE]


def test_the_retention_setting_cannot_go_below_180_days() -> None:
    from pydantic import ValidationError

    from tests.conftest import make_settings

    assert make_settings().evidence_retention_days == 180
    with pytest.raises(ValidationError):
        make_settings(evidence_retention_days=90)
