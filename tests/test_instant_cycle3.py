"""Instant Cycle 3 (docs/instant_cycle3_contract.md): OTP, device tokens and
notifications, priced extra work with customer approval, automated dispatch
and offer expiry, worker onboarding / KYC, Operations alerts and the
production refusals. SQLite (create_all); no network, no real push."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.autodispatch.models import DispatchAttempt
from app.autodispatch.ops import EXIT_LOCKED, EXIT_OK, run_auto_dispatch
from app.core.clock import get_now
from app.customers.models import Customer
from app.db.session import Database
from app.extra_work.models import ExtraWorkEvent, ExtraWorkItem
from app.jobs.models import Job
from app.main import create_app
from app.maintenance.lock import acquire
from app.notifications.delivery import deliver_one
from app.notifications.models import DeviceToken, Notification
from app.notifications.ops import run_deliver
from app.notifications.provider import FcmPushProvider, MockPushProvider, PushResult
from app.offers.models import JobOffer
from app.onboarding.models import WorkerApplication
from app.otp.models import JobOtp
from app.workers.models import Worker
from tests.conftest import bearer, make_settings, production_settings, schedule_every_day

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
CUSTOMER = bearer("dev-customer-account:cust-1001")
OTHER_CUSTOMER = bearer("dev-customer-account:cust-2001")
WORKER = bearer("dev:w-1001:vendor_worker")
OTHER_WORKER = bearer("dev:w-2002:employee")
OPS = bearer("dev-operations:ops-1")
API = "/api/v1"
JOB = "job-1001"
ALL_ON = {"instant_otp_enabled": True, "instant_notifications_enabled": True, "instant_extra_work_enabled": True,
          "instant_auto_dispatch_enabled": True, "instant_worker_onboarding_enabled": True,
          "instant_operations_alerts_enabled": True}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(autouse=True)
def _setup(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-2001", name="Second Customer", active=True))
        job = session.get(Job, JOB)
        assert job is not None
        job.customer_id = "cust-1001"


def _client(db: Database, clock: Clock, **flags: object) -> Iterator[TestClient]:
    app = create_app(make_settings(**flags), database=db, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = clock
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def on(seeded_database: Database, clock: Clock) -> Iterator[TestClient]:
    yield from _client(seeded_database, clock, **ALL_ON)


@pytest.fixture
def off(seeded_database: Database, clock: Clock) -> Iterator[TestClient]:
    yield from _client(seeded_database, clock)


def _set(db: Database, job_id: str = JOB, **values: Any) -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, job_id)
        assert job is not None
        for name, value in values.items():
            setattr(job, name, value)


def _rows(db: Database, model: Any, **where: Any) -> list[Any]:
    with db.session_factory() as session:
        rows = list(session.scalars(select(model).filter_by(**where)))
        session.expunge_all()
        return rows


def _code(response: Any) -> str:
    assert response.status_code == 201, response.text
    return str(response.json()["code"])


def _reason(response: Any) -> str:
    return str(response.json()["error"]["details"]["reason"])


# --- Flags off: nothing changes -------------------------------------------------------------------------------


def test_every_cycle3_route_is_absent_while_off_and_confirm_scope_is_unchanged(off: TestClient,
                                                                              seeded_database: Database) -> None:
    for method, path, headers in [
        ("get", f"{API}/customer/jobs/{JOB}/otp", CUSTOMER), ("post", f"{API}/worker/jobs/{JOB}/otp/verify", WORKER),
        ("put", f"{API}/customer/devices", CUSTOMER), ("get", f"{API}/worker/notifications", WORKER),
        ("get", f"{API}/customer/jobs/{JOB}/extra-work", CUSTOMER), ("post", f"{API}/worker/applications", WORKER),
        ("get", f"{API}/dev/operations/alerts", OPS), ("get", f"{API}/dev/operations/dispatch-attempts", OPS),
        ("get", f"{API}/dev/operations/worker-applications", OPS), ("get", f"{API}/dev/operations/extra-work", OPS),
    ]:
        assert getattr(off, method)(path, headers=headers, **({"json": {}} if method in ("post", "put") else {})
                                    ).status_code == 404, path
    _set(seeded_database, status="arrived")
    assert off.post(f"{API}/worker/jobs/{JOB}/confirm-scope", headers=WORKER).status_code == 200
    assert _rows(seeded_database, Notification) == []  # no outbox writes while notifications are off


# --- OTP -------------------------------------------------------------------------------------------------------


def test_start_otp_gates_confirm_scope_and_is_verified_once(on: TestClient, seeded_database: Database) -> None:
    _set(seeded_database, status="arrived")
    blocked = on.post(f"{API}/worker/jobs/{JOB}/confirm-scope", headers=WORKER)
    assert blocked.status_code == 409 and _reason(blocked) == "otp_required"
    state = on.get(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER).json()
    start = next(i for i in state["items"] if i["purpose"] == "start")
    assert start["issuable"] is True and start["verified"] is False and "code" not in str(state)
    code = _code(on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "start"}))
    assert len(code) == 6 and code.isdigit()
    stored = _rows(seeded_database, JobOtp, job_id=JOB)
    assert len(stored) == 1 and code not in stored[0].code_hash  # only the HMAC is stored
    ok = on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER, json={"purpose": "start", "code": code})
    assert ok.status_code == 200 and ok.json()["verified"] is True
    again = on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER, json={"purpose": "start", "code": code})
    assert again.status_code == 200  # idempotent
    reissue = on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "start"})
    assert reissue.status_code == 409 and _reason(reissue) == "otp_already_verified"
    assert on.post(f"{API}/worker/jobs/{JOB}/confirm-scope", headers=WORKER).status_code == 200


def test_wrong_codes_are_counted_and_lock_the_code(on: TestClient, seeded_database: Database, clock: Clock) -> None:
    _set(seeded_database, status="arrived")
    code = _code(on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "start"}))
    wrong = "000000" if code != "000000" else "111111"
    for remaining in (4, 3, 2, 1, 0):
        r = on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER, json={"purpose": "start", "code": wrong})
        assert r.status_code == 422 and r.json()["error"]["details"] == {
            "reason": "otp_invalid", "purpose": "start", "attempts_remaining": remaining}
        assert code not in r.text
    locked = on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER, json={"purpose": "start", "code": code})
    assert locked.status_code == 409 and _reason(locked) == "otp_locked"  # even the right code: locked
    assert _rows(seeded_database, JobOtp, job_id=JOB)[0].attempts == 5  # attempts were committed
    clock.now += timedelta(seconds=31)
    fresh = _code(on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "start"}))
    assert on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER,
                   json={"purpose": "start", "code": fresh}).status_code == 200


def test_otp_expiry_cooldown_issue_limit_and_supersession(on: TestClient, seeded_database: Database,
                                                          clock: Clock) -> None:
    _set(seeded_database, status="en_route")
    first = _code(on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "start"}))
    early = on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER, json={"purpose": "start", "code": first})
    assert early.status_code == 409 and _reason(early) == "otp_not_verifiable"  # only once arrived
    cooldown = on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "start"})
    assert cooldown.status_code == 409 and _reason(cooldown) == "otp_issue_cooldown"
    assert cooldown.json()["error"]["details"]["retry_after_seconds"] > 0
    _set(seeded_database, status="arrived")
    clock.now += timedelta(minutes=11)
    expired = on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER, json={"purpose": "start", "code": first})
    assert expired.status_code == 409 and _reason(expired) == "otp_expired"
    codes = [first]
    for _ in range(4):
        codes.append(_code(on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "start"})))
        clock.now += timedelta(seconds=31)
    limit = on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "start"})
    assert limit.status_code == 409 and _reason(limit) == "otp_issue_limit"
    statuses = sorted(r.status for r in _rows(seeded_database, JobOtp, job_id=JOB))
    assert statuses == ["active", "superseded", "superseded", "superseded", "superseded"]
    if codes[-2] != codes[-1]:  # a superseded code no longer works
        old = on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER,
                      json={"purpose": "start", "code": codes[-2]})
        assert old.status_code == 422


def test_completion_otp_gates_evidence_and_ownership_is_enforced(on: TestClient, seeded_database: Database) -> None:
    _set(seeded_database, status="checklist_completed")
    body = {"items": [{"type": "before", "reference": "mock://b"}, {"type": "after", "reference": "mock://a"}]}
    blocked = on.post(f"{API}/worker/jobs/{JOB}/evidence", headers=WORKER, json=body)
    assert blocked.status_code == 409 and blocked.json()["error"]["details"] == {
        "reason": "otp_required", "purpose": "completion"}
    assert on.post(f"{API}/customer/jobs/{JOB}/otp", headers=OTHER_CUSTOMER,
                   json={"purpose": "completion"}).status_code == 403
    start = on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "start"})
    assert start.status_code == 409 and _reason(start) == "otp_not_issuable"
    code = _code(on.post(f"{API}/customer/jobs/{JOB}/otp", headers=CUSTOMER, json={"purpose": "completion"}))
    assert on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=OTHER_WORKER,
                   json={"purpose": "completion", "code": code}).status_code == 403
    assert on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER,
                   json={"purpose": "completion", "code": "12345"}).status_code == 422  # schema
    assert on.post(f"{API}/worker/jobs/{JOB}/otp/verify", headers=WORKER,
                   json={"purpose": "completion", "code": code}).status_code == 200
    passed = on.post(f"{API}/worker/jobs/{JOB}/evidence", headers=WORKER, json=body)
    # The gate is passed; the existing rule (no stored checklist) answers now.
    assert passed.status_code == 409 and "checklist" in passed.json()["error"]["message"]


# --- Notifications ---------------------------------------------------------------------------------------------


def test_devices_feed_and_mock_delivery_never_claims_a_push(on: TestClient, seeded_database: Database,
                                                            clock: Clock) -> None:
    device = on.put(f"{API}/customer/devices", headers=CUSTOMER, json={"token": "fcm-token-abc", "platform": "android"})
    assert device.status_code == 200 and "fcm-token-abc" not in device.text
    _set(seeded_database, status="en_route")
    _set(seeded_database, status="arrived")  # direct writes: no event, no notification
    assert on.get(f"{API}/customer/notifications", headers=CUSTOMER).json()["total"] == 0
    _set(seeded_database, status="accepted")
    assert on.post(f"{API}/worker/jobs/{JOB}/start-journey", headers=WORKER).status_code == 200
    feed = on.get(f"{API}/customer/notifications", headers=CUSTOMER).json()
    assert feed["unread"] == 1 and feed["items"][0]["title"] == "Professional on the way"
    item = feed["items"][0]
    assert item["delivery"] == "pending" and "Lake View" not in str(item)  # never the address
    assert on.get(f"{API}/customer/notifications", headers=OTHER_CUSTOMER).json()["total"] == 0
    assert on.post(f"{API}/customer/notifications/{item['id']}/read", headers=OTHER_CUSTOMER).status_code == 404

    provider = MockPushProvider()
    code, report = run_deliver(seeded_database, provider, batch=50, max_minutes=1, clock=clock)
    assert code == 0 and report["real_push"] is False and report["outcomes"] == {"simulated": 1}
    row = _rows(seeded_database, Notification, id=item["id"])[0]
    assert row.delivery_status == "simulated" and row.delivery_provider == "mock"
    read = on.post(f"{API}/customer/notifications/{item['id']}/read", headers=CUSTOMER).json()
    assert read["read_at"] is not None and read["delivery"] == "simulated"
    assert on.get(f"{API}/customer/notifications", headers=CUSTOMER).json()["unread"] == 0
    assert on.delete(f"{API}/customer/devices/{device.json()['id']}", headers=OTHER_CUSTOMER).status_code == 404
    assert on.delete(f"{API}/customer/devices/{device.json()['id']}", headers=CUSTOMER).status_code == 204


def test_offers_cancellations_and_no_device(on: TestClient, seeded_database: Database, clock: Clock) -> None:
    with seeded_database.session_factory() as session, session.begin():
        from app.notifications.service import NOTIFICATIONS_SESSION_FLAG, on_job_event
        session.info[NOTIFICATIONS_SESSION_FLAG] = True
        on_job_event(session, job_id=JOB, event_type="offered", metadata={"worker_id": "w-1001", "offer_id": "o-1"},
                     now=NOW)
        on_job_event(session, job_id=JOB, event_type="dispatch_reopened",
                     metadata={"worker_id": "w-1001", "offer_id": "o-1", "reason": "offer_expired"}, now=NOW)
        on_job_event(session, job_id=JOB, event_type="cancelled", metadata=None, now=NOW)
    worker_feed = on.get(f"{API}/worker/notifications", headers=WORKER).json()
    assert sorted(i["category"] for i in worker_feed["items"]) == ["job_cancelled", "offer_expired", "offer_new"]
    assert on.get(f"{API}/customer/notifications", headers=CUSTOMER).json()["items"][0]["category"] == \
        "booking_cancelled"
    code, report = run_deliver(seeded_database, MockPushProvider(), batch=50, max_minutes=1, clock=clock)
    assert report["outcomes"] == {"no_device": 4}


def test_fcm_provider_marks_sent_and_deactivates_invalid_tokens(on: TestClient, seeded_database: Database) -> None:
    from firebase_admin import messaging

    on.put(f"{API}/worker/devices", headers=WORKER, json={"token": "good", "platform": "android"})
    on.put(f"{API}/worker/devices", headers=WORKER, json={"token": "gone", "platform": "ios"})
    sent: list[Any] = []

    def sender(message: Any) -> None:
        if message.token == "gone":
            raise messaging.UnregisteredError("unregistered")
        sent.append(message)

    provider = FcmPushProvider("unused.json", sender=sender)
    with seeded_database.session_factory() as session, session.begin():
        from app.notifications.models import NotificationCategory, OwnerType
        from app.notifications.service import enqueue
        row = enqueue(session, recipient_type=OwnerType.WORKER, recipient_id="w-1001",
                      category=NotificationCategory.OFFER_NEW, title="New job offer", body="b", now=NOW, job_id=JOB)
        assert deliver_one(session, row.id, provider, NOW) == "sent"
    assert [m.token for m in sent] == ["good"] and sent[0].data["job_id"] == JOB
    assert {d.token: d.active for d in _rows(seeded_database, DeviceToken)} == {"good": True, "gone": False}
    assert PushResult(ok=False).ok is False


def test_device_token_moves_to_the_latest_user(on: TestClient, seeded_database: Database) -> None:
    on.put(f"{API}/customer/devices", headers=CUSTOMER, json={"token": "shared", "platform": "android"})
    on.put(f"{API}/customer/devices", headers=OTHER_CUSTOMER, json={"token": "shared", "platform": "android"})
    rows = _rows(seeded_database, DeviceToken)
    assert len(rows) == 1 and rows[0].owner_id == "cust-2001"


# --- Extra work ------------------------------------------------------------------------------------------------


def _propose(client: TestClient, key: str = "xw-key-0001", amount: int = 50_000, **extra: Any) -> Any:
    return client.post(f"{API}/worker/jobs/{JOB}/extra-work", headers={**WORKER, "Idempotency-Key": key},
                       json={"title": "Balcony cleaning", "description": "Customer asked for the balcony too.",
                             "amount_minor": amount, **extra})


def test_extra_work_proposal_approval_and_no_charge(on: TestClient, seeded_database: Database) -> None:
    _set(seeded_database, status="en_route")
    early = _propose(on)
    assert early.status_code == 409 and _reason(early) == "job_not_accepting_extra_work"
    _set(seeded_database, status="in_progress")
    assert _propose(on, amount=500_001).status_code == 422
    created = _propose(on)
    assert created.status_code == 201
    item = created.json()
    assert (item["amount_minor"], item["gst_minor"], item["total_minor"], item["charge_status"]) == (
        50_000, 9_000, 59_000, "not_collected")
    assert _propose(on).status_code == 200  # replay
    assert _propose(on, amount=60_000).status_code == 409  # key reused for another body
    second = _propose(on, key="xw-key-0002")
    assert second.status_code == 409 and _reason(second) == "extra_work_pending"
    customer_view = on.get(f"{API}/customer/jobs/{JOB}/extra-work", headers=CUSTOMER).json()["items"]
    assert [i["status"] for i in customer_view] == ["proposed"] and "worker_id" not in customer_view[0]
    assert on.get(f"{API}/customer/notifications", headers=CUSTOMER).json()["items"][0]["category"] == \
        "extra_work_proposed"
    path = f"{API}/customer/jobs/{JOB}/extra-work/{item['id']}/decision"
    assert on.post(path, headers=OTHER_CUSTOMER, json={"decision": "approved"}).status_code == 403
    approved = on.post(path, headers=CUSTOMER, json={"decision": "approved"})
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert approved.json()["charge_status"] == "not_collected"
    twice = on.post(path, headers=CUSTOMER, json={"decision": "declined", "reason": "changed mind"})
    assert twice.status_code == 409 and _reason(twice) == "extra_work_already_decided"
    assert on.get(f"{API}/worker/notifications", headers=WORKER).json()["items"][0]["category"] == \
        "extra_work_decided"
    ops = on.get(f"{API}/dev/operations/extra-work/{item['id']}", headers=OPS).json()
    assert ops["worker_id"] == "w-1001" and [e["event_type"] for e in ops["events"]] == ["proposed", "approved"]
    assert on.get(f"{API}/dev/operations/extra-work?status=approved", headers=OPS).json()["total"] == 1
    # The job and Cycle 2 money records are untouched.
    from app.payments.models import Payment, Refund
    assert _rows(seeded_database, Payment) == [] and _rows(seeded_database, Refund) == []
    job = _rows(seeded_database, Job, id=JOB)[0]
    assert job.status == "in_progress" and job.total_minor is None


def test_extra_work_decline_withdraw_and_window(on: TestClient, seeded_database: Database) -> None:
    _set(seeded_database, status="arrived")
    first = _propose(on).json()
    assert on.post(f"{API}/worker/extra-work/{first['id']}/withdraw", headers=OTHER_WORKER).status_code == 404
    assert on.post(f"{API}/worker/extra-work/{first['id']}/withdraw", headers=WORKER).json()["status"] == "withdrawn"
    second = _propose(on, key="xw-key-0002").json()
    _set(seeded_database, status="evidence_submitted")
    late = on.post(f"{API}/customer/jobs/{JOB}/extra-work/{second['id']}/decision", headers=CUSTOMER,
                   json={"decision": "approved"})
    assert late.status_code == 409 and _reason(late) == "job_not_accepting_extra_work"
    _set(seeded_database, status="checklist_completed")
    declined = on.post(f"{API}/customer/jobs/{JOB}/extra-work/{second['id']}/decision", headers=CUSTOMER,
                       json={"decision": "declined", "reason": "Not needed"})
    assert declined.json()["status"] == "declined" and declined.json()["decision_reason"] == "Not needed"
    assert len(_rows(seeded_database, ExtraWorkEvent)) == 4
    assert {i.status for i in _rows(seeded_database, ExtraWorkItem)} == {"withdrawn", "declined"}


# --- Automated dispatch ----------------------------------------------------------------------------------------


def test_auto_dispatch_offers_expires_and_reoffers(seeded_database: Database) -> None:
    schedule_every_day(seeded_database, "w-1001", "w-2002")
    real_now = datetime.now(UTC)
    code, report = run_auto_dispatch(seeded_database, offer_ttl_minutes=10, max_attempts=5, batch=50, max_minutes=1,
                                     notifications=True, clock=lambda: real_now)
    assert code == EXIT_OK and report["offered"] == ["job-1005"], report
    offer = _rows(seeded_database, JobOffer, job_id="job-1005")[0]
    assert offer.status == "pending" and offer.worker_id == "w-1001"
    assert [n.category for n in _rows(seeded_database, Notification, recipient_id="w-1001")] == ["offer_new"]
    # The offer runs out: the next run expires it and offers nobody else (w-2002 is not a cleaner).
    later = real_now + timedelta(minutes=11)
    code, report = run_auto_dispatch(seeded_database, offer_ttl_minutes=10, max_attempts=5, batch=50, max_minutes=1,
                                     notifications=True, clock=lambda: later)
    assert report["reconciled"] == ["job-1005"] and report["no_candidate"] == ["job-1005"], report
    assert _rows(seeded_database, JobOffer, job_id="job-1005")[0].status == "expired"
    assert _rows(seeded_database, Job, id="job-1005")[0].status == "ready_for_dispatch"
    assert "offer_expired" in [n.category for n in _rows(seeded_database, Notification, recipient_id="w-1001")]
    # A further run records nothing new (one row per no-candidate streak).
    run_auto_dispatch(seeded_database, offer_ttl_minutes=10, max_attempts=5, batch=50, max_minutes=1,
                      clock=lambda: later + timedelta(minutes=1))
    outcomes = [a.outcome for a in sorted(_rows(seeded_database, DispatchAttempt, job_id="job-1005"),
                                          key=lambda a: a.id)]
    assert outcomes == ["offered", "no_candidate"]


def test_auto_dispatch_attempt_limit_lock_and_ops_read(seeded_database: Database, clock: Clock) -> None:
    schedule_every_day(seeded_database, "w-1001", "w-2002")
    real_now = datetime.now(UTC)
    code, report = run_auto_dispatch(seeded_database, offer_ttl_minutes=10, max_attempts=1, batch=50, max_minutes=1,
                                     clock=lambda: real_now)
    later = real_now + timedelta(minutes=11)  # the offer ran out unanswered
    code, report = run_auto_dispatch(seeded_database, offer_ttl_minutes=10, max_attempts=1, batch=50, max_minutes=1,
                                     clock=lambda: later)
    assert report["attempt_limit"] == ["job-1005"]
    assert acquire(seeded_database.engine, "auto-dispatch", "someone-else", now=later, ttl=timedelta(minutes=5))
    code, report = run_auto_dispatch(seeded_database, offer_ttl_minutes=10, max_attempts=1, batch=50, max_minutes=1,
                                     clock=lambda: later)
    assert code == EXIT_LOCKED and report["status"] == "skipped_locked"
    client = next(_client(seeded_database, clock, **ALL_ON))
    page = client.get(f"{API}/dev/operations/dispatch-attempts?job_id=job-1005", headers=OPS).json()
    assert [a["outcome"] for a in page["items"]] == ["skipped", "offered"]
    clock.now = later
    alerts = client.get(f"{API}/dev/operations/alerts", headers=OPS).json()["items"]
    assert any(a["kind"] == "dispatch_attempts_exhausted" and a["job_id"] == "job-1005" for a in alerts)
    assert client.get(f"{API}/dev/operations/alerts", headers=WORKER).status_code in (401, 403)


# --- Onboarding / KYC ------------------------------------------------------------------------------------------

APPLICANT = bearer("dev-applicant:uid-applicant-1:+919000000001")


def test_onboarding_application_kyc_review_and_approval_creates_a_linked_worker(on: TestClient,
                                                                                seeded_database: Database) -> None:
    body = {"name": "Kiran Rao", "service_categories": ["cleaning"], "preferred_area": "Koramangala"}
    assert on.post(f"{API}/worker/applications", json=body).status_code == 401
    assert on.post(f"{API}/worker/applications", headers=APPLICANT,
                   json={**body, "service_categories": ["bathroom cleaning"]}).status_code == 422
    created = on.post(f"{API}/worker/applications", headers=APPLICANT, json=body)
    assert created.status_code == 201 and created.json()["phone_last4"] == "0001"
    application_id = created.json()["id"]
    dup = on.post(f"{API}/worker/applications", headers=APPLICANT, json=body)
    assert dup.status_code == 409 and _reason(dup) == "application_exists"
    full = on.put(f"{API}/worker/applications/me/documents/aadhaar", headers=APPLICANT,
                  json={"number_last4": "123456789012", "declaration": True})
    assert full.status_code == 422  # never a full number
    for doc, last4 in (("aadhaar", "9012"), ("bank", "4321"), ("photo", None)):
        r = on.put(f"{API}/worker/applications/me/documents/{doc}", headers=APPLICANT,
                   json={"number_last4": last4, "declaration": True} if last4 else {"declaration": True})
        assert r.status_code == 200 and r.json()["status"] == "submitted"
    base = f"{API}/dev/operations/worker-applications/{application_id}"
    early = on.post(f"{base}/decision", headers=OPS, json={"decision": "approved"})
    assert early.status_code == 409 and _reason(early) == "not_under_review"
    assert on.post(f"{base}/start-review", headers=OPS).json()["status"] == "under_review"
    on.post(f"{base}/documents/aadhaar/decision", headers=OPS, json={"decision": "verified"})
    rejected = on.post(f"{base}/documents/bank/decision", headers=OPS, json={"decision": "rejected"})
    assert rejected.status_code == 422  # a reason is required
    on.post(f"{base}/documents/bank/decision", headers=OPS, json={"decision": "rejected", "reason": "Blurry"})
    incomplete = on.post(f"{base}/decision", headers=OPS, json={"decision": "approved"})
    assert incomplete.status_code == 409 and incomplete.json()["error"]["details"]["missing"] == ["bank", "photo"]
    me = on.get(f"{API}/worker/applications/me", headers=APPLICANT).json()
    assert {d["doc_type"]: d["status"] for d in me["documents"]} == {
        "aadhaar": "verified", "bank": "rejected", "photo": "submitted"}
    on.put(f"{API}/worker/applications/me/documents/bank", headers=APPLICANT,
           json={"number_last4": "4322", "declaration": True})
    on.post(f"{base}/documents/bank/decision", headers=OPS, json={"decision": "verified"})
    on.post(f"{base}/documents/photo/decision", headers=OPS, json={"decision": "verified"})
    approved = on.post(f"{base}/decision", headers=OPS, json={"decision": "approved", "workforce_type": "vendor_worker"})
    assert approved.status_code == 200, approved.text
    worker_id = approved.json()["worker_id"]
    worker = _rows(seeded_database, Worker, id=worker_id)[0]
    assert (worker.auth_provider, worker.auth_subject, worker.phone, worker.service_category) == (
        "firebase", "uid-applicant-1", "+919000000001", "Cleaning")
    events = [e["event_type"] for e in approved.json()["events"]]
    assert events[0] == "submitted" and events[-1] == "approved"
    again = on.post(f"{API}/worker/applications", headers=APPLICANT, json=body)
    assert again.status_code == 409 and _reason(again) == "already_a_worker"
    assert _rows(seeded_database, WorkerApplication)[0].status == "approved"


def test_application_rejection_and_existing_phone(on: TestClient, seeded_database: Database) -> None:
    # H12 (REVIEW_S1): a synthetic number from the +91980000xxxx test range (G7) instead of a mobile-like one. The seeded
    # worker keeps the national form, so the "existing phone held in national form" path is still what is tested.
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, "w-1001").phone = "9800000096"
    seeded_phone = bearer("dev-applicant:uid-x:+919800000096")  # w-1001 now holds 9800000096
    app_id = on.post(f"{API}/worker/applications", headers=seeded_phone,
                     json={"name": "Dup", "service_categories": ["cleaning"]}).json()["id"]
    base = f"{API}/dev/operations/worker-applications/{app_id}"
    on.post(f"{base}/start-review", headers=OPS)
    for doc in ("aadhaar", "bank", "photo"):
        on.put(f"{API}/worker/applications/me/documents/{doc}", headers=seeded_phone, json={"declaration": True})
        on.post(f"{base}/documents/{doc}/decision", headers=OPS, json={"decision": "verified"})
    clash = on.post(f"{base}/decision", headers=OPS, json={"decision": "approved"})
    assert clash.status_code == 409 and _reason(clash) == "phone_in_use"
    assert on.post(f"{base}/decision", headers=OPS, json={"decision": "rejected"}).status_code == 422
    rejected = on.post(f"{base}/decision", headers=OPS, json={"decision": "rejected", "reason": "Duplicate"})
    assert rejected.json()["status"] == "rejected" and rejected.json()["worker_id"] is None
    assert on.put(f"{API}/worker/applications/me/documents/pan", headers=seeded_phone,
                  json={"declaration": True}).status_code == 409


# --- Alerts ----------------------------------------------------------------------------------------------------


def test_alerts_for_stale_requests_and_pending_extra_work(on: TestClient, seeded_database: Database,
                                                          clock: Clock) -> None:
    _set(seeded_database, status="in_progress")
    _propose(on)
    _set(seeded_database, "job-1004", status="requested", updated_at=NOW - timedelta(hours=1))
    clock.now = NOW + timedelta(minutes=20)
    kinds = {a["kind"]: a for a in on.get(f"{API}/dev/operations/alerts", headers=OPS).json()["items"]}
    assert kinds["extra_work_pending"]["job_id"] == JOB
    assert kinds["requested_awaiting_validation"]["job_id"] == "job-1004"


# --- Production refusals ---------------------------------------------------------------------------------------


def test_production_refuses_unsafe_cycle3_configuration() -> None:
    with pytest.raises(ValidationError, match="INSTANT_OTP_PEPPER"):
        production_settings(instant_otp_enabled=True)
    with pytest.raises(ValidationError, match="NOTIFICATION_PROVIDER=fcm"):
        production_settings(instant_notifications_enabled=True)
    with pytest.raises(ValidationError, match="FCM_CREDENTIALS_FILE"):
        make_settings(notification_provider="fcm")
    with pytest.raises(ValidationError, match="at least 32"):
        make_settings(instant_otp_pepper="short")
    with pytest.raises(ValidationError, match="INSTANT_KYC_REQUIRED_DOCUMENTS"):
        make_settings(instant_kyc_required_documents="aadhaar,passport")
    ok = production_settings(instant_otp_enabled=True, instant_otp_pepper="p" * 40,
                             instant_notifications_enabled=True, notification_provider="fcm",
                             fcm_credentials_file="/run/secrets/fcm.json")
    assert ok.instant_otp_enabled and "p" * 40 not in repr(ok)


def test_every_cycle3_flag_defaults_off() -> None:
    settings = make_settings()
    assert not any(getattr(settings, flag) for flag in ALL_ON)
    assert settings.notification_provider == "mock" and settings.kyc_required_documents == ("aadhaar", "bank", "photo")



@pytest.mark.parametrize("module, command", [("app.notifications.ops", "deliver"), ("app.autodispatch.ops", "run")])
def test_cycle3_cli_runs_as_a_standalone_process(tmp_path, module: str, command: str) -> None:
    """Regression (live E2E): in a fresh interpreter the CLI must register every
    model, or flushing a notification fails on the notifications.job_id -> jobs
    foreign key. Runs the real CLI against the DISPOSABLE PostgreSQL only."""
    import os
    import subprocess
    import sys

    from alembic import command as alembic
    from sqlalchemy import create_engine, text

    from tests.disposable_db import assert_disposable, disposable_postgres_url
    from tests.test_evidence_migration import _config

    pg_url = disposable_postgres_url()
    if not pg_url:
        pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
    engine = create_engine(pg_url)
    assert_disposable(engine)

    def reset() -> None:  # the same reset as the migration tests' disposable fixture
        import app.db.models  # noqa: F401
        from app.db.base import Base

        Base.metadata.drop_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))

    reset()
    try:
        alembic.upgrade(_config(pg_url), "head")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("DATABASE_URL", "INSTANT_"))}
        env.update(DATABASE_URL=pg_url, APP_ENV="development", PYTHONPATH=str(__import__("pathlib").Path(__file__).resolve().parents[1]),
                   INSTANT_NOTIFICATIONS_ENABLED="true", INSTANT_AUTO_DISPATCH_ENABLED="true")
        seed = subprocess.run([sys.executable, "-m", "app.dev.seed"], env=env, cwd=tmp_path, capture_output=True,
                              text=True, timeout=120)
        assert seed.returncode == 0, seed.stderr[-800:]
        with engine.begin() as connection:  # one pending notification about a seeded job
            connection.execute(text(
                "INSERT INTO notifications (id, recipient_type, recipient_id, category, title, body, job_id, "
                "delivery_status, delivery_attempts, created_at, updated_at) VALUES ('ntf-cli', 'worker', 'w-1001', "
                "'offer_new', 't', 'b', 'job-1001', 'pending', 0, now(), now())"))
        result = subprocess.run([sys.executable, "-m", module, command], env=env, cwd=tmp_path, capture_output=True,
                                text=True, timeout=120)
        assert "NoReferencedTableError" not in result.stdout + result.stderr, result.stderr[-1500:]
        assert result.returncode in (0, 1), result.stderr[-1500:]
        if module == "app.notifications.ops":
            assert result.returncode == 0, result.stdout
            with engine.connect() as connection:
                assert connection.execute(text(
                    "SELECT delivery_status FROM notifications WHERE id = 'ntf-cli'")).scalar() == "no_device"
    finally:
        reset()
        engine.dispose()
