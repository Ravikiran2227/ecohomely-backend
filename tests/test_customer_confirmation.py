"""Module 55D: the customer's completion view and decision.

    GET  /api/v1/customer/jobs/{id}/completion     evidence summary + confirmation (can_decide)
    POST /api/v1/customer/jobs/{id}/confirmation   the existing `CustomerDecision`

Transitions are Module 23's `record_customer_decision`, unchanged; the
legacy per-job `/dev/customer/jobs/{id}/confirmation` keeps working. Jobs
are driven only through the existing routes (helpers from the M55C suite)."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.clock import get_now
from app.core.errors import ApiError
from app.customers.models import Customer
from app.db.session import Database
from app.jobs import completion
from app.jobs.completion_models import CustomerConfirmation, QualityReview
from app.jobs.enums import JobStatus
from app.jobs.events import JobEvent
from app.jobs.models import Job
from tests.conftest import VENDOR, bearer
from tests.test_customer_booking_projection import (
    CUSTOMER, INACTIVE, JOBS, NOW, OPS, OTHER, _create, _status, _to,
)

FORBIDDEN_TEXT = ("w-1001", "9876543210", "Kumar", "vendor_worker", "workforce", "mock://", "evd-", "conf-",
                  "worker_id", "actor", "metadata", "note", "cust-1001", "customer_id",
                  "customer_name", "Test Customer", "territor", "offer", "dispatch", "priority", "qrev-")
COMPLETION_FIELDS = {"evidence", "confirmation"}
EVIDENCE_FIELDS = {"submitted_at", "counts", "checklist"}
CONFIRMATION_FIELDS = {"status", "can_decide", "requested_at", "decided_at", "reason"}


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-2001", name="Second Customer", active=True))


def _completion(api: TestClient, job_id: str, headers: dict[str, str] = CUSTOMER) -> Any:
    return api.get(f"{JOBS}/{job_id}/completion", headers=headers)


def _decide(api: TestClient, job_id: str, body: dict[str, Any] | None = None,
            headers: dict[str, str] = CUSTOMER) -> Any:
    return api.post(f"{JOBS}/{job_id}/confirmation", headers=headers,
                    json={"decision": "confirmed"} if body is None else body)


def _awaiting(api: TestClient, db: Database) -> str:
    job_id = _create(api)
    _to(api, db, job_id, JobStatus.EVIDENCE_SUBMITTED)
    return job_id


def _events(db: Database, job_id: str) -> list[tuple[str, str | None, str | None]]:
    with db.session_factory() as session:
        return [(e.event_type, e.actor_type, e.actor_id) for e in session.scalars(
            select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.created_at, JobEvent.id))]


def _confirmation_row(db: Database, job_id: str) -> CustomerConfirmation:
    with db.session_factory() as session:
        row = session.scalars(select(CustomerConfirmation).where(CustomerConfirmation.job_id == job_id)).one()
        session.expunge(row)
        return row


def _assert_customer_safe(text: str) -> None:
    for internal in FORBIDDEN_TEXT:
        assert internal.lower() not in text.lower(), internal


def _assert_service_completed_wording(api: TestClient, job_id: str) -> None:
    """M55D-FIX: the historical "Service completed" milestone says evidence
    was submitted for review — never "Awaiting your confirmation", which
    would be false once the customer has confirmed."""
    items = api.get(f"{JOBS}/{job_id}/timeline", headers=CUSTOMER).json()["items"]
    completed = [i for i in items if i["code"] == "service_completed"]
    assert [(i["label"], i["description"]) for i in completed] == [
        ("Service completed", "Service evidence was submitted for your review.")]
    assert not any("awaiting your confirmation" in f"{i['label']} {i['description']}".lower() for i in items)


# --- Completion view (11, 12) ------------------------------------------------------------------------


def test_the_evidence_summary_is_customer_safe(api: TestClient, seeded_database: Database) -> None:
    job_id = _awaiting(api, seeded_database)
    response = _completion(api, job_id)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == COMPLETION_FIELDS
    assert set(body["evidence"]) == EVIDENCE_FIELDS
    assert body["evidence"]["counts"] == {"before": 1, "after": 1, "other": 0}
    assert body["evidence"]["submitted_at"] == NOW.isoformat()
    assert body["evidence"]["checklist"] == [
        {"title": "Dust all surfaces", "completed": True},
        {"title": "Mop all floors", "completed": True},
        {"title": "Clean bathroom fixtures", "completed": True},
        {"title": "Empty trash bins", "completed": True},
        {"title": "Wipe down kitchen counters", "completed": False},
    ]
    assert body["confirmation"] == {"status": "pending", "can_decide": True, "requested_at": NOW.isoformat(),
                                    "decided_at": None, "reason": None}
    _assert_customer_safe(response.text)


@pytest.mark.parametrize("status", [JobStatus.REQUESTED, JobStatus.READY_FOR_DISPATCH, JobStatus.OFFERED,
                                    JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED,
                                    JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED])
def test_nothing_is_shown_before_evidence_is_submitted(api: TestClient, seeded_database: Database,
                                                       status: JobStatus) -> None:
    job_id = _create(api)
    if status != JobStatus.REQUESTED:
        _to(api, seeded_database, job_id, status)
    assert _completion(api, job_id).json() == {"evidence": None, "confirmation": None}


@pytest.mark.parametrize("suffix", ["completion", "confirmation"])
def test_another_customers_job_is_denied(api: TestClient, seeded_database: Database, suffix: str) -> None:
    job_id = _awaiting(api, seeded_database)
    call = api.get if suffix == "completion" else api.post
    kwargs: dict[str, Any] = {} if suffix == "completion" else {"json": {"decision": "confirmed"}}
    assert call(f"{JOBS}/{job_id}/{suffix}", headers=OTHER, **kwargs).status_code == 403
    assert call(f"{JOBS}/job-unknown/{suffix}", headers=CUSTOMER, **kwargs).status_code == 404
    assert call(f"{JOBS}/job-1001/{suffix}", headers=CUSTOMER, **kwargs).status_code == 403  # no customer owns it
    assert _status(seeded_database, job_id) == "evidence_submitted"
    assert _confirmation_row(seeded_database, job_id).status == "pending"


@pytest.mark.parametrize(("headers", "status"), [
    ({}, 401), (bearer("dev-customer-account:cust-9999"), 401), (INACTIVE, 403), (OPS, 403), (VENDOR, 403),
])
def test_only_an_active_customer_account_may_decide(api: TestClient, seeded_database: Database,
                                                    headers: dict[str, str], status: int) -> None:
    job_id = _awaiting(api, seeded_database)
    assert _decide(api, job_id, headers=headers).status_code == status
    # The per-job dev principal is not a customer account on this route.
    assert _decide(api, job_id, headers=bearer(f"dev-customer:{job_id}")).status_code == 403
    assert _status(seeded_database, job_id) == "evidence_submitted"


# --- 1, 5, 7, 8: confirm --------------------------------------------------------------------------------


def test_the_customer_confirms_their_own_job(api: TestClient, seeded_database: Database) -> None:
    job_id = _awaiting(api, seeded_database)
    before = _events(seeded_database, job_id)
    _assert_service_completed_wording(api, job_id)

    response = _decide(api, job_id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"booking", "completion"}
    assert body["booking"]["stage"]["code"] == "quality_check"
    assert body["completion"]["confirmation"]["status"] == "confirmed"
    assert body["completion"]["confirmation"]["can_decide"] is False
    _assert_customer_safe(response.text)
    # The existing transitions, the existing events — the customer ACCOUNT as actor.
    assert _status(seeded_database, job_id) == "quality_review"
    assert _events(seeded_database, job_id)[len(before):] == [
        ("customer_confirmed", "customer", "cust-1001"), ("quality_review_started", "system", None)]
    with seeded_database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(QualityReview)
                              .where(QualityReview.job_id == job_id)) == 1
    assert _confirmation_row(seeded_database, job_id).status == "confirmed"
    timeline = api.get(f"{JOBS}/{job_id}/timeline", headers=CUSTOMER).json()["items"]
    assert [i["code"] for i in timeline][-3:] == ["service_completed", "you_confirmed", "quality_check"]
    assert [i["label"] for i in timeline][-2:] == ["You confirmed the service", "Final quality check"]
    _assert_service_completed_wording(api, job_id)  # still historically correct


@pytest.mark.parametrize("status", [JobStatus.REQUESTED, JobStatus.READY_FOR_DISPATCH, JobStatus.OFFERED,
                                    JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED,
                                    JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED, JobStatus.COMPLETED])
def test_no_decision_outside_the_customer_decision_point(api: TestClient, seeded_database: Database,
                                                         status: JobStatus) -> None:
    job_id = _create(api)
    if status != JobStatus.REQUESTED:
        _to(api, seeded_database, job_id, status)
    events = _events(seeded_database, job_id)
    for body in ({"decision": "confirmed"}, {"decision": "declined", "reason": "Not done"}):
        response = _decide(api, job_id, body)
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "conflict"
    assert _status(seeded_database, job_id) == status.value
    assert _events(seeded_database, job_id) == events
    if status == JobStatus.COMPLETED:
        assert _completion(api, job_id).json()["confirmation"]["can_decide"] is False


# --- 6: no impersonation, existing schema ------------------------------------------------------------------


@pytest.mark.parametrize("body", [
    {"decision": "confirmed", "customer_id": "cust-2001"},
    {"decision": "confirmed", "job_id": "job-1001"},
    {"decision": "approved"},
    {"decision": "declined"},                    # a decline needs a reason
    {"decision": "declined", "reason": "   "},
    {},
])
def test_the_body_is_the_existing_decision_schema(api: TestClient, seeded_database: Database,
                                                 body: dict[str, Any]) -> None:
    job_id = _awaiting(api, seeded_database)
    events = _events(seeded_database, job_id)
    response = _decide(api, job_id, body)
    assert response.status_code == 422, response.text
    assert _events(seeded_database, job_id) == events
    assert _status(seeded_database, job_id) == "evidence_submitted"


def test_another_customer_cannot_decide_by_naming_the_owner(api: TestClient, seeded_database: Database) -> None:
    job_id = _awaiting(api, seeded_database)
    assert _decide(api, job_id, {"decision": "confirmed", "customer_id": "cust-1001"}, headers=OTHER).status_code in (
        403, 422)
    assert _decide(api, job_id, headers=OTHER).status_code == 403
    assert _confirmation_row(seeded_database, job_id).status == "pending"


# --- Decline: the existing path ----------------------------------------------------------------------------


def test_a_decline_is_recorded_and_the_customer_may_still_confirm(api: TestClient,
                                                                  seeded_database: Database) -> None:
    job_id = _awaiting(api, seeded_database)
    response = _decide(api, job_id, {"decision": "declined", "reason": "Kitchen floor not mopped"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["booking"]["stage"]["code"] == "awaiting_confirmation"  # no new state
    assert body["completion"]["confirmation"] == {
        "status": "declined", "can_decide": True, "requested_at": NOW.isoformat(), "decided_at": NOW.isoformat(),
        "reason": "Kitchen floor not mopped"}
    assert _status(seeded_database, job_id) == "evidence_submitted"
    assert _events(seeded_database, job_id)[-1] == ("customer_declined", "customer", "cust-1001")
    # The decline stays out of the customer timeline (M55C, unchanged).
    codes = [i["code"] for i in api.get(f"{JOBS}/{job_id}/timeline", headers=CUSTOMER).json()["items"]]
    assert codes[-1] == "service_completed"

    assert _decide(api, job_id).status_code == 200
    assert _status(seeded_database, job_id) == "quality_review"
    assert _completion(api, job_id).json()["confirmation"]["reason"] is None


# --- 9, 10: repeats and concurrency ------------------------------------------------------------------------


def test_a_repeated_confirmation_is_a_conflict_and_writes_nothing(api: TestClient,
                                                                  seeded_database: Database) -> None:
    job_id = _awaiting(api, seeded_database)
    assert _decide(api, job_id).status_code == 200
    events = _events(seeded_database, job_id)
    again = _decide(api, job_id)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "conflict"
    assert _events(seeded_database, job_id) == events
    assert [e[0] for e in events].count("customer_confirmed") == 1


def test_a_concurrent_confirmation_loses_cleanly(api: TestClient, seeded_database: Database) -> None:
    """A request that read the job and its PENDING confirmation before a
    competing confirmation committed: the guarded updates match nothing,
    so it is a 409 and its transaction writes nothing."""
    job_id = _awaiting(api, seeded_database)
    with seeded_database.session_factory() as stale:
        job = stale.get(Job, job_id)
        assert job is not None
        assert completion.confirmation_for(stale, job_id).status == "pending"  # type: ignore[union-attr]

        assert _decide(api, job_id).status_code == 200  # the competitor wins

        with pytest.raises(ApiError) as lost:
            completion.record_customer_decision(stale, job, confirmed=True, reason=None, now=NOW)
        assert lost.value.status_code == 409
        stale.rollback()
    events = [e[0] for e in _events(seeded_database, job_id)]
    assert (events.count("customer_confirmed"), events.count("quality_review_started")) == (1, 1)
    assert _status(seeded_database, job_id) == "quality_review"


# --- 4: the legacy dev route ---------------------------------------------------------------------------------


def test_the_legacy_per_job_dev_route_still_confirms(api: TestClient, seeded_database: Database) -> None:
    job_id = _awaiting(api, seeded_database)
    response = api.post(f"/api/v1/dev/customer/jobs/{job_id}/confirmation", headers=bearer(f"dev-customer:{job_id}"),
                        json={"decision": "confirmed"})
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"job", "confirmation"}  # its own (unchanged) contract
    assert _status(seeded_database, job_id) == "quality_review"
    # The legacy principal stays anonymous, as before.
    assert ("customer_confirmed", "customer", None) in _events(seeded_database, job_id)
    assert _completion(api, job_id).json()["confirmation"]["status"] == "confirmed"
    assert _decide(api, job_id).status_code == 409

