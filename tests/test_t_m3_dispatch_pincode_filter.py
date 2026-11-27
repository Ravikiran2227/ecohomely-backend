"""T-M3, first item (handover 10H, contract E-50): Instant offers go only to partners whose approved service pincodes
include the job's pincode and whose trial or subscription is valid. A partner outside the pincode NEVER receives an offer:
not from the automatic sweep, not from a manual offer, not from "Assign directly". The rules apply while
INSTANT_GATES_ENFORCED; a job without a service pincode is not filtered by pincode. SQLite; seeded job-1005 (Cleaning)."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.autodispatch.ops import EXIT_OK, run_auto_dispatch
from app.db.session import Database
from app.dispatch.service import DispatchService, ExclusionReason
from app.gates.models import WorkerSubscription
from app.gates.pincodes import WorkerServicePincode
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.workers.models import Worker
from tests.conftest import schedule_every_day
from tests.gates_support import API, NOW, SERVABLE, gates_app, reason, seed_staff, who
from tests.test_dispatch import _cleaner  # noqa: F401 - a complete Cleaning partner (skill, qualification, capacity)

JOB = "job-1005"
OTHER = "530001"


@pytest.fixture(autouse=True)
def _setup(seeded_database: Database) -> None:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.service_pincode = SERVABLE
        job.scheduled_at = NOW + timedelta(hours=2)
    schedule_every_day(seeded_database, "w-1001")
    for worker_id in ("w-1001", "w-c2", "w-c3"):
        if worker_id != "w-1001":
            _cleaner(seeded_database, worker_id)
        with seeded_database.session_factory() as session, session.begin():
            worker = session.get(Worker, worker_id)
            assert worker is not None
            worker.auth_provider, worker.auth_subject = "firebase", f"uid-{worker_id}"  # identity: both or neither


def partner(db: Database, worker_id: str, pincodes: list[str], trial: str = "valid") -> None:
    """Approved pincodes and a trial (valid until +7 days / expired yesterday / none)."""
    with db.session_factory() as session, session.begin():
        for pincode in pincodes:
            if session.get(WorkerServicePincode, (worker_id, pincode)) is None:  # idempotent: a later call adds more
                session.add(WorkerServicePincode(worker_id=worker_id, pincode=pincode, approved_by="stf-vo1",
                                                 approved_at=NOW))
        if trial != "none" and session.get(WorkerSubscription, f"sub-{worker_id}") is None:
            ends = NOW + timedelta(days=7) if trial == "valid" else NOW - timedelta(days=1)
            session.add(WorkerSubscription(id=f"sub-{worker_id}", auth_subject=f"uid-{worker_id}", worker_id=worker_id,
                                           plan="solo", status="trial", trial_started_at=NOW - timedelta(days=8),
                                           trial_ends_at=ends, created_at=NOW, updated_at=NOW))


def candidates(db: Database, *, enforced: bool = True) -> dict[str, list[str]]:
    with db.session_factory() as session:
        job = session.get(Job, JOB)
        found = DispatchService(session, NOW, onboarding_rules=enforced).find_candidates(job)  # type: ignore[arg-type]
        return {c.worker_id: sorted(r.value for r in c.exclusion_reasons) for c in found}


def sweep(db: Database, at: Any = NOW, *, enforced: bool = True) -> dict[str, Any]:
    code, report = run_auto_dispatch(db, run_id="t-m3", offer_ttl_minutes=5, max_attempts=5, batch=50, max_minutes=1,
                                     onboarding_rules=enforced, clock=lambda: at)
    assert code == EXIT_OK, report
    return report


def offers(db: Database) -> list[tuple[str, str]]:
    with db.session_factory() as session:
        return [(o.worker_id, o.status) for o in session.scalars(select(JobOffer).where(JobOffer.job_id == JOB)
                                                                  .order_by(JobOffer.offered_at))]


def test_only_a_partner_approved_for_the_pincode_with_a_valid_trial_is_a_candidate(seeded_database: Database) -> None:
    partner(seeded_database, "w-1001", [OTHER])  # approved elsewhere
    partner(seeded_database, "w-c2", [SERVABLE, OTHER])
    partner(seeded_database, "w-c3", [SERVABLE], trial="expired")
    found = candidates(seeded_database)
    assert found["w-c2"] == []
    assert found["w-1001"] == [ExclusionReason.PINCODE_NOT_APPROVED.value]
    assert found["w-c3"] == [ExclusionReason.SUBSCRIPTION_INACTIVE.value]
    # a partner with neither: both reasons
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, "w-c3").auth_subject = "uid-nobody"  # type: ignore[union-attr]  # no trial under this uid
    assert candidates(seeded_database)["w-c3"] == ["subscription_inactive"]  # approved for the pincode, no trial now


def test_the_sweep_offers_only_inside_the_pincode(seeded_database: Database) -> None:
    partner(seeded_database, "w-1001", [OTHER])
    partner(seeded_database, "w-c2", [SERVABLE])
    report = sweep(seeded_database)
    assert report["offered"] == [JOB]
    assert offers(seeded_database) == [("w-c2", "pending")]


def test_a_partner_outside_the_pincode_never_gets_an_offer(seeded_database: Database) -> None:
    partner(seeded_database, "w-1001", [OTHER])  # the only partner who would otherwise be offered
    partner(seeded_database, "w-c2", [OTHER])
    partner(seeded_database, "w-c3", [OTHER])
    at = NOW
    for _ in range(6):  # many sweeps over time: nobody is ever offered the job
        report = sweep(seeded_database, at)
        assert report["offered"] == [] and report["no_candidate"] in ([JOB], [])
        at += timedelta(minutes=6)
    assert offers(seeded_database) == []
    # a partner approved for the pincode arrives later and is offered at once
    partner(seeded_database, "w-c2", [SERVABLE])
    assert sweep(seeded_database, at)["offered"] == [JOB]
    assert offers(seeded_database) == [("w-c2", "pending")]


def test_a_manual_offer_and_direct_assignment_to_an_outside_partner_are_refused(seeded_database: Database,
                                                                                tmp_path: Path) -> None:
    partner(seeded_database, "w-1001", [OTHER])
    for client in gates_app(seeded_database, tmp_path / "kyc"):
        body = {"worker_id": "w-1001", "reason_code": "customer_request"}
        refused = client.post(f"{API}/operations/jobs/{JOB}/assign", headers={**who("io1"), "Idempotency-Key":
                              "00000000-0000-4000-8000-000000000001"}, json=body)
        assert refused.status_code == 409 and reason(refused) == "worker_excluded"
        assert ExclusionReason.PINCODE_NOT_APPROVED.value in refused.json()["error"]["details"]["exclusion_reasons"]
        preview = client.post(f"{API}/operations/dispatch/jobs/{JOB}/preview", headers=who("io1"), json={})
        if preview.status_code == 200:
            row = {c["worker_id"]: c for c in preview.json()["candidates"]}["w-1001"]
            assert ExclusionReason.PINCODE_NOT_APPROVED.value in row["exclusion_reasons"]
        offer = client.post(f"{API}/operations/dispatch/jobs/{JOB}/offer", headers=who("io1"),
                            json={"worker_id": "w-1001", "valid_for_minutes": 5})
        assert offer.status_code in (403, 409), offer.text  # never created
    from app.core.errors import ApiError

    with seeded_database.session_factory() as session:  # the manual offer path (the service behind the dev/ops route)
        with pytest.raises(ApiError) as refused_offer:
            DispatchService(session, NOW, onboarding_rules=True).offer_job(
                JOB, valid_for=timedelta(minutes=5), worker_id="w-1001", requested_by="stf-io1")
        assert refused_offer.value.status_code == 409
    assert offers(seeded_database) == []
    with seeded_database.session_factory() as session:
        job = session.get(Job, JOB)
        assert job is not None and (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)


def test_an_expired_trial_blocks_new_offers_and_an_active_subscription_does_not(seeded_database: Database) -> None:
    partner(seeded_database, "w-c2", [SERVABLE], trial="expired")
    partner(seeded_database, "w-c3", [SERVABLE], trial="none")
    assert sweep(seeded_database)["offered"] == []
    with seeded_database.session_factory() as session, session.begin():
        sub = session.get(WorkerSubscription, "sub-w-c2")
        assert sub is not None
        sub.status, sub.expires_at = "active", NOW + timedelta(days=300)  # a paid subscription
    assert sweep(seeded_database)["offered"] == [JOB]
    assert offers(seeded_database) == [("w-c2", "pending")]


def test_the_rules_are_off_without_gate_enforcement_and_for_a_job_without_a_pincode(seeded_database: Database) -> None:
    partner(seeded_database, "w-c2", [OTHER], trial="none")
    off = candidates(seeded_database, enforced=False)
    assert off["w-c2"] == [] and off["w-1001"] == []  # earlier behaviour: no pincode or subscription rule
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        assert job is not None
        job.service_pincode = None
    on = candidates(seeded_database)
    assert ExclusionReason.PINCODE_NOT_APPROVED.value not in on["w-c2"]  # no pincode on the job: no pincode rule
    assert ExclusionReason.SUBSCRIPTION_INACTIVE.value in on["w-c2"]  # the subscription rule still applies


def test_rejection_moves_to_the_next_approved_partner_in_sequence(seeded_database: Database) -> None:
    """Sequential offers (E-50): one pending offer at a time; a rejection or expiry offers the next candidate only."""
    for worker_id in ("w-1001", "w-c2", "w-c3"):
        partner(seeded_database, worker_id, [SERVABLE])
    first = sweep(seeded_database)
    assert first["offered"] == [JOB] and len(offers(seeded_database)) == 1
    assert sweep(seeded_database, NOW + timedelta(minutes=1))["offered"] == []  # still one pending offer
    assert len(offers(seeded_database)) == 1
    order = []
    at = NOW
    for _ in range(2):  # offer 1 expires -> offer 2; offer 2 expires -> offer 3 (still pending)
        at += timedelta(minutes=6)  # the pending offer ran out (5-minute window)
        sweep(seeded_database, at)
        order = [w for w, _ in offers(seeded_database)]
    assert sorted(order) == ["w-1001", "w-c2", "w-c3"] and len(set(order)) == 3  # each partner at most once
    assert [s for _, s in offers(seeded_database)].count("pending") == 1
    assert [s for _, s in offers(seeded_database)].count("expired") == 2
