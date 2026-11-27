"""T-M3 (contract E-90, E-91, E-92, E-95, E-96; decisions D4, D6; Sprint Pack section 1):

- TWO-WAY RATINGS within a 7-day window, once each, tags from a list, no automatic consequence;
- the CANCEL and REFUND rules by stage: automatic full refund before travel, the provisional call-out fee after travel starts,
  support from `in_progress`; staff cancel with fault codes (automatic full refund before travel, staff review after);
- the TWO-PERSON refund request: the requester cannot approve, nothing is paid until a different person approves.
SQLite; the mock payment provider; the test clock."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.jobs.events import JobEvent, JobEventType
from app.jobs.models import Job
from app.payments.models import Payment, Refund
from app.ratings.models import JobRating
from tests.gates_support import key as idem, reason, who
from tests.journey_support import (
    ADVANCE, API, BALANCE, CUSTOMER, NOW, OTHER_CUSTOMER, PARTNER, book_and_pay, mvp_app, pay, payments_of, prepare,
    stage,
)

FEE = 15_000


@pytest.fixture
def clock() -> list:
    return [NOW]


@pytest.fixture
def db(seeded_database: Database) -> Database:
    prepare(seeded_database)
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: list) -> Iterator[TestClient]:
    yield from mvp_app(db, tmp_path, clock)


def booked(client: TestClient, n: int = 1) -> str:
    return book_and_pay(client, key=f"journey-{n:04d}")["id"]


def refunds_of(db: Database, job_id: str) -> list[Refund]:
    with db.session_factory() as session:
        return list(session.scalars(select(Refund).join(Payment, Payment.id == Refund.payment_id)
                                    .where(Payment.job_id == job_id).order_by(Refund.created_at, Refund.id)))


def job_of(db: Database, job_id: str) -> Job:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        session.expunge(job)
        return job


# --- ratings ---------------------------------------------------------------------------------------------------------


def complete(db: Database, job_id: str, clock: list) -> None:
    """The job is COMPLETED: status and the `quality_passed` event (the start of the rating window)."""
    stage(db, job_id, "completed")
    with db.session_factory() as session, session.begin():
        session.add(JobEvent(job_id=job_id, event_type=JobEventType.QUALITY_PASSED.value, from_status="quality_review",
                             to_status="completed", actor_type="system", created_at=clock[0]))


def rate(client: TestClient, job_id: str, who_: str, body: dict):
    url = (f"{API}/customer/jobs/{job_id}/rating", CUSTOMER) if who_ == "customer" else (
        f"{API}/worker/jobs/{job_id}/rating", PARTNER)
    return client.post(url[0], headers=url[1], json=body)


def test_both_parties_rate_once_after_completion(client: TestClient, db: Database, clock: list) -> None:
    job = booked(client)
    stage(db, job, "evidence_submitted")
    early = rate(client, job, "customer", {"stars": 5})
    assert early.status_code == 409 and reason(early) == "rating_not_allowed"  # not completed yet
    complete(db, job, clock)
    first = rate(client, job, "customer", {"stars": 5, "tags": ["polite", "on_time"], "comment": "  Lovely  "})
    assert first.status_code == 201, first.text
    assert (first.json()["party"], first.json()["stars"], first.json()["tags"], first.json()["comment"]) == (
        "customer", 5, ["on_time", "polite"], "Lovely")
    assert rate(client, job, "partner", {"stars": 4}).status_code == 201
    again = rate(client, job, "customer", {"stars": 1})
    assert again.status_code == 409 and reason(again) == "rating_exists"
    with db.session_factory() as session:
        assert sorted((r.party, r.stars) for r in session.scalars(select(JobRating))) == [("customer", 5), ("partner", 4)]
    mine = client.get(f"{API}/customer/jobs/{job}/rating", headers=CUSTOMER).json()
    assert mine["rating"]["stars"] == 5 and mine["window_closes_at"].startswith("2030-01-08T06:00:00")
    assert "polite" in mine["allowed_tags"]


@pytest.mark.parametrize("body", [{"stars": 0}, {"stars": 6}, {"stars": "5"}, {"stars": 4.5}, {}, {"stars": 5, "x": 1},
                                  {"stars": 5, "tags": ["rude_tag"]}, {"stars": 5, "comment": "x" * 501},
                                  {"stars": 5, "tags": ["polite"] * 6}])
def test_invalid_ratings_are_refused_and_stored_nowhere(client: TestClient, db: Database, clock: list,
                                                         body: dict) -> None:
    job = booked(client)
    complete(db, job, clock)
    assert rate(client, job, "customer", body).status_code in (422,)
    with db.session_factory() as session:
        assert session.scalars(select(JobRating)).first() is None


def test_the_rating_window_closes_after_seven_days(client: TestClient, db: Database, clock: list) -> None:
    job = booked(client)
    complete(db, job, clock)
    clock[0] = NOW + timedelta(days=6, hours=23)
    assert rate(client, job, "customer", {"stars": 3}).status_code == 201
    clock[0] = NOW + timedelta(days=7)
    late = rate(client, job, "partner", {"stars": 3})
    assert late.status_code == 409 and reason(late) == "rating_window_closed"


def test_only_the_owner_and_the_assigned_partner_rate(client: TestClient, db: Database, clock: list) -> None:
    job = booked(client)
    complete(db, job, clock)
    other = client.post(f"{API}/customer/jobs/{job}/rating", headers=OTHER_CUSTOMER, json={"stars": 1})
    assert other.status_code == 403
    stranger = client.post(f"{API}/worker/jobs/{job}/rating", headers={"Authorization": "Bearer dev:w-2002:employee"},
                           json={"stars": 1})
    assert stranger.status_code == 403
    assert client.post(f"{API}/customer/jobs/{job}/rating", json={"stars": 5}).status_code == 401


def test_staff_read_both_ratings_and_the_aggregate_is_recomputed(client: TestClient, db: Database, clock: list) -> None:
    first, second = booked(client, 1), booked(client, 2)
    for job, stars in ((first, 5), (second, 2)):
        complete(db, job, clock)
        assert rate(client, job, "customer", {"stars": stars}).status_code == 201
        if job == first:
            assert rate(client, job, "partner", {"stars": 4}).status_code == 201
    view = client.get(f"{API}/operations/jobs/{first}/ratings", headers=who("qr1")).json()
    assert sorted(r["party"] for r in view["ratings"]) == ["customer", "partner"]
    assert view["partner_aggregate"] == {"worker_id": "w-1001", "count": 2, "average": 3.5}  # (5 + 2) / 2, all jobs
    for name in ("io1", "cs1", "au1", "dh4"):
        assert client.get(f"{API}/operations/jobs/{first}/ratings", headers=who(name)).status_code == 200, name
    for name in ("tr1", "fo1"):
        assert client.get(f"{API}/operations/jobs/{first}/ratings", headers=who(name)).status_code == 403, name
    # a rating changes nothing about the partner: no deactivation, no automatic consequence
    from app.workers.models import Worker

    with db.session_factory() as session:
        assert session.get(Worker, "w-1001").active is True  # type: ignore[union-attr]


# --- customer cancel by stage ----------------------------------------------------------------------------------------


def cancel(client: TestClient, job_id: str, reason_code: str = "changed_mind", **extra):
    return client.post(f"{API}/customer/jobs/{job_id}/cancel", headers=CUSTOMER, json={"reason": reason_code, **extra})


@pytest.mark.parametrize("status, worker", [("requested", None), ("validated", None), ("ready_for_dispatch", None),
                                            ("assigned", "w-1001"), ("accepted", "w-1001")])
def test_cancel_before_travel_is_a_full_automatic_refund(client: TestClient, db: Database, status: str,
                                                          worker: str | None) -> None:
    job = booked(client)
    stage(db, job, status, worker)
    terms = client.get(f"{API}/customer/jobs/{job}/cancellation", headers=CUSTOMER).json()
    assert (terms["allowed"], terms["refund_minor"], terms["call_out_fee_minor"], terms["refund_path"]) == (
        True, ADVANCE, 0, "automatic")
    done = cancel(client, job)
    assert done.status_code == 200 and done.json()["stage"]["code"] != "completed"
    assert [(r.amount_minor, r.reason, r.status) for r in refunds_of(db, job)] == [(ADVANCE, "cancellation", "processed")]
    row = job_of(db, job)
    assert (row.status, row.cancellation_reason, row.cancelled_by_type, row.cancellation_fee_minor,
            row.cancellation_policy_version) == ("cancelled", "changed_mind", "customer", 0, 2)
    assert cancel(client, job).status_code == 200 and len(refunds_of(db, job)) == 1  # repeating changes nothing


@pytest.mark.parametrize("status", ["en_route", "arrived", "scope_confirmed"])
def test_cancel_after_travel_starts_keeps_the_provisional_call_out_fee(client: TestClient, db: Database,
                                                                       status: str) -> None:
    job = booked(client)
    stage(db, job, status)
    terms = client.get(f"{API}/customer/jobs/{job}/cancellation", headers=CUSTOMER).json()
    assert (terms["allowed"], terms["call_out_fee_minor"], terms["refund_minor"], terms["fee_table_version"]) == (
        True, FEE, ADVANCE - FEE, "callout-test-v1")
    assert cancel(client, job, "wrong_address").status_code == 200
    assert [r.amount_minor for r in refunds_of(db, job)] == [ADVANCE - FEE]  # captured minus the fee
    row = job_of(db, job)
    assert (row.cancellation_fee_minor, row.cancellation_policy_version) == (FEE, 2)
    [event] = [e for e in _events(db, job) if e.event_type == "cancelled"]
    assert event.details["fee_table_version"] == "callout-test-v1" and event.details["from_status"] == status


def _events(db: Database, job_id: str) -> list[JobEvent]:
    with db.session_factory() as session:
        return list(session.scalars(select(JobEvent).where(JobEvent.job_id == job_id)))


def test_the_call_out_fee_never_exceeds_what_was_paid_and_covers_the_balance_too(client: TestClient,
                                                                                 db: Database) -> None:
    job = booked(client)
    stage(db, job, "scope_confirmed")
    # the balance is captured as well: everything captured minus the fee is refunded, the balance first
    from app.payments.models import PaymentKind

    with db.session_factory() as session, session.begin():
        balance = Payment(id="pay-bal-1", job_id=job, kind=PaymentKind.BALANCE.value, sequence=1, provider="mock",
                          provider_order_id="order_bal_1", receipt="rcpt-bal-1", amount_minor=BALANCE, currency="INR",
                          status="captured", provider_payment_id="pp_bal_1", captured_at=NOW, refunded_minor=0,
                          expires_at=NOW + timedelta(minutes=15), created_at=NOW, updated_at=NOW)
        session.add(balance)
    assert cancel(client, job).status_code == 200
    by_payment = {r.payment_id: r.amount_minor for r in refunds_of(db, job)}
    assert by_payment["pay-bal-1"] == BALANCE and sum(by_payment.values()) == ADVANCE + BALANCE - FEE


@pytest.mark.parametrize("status", ["in_progress", "checklist_completed", "evidence_submitted"])
def test_from_work_in_progress_the_customer_must_use_support(client: TestClient, db: Database, status: str) -> None:
    job = booked(client)
    stage(db, job, status)
    terms = client.get(f"{API}/customer/jobs/{job}/cancellation", headers=CUSTOMER).json()
    assert (terms["allowed"], terms["blocked_reason"], terms["refund_path"]) == (
        False, "cancel_not_allowed_use_support", "support")
    refused = cancel(client, job)
    assert refused.status_code == 409 and reason(refused) == "cancel_not_allowed_use_support"
    assert job_of(db, job).status == status and refunds_of(db, job) == []  # nothing changed, nothing refunded


def test_the_customer_reason_list_and_the_note_for_other(client: TestClient, db: Database) -> None:
    job = booked(client)
    for ok in ("changed_mind", "wrong_service", "wrong_address", "found_other", "price"):
        assert ok in {"changed_mind", "wrong_service", "wrong_address", "found_other", "price"}
    assert cancel(client, job, "teleported").status_code == 422
    no_note = cancel(client, job, "other")
    assert no_note.status_code == 422 and reason(no_note) == "note_required"
    assert cancel(client, job, "other", note="  family emergency ").status_code == 200
    [event] = [e for e in _events(db, job) if e.event_type == "cancelled"]
    assert event.details["note"] == "family emergency"
    for new_job, code in ((booked(client, 2), "wrong_service"), (booked(client, 3), "price"),
                          (booked(client, 4), "found_other"), (booked(client, 5), "change_of_plans")):  # legacy value too
        assert cancel(client, new_job, code).status_code == 200, code
    assert cancel(client, booked(client, 6), "changed_mind", extra=1).status_code == 422


def test_another_customer_cannot_cancel(client: TestClient, db: Database) -> None:
    job = booked(client)
    other = client.post(f"{API}/customer/jobs/{job}/cancel", headers=OTHER_CUSTOMER, json={"reason": "changed_mind"})
    assert other.status_code == 403 and job_of(db, job).status == "requested"


# --- staff cancel (E-92) -------------------------------------------------------------------------------------------------


def staff_cancel(client: TestClient, job_id: str, code: str, name: str = "io1", **extra):
    return client.post(f"{API}/operations/jobs/{job_id}/cancel", headers=who(name), json={"reason_code": code, **extra})


@pytest.mark.parametrize("code", ["partner_fault", "partner_no_show", "platform_fault"])
@pytest.mark.parametrize("status", ["ready_for_dispatch", "assigned", "accepted"])
def test_a_fault_before_travel_is_refunded_in_full_automatically(client: TestClient, db: Database, code: str,
                                                                 status: str) -> None:
    job = booked(client)
    stage(db, job, status, "w-1001" if status != "ready_for_dispatch" else None)
    done = staff_cancel(client, job, code)
    assert done.status_code == 200, done.text
    assert (done.json()["refund_path"], done.json()["refund_minor"], done.json()["status"]) == (
        "automatic", ADVANCE, "cancelled")
    assert [r.amount_minor for r in refunds_of(db, job)] == [ADVANCE]


@pytest.mark.parametrize("code", ["partner_fault", "partner_no_show", "platform_fault"])
@pytest.mark.parametrize("status", ["en_route", "arrived", "in_progress"])
def test_a_fault_from_travel_onward_goes_to_staff_review_and_pays_nothing_by_itself(
        client: TestClient, db: Database, code: str, status: str) -> None:
    job = booked(client)
    stage(db, job, status)
    done = staff_cancel(client, job, code)
    assert done.status_code == 200
    assert (done.json()["refund_path"], done.json()["refund_minor"]) == ("staff_review", 0)
    assert refunds_of(db, job) == [] and job_of(db, job).status == "cancelled"


@pytest.mark.parametrize("code", ["customer_request", "duplicate_request", "out_of_area", "safety_concern"])
def test_other_codes_refund_before_assignment_and_need_a_request_after_it(client: TestClient, db: Database,
                                                                          code: str) -> None:
    early = booked(client, 1)
    stage(db, early, "ready_for_dispatch", None)
    assert staff_cancel(client, early, code).json()["refund_path"] == "automatic"
    assert [r.amount_minor for r in refunds_of(db, early)] == [ADVANCE]
    later = booked(client, 2)
    stage(db, later, "accepted")
    assert staff_cancel(client, later, code).json()["refund_path"] == "staff_review"
    assert refunds_of(db, later) == []


def test_no_partner_assigned_before_assignment_is_a_full_automatic_refund(client: TestClient, db: Database) -> None:
    job = booked(client)
    stage(db, job, "ready_for_dispatch", None)
    done = staff_cancel(client, job, "no_partner_assigned")
    assert (done.json()["refund_path"], done.json()["refund_minor"]) == ("automatic", ADVANCE)


def test_staff_cancel_rules_roles_note_and_idempotency(client: TestClient, db: Database) -> None:
    job = booked(client)
    stage(db, job, "ready_for_dispatch", None)
    for name in ("cs1", "tr1", "fo1", "dh2"):  # no role / a head of another department
        assert staff_cancel(client, job, "customer_request", name).status_code == 403, name
    assert staff_cancel(client, job, "other").status_code == 422  # `other` needs a note
    assert staff_cancel(client, job, "bored").status_code == 422
    assert staff_cancel(client, job, "customer_request", "dh4").status_code == 200  # the head of D4
    again = staff_cancel(client, job, "customer_request")
    assert again.status_code == 200 and len(refunds_of(db, job)) == 1  # repeating changes nothing
    with db.session_factory() as session:
        kinds = [e.kind for e in session.scalars(select(StaffAuditEvent))]
    assert kinds.count("job.cancelled") == 2  # each successful call is audited
    done = booked(client, 2)
    stage(db, done, "completed")
    late = staff_cancel(client, done, "customer_request")
    assert late.status_code == 409 and reason(late) == "finished"


# --- the two-person refund request (E-95, E-96) ----------------------------------------------------------------------------


def request_refund(client: TestClient, payment_id: str, amount: int = 1000, name: str = "cs1", n: int = 1, **extra):
    return client.post(f"{API}/operations/payments/{payment_id}/refund-requests", headers={**who(name), **idem(n)},
                       json={"amount_minor": amount, "reason": "service_issue", **extra})


def decide_refund(client: TestClient, request_id: str, decision: str = "approve", name: str = "fa1", **extra):
    return client.post(f"{API}/operations/refund-requests/{request_id}/decision", headers=who(name),
                       json={"decision": decision, **extra})


def test_the_requester_cannot_approve_and_a_different_person_executes_the_refund(client: TestClient,
                                                                                db: Database) -> None:
    job = booked(client)
    [advance] = payments_of(db, job)
    created = request_refund(client, advance.id, 2000, note="goodwill after a late visit")
    assert created.status_code == 201, created.text
    item = created.json()
    assert (item["kind"], item["status"], item["amount_minor"], item["proposed_by"]) == ("refund", "pending", 2000,
                                                                                         "stf-cs1")
    assert refunds_of(db, job) == []  # NOTHING is paid by a request
    # CS1 is not an approver; and a requester with an approving role is refused too (separation of duties)
    assert decide_refund(client, item["id"], name="cs1").status_code == 403
    from app.staff.models import StaffRoleGrant

    with db.session_factory() as session, session.begin():
        session.add(StaffRoleGrant(id="g-cs1-fa", staff_id="stf-cs1", role="fa", granted_by="test"))
    refused = decide_refund(client, item["id"], name="cs1")
    assert refused.status_code == 409 and reason(refused) == "separation_of_duties"
    assert refunds_of(db, job) == []
    with db.session_factory() as session:
        kinds = [(e.kind, e.actor, e.reason_code) for e in session.scalars(select(StaffAuditEvent))]
    assert ("approval.refused", "stf-cs1", "separation_of_duties") in kinds  # the refused attempt is audited
    approved = decide_refund(client, item["id"], name="fa1")
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    [refund] = refunds_of(db, job)
    assert (refund.amount_minor, refund.reason, refund.status, refund.requested_by_id) == (
        2000, "service_issue", "processed", "stf-fa1")
    assert approved.json()["refund_id"] == refund.id and approved.json()["decided_by"] == "stf-fa1"
    again = decide_refund(client, item["id"], name="fa1")
    assert again.status_code == 409 and reason(again) == "already_decided"
    assert len(refunds_of(db, job)) == 1  # the refund was made once
    assert payments_of(db, job)[0].refunded_minor == 2000


def test_a_rejection_pays_nothing_and_needs_a_reason(client: TestClient, db: Database) -> None:
    job = booked(client)
    [advance] = payments_of(db, job)
    item = request_refund(client, advance.id, 500).json()
    no_reason = decide_refund(client, item["id"], "reject")
    assert no_reason.status_code == 422 and reason(no_reason) == "note_required"
    rejected = decide_refund(client, item["id"], "reject", reason_code="not_justified")
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert refunds_of(db, job) == [] and payments_of(db, job)[0].refunded_minor == 0


def test_requests_cannot_exceed_what_can_still_be_refunded(client: TestClient, db: Database) -> None:
    job = booked(client)
    [advance] = payments_of(db, job)
    assert request_refund(client, advance.id, ADVANCE + 1, n=1).status_code == 409
    first = request_refund(client, advance.id, ADVANCE - 1000, n=2)
    assert first.status_code == 201
    over = request_refund(client, advance.id, 2000, n=3)  # the pending request already holds the rest
    assert over.status_code == 409 and reason(over) == "refund_exceeds_refundable"
    assert over.json()["error"]["details"]["refundable_minor"] == 1000
    assert request_refund(client, advance.id, 1000, n=4).status_code == 201
    assert request_refund(client, advance.id, 0, n=5).status_code == 422
    assert decide_refund(client, first.json()["id"], name="fa1").status_code == 200
    assert payments_of(db, job)[0].refunded_minor == ADVANCE - 1000


def test_an_unpaid_payment_cannot_be_refunded_and_the_request_is_idempotent(client: TestClient, db: Database) -> None:
    from tests.journey_support import JOBS, PACKAGE

    unpaid = client.post(JOBS, headers={**CUSTOMER, "Idempotency-Key": "journey-unpaid"}, json=PACKAGE).json()
    [pending] = payments_of(db, unpaid["id"])
    refused = request_refund(client, pending.id)
    assert refused.status_code == 409 and reason(refused) == "payment_not_captured"
    job = booked(client)
    [advance] = payments_of(db, job)
    first = request_refund(client, advance.id, 700, n=9)
    replay = request_refund(client, advance.id, 700, n=9)
    assert replay.status_code == 200 and replay.json() == first.json()
    different = request_refund(client, advance.id, 800, n=9)
    assert different.status_code == 409 and reason(different) == "idempotency_key_reused"


def test_refund_roles_and_the_list(client: TestClient, db: Database) -> None:
    job = booked(client)
    [advance] = payments_of(db, job)
    for name in ("tr1", "vo1", "io1", "au1"):  # not requesters
        assert request_refund(client, advance.id, 100, name).status_code == 403, name
    item = request_refund(client, advance.id, 100, "qr1", n=2).json()
    assert item["proposed_by"] == "stf-qr1"
    listed = client.get(f"{API}/operations/refund-requests?status=pending", headers=who("fa1")).json()
    assert [i["id"] for i in listed["items"]] == [item["id"]] and listed["total"] == 1
    assert client.get(f"{API}/operations/refund-requests", headers=who("tr1")).status_code == 403
    # a head of finance (D7) may decide; another department's head may not
    assert decide_refund(client, item["id"], name="dh4").status_code == 403
    assert decide_refund(client, item["id"], name="dh7").status_code == 200
    assert decide_refund(client, "rr-unknown", name="fa1").status_code == 404
