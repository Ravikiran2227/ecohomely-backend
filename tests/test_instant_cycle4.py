"""Instant Cycle 4 (docs/instant_cycle4_contract.md): deep links, delivery
tracking and retry, Ops delivery view, Ops-controlled worker activation, the
scheduler (backoff, leases, heartbeats, monitoring, alerts), the alert board
with acknowledgement and escalation (mock), and the production refusals.
SQLite (create_all); no network, no real push, no real out-of-hours channel."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app.activation.models import WorkerStatusEvent
from app.alerts.escalation import MockAlertNotifier, key_of, run_escalation
from app.alerts.models import AlertAcknowledgement, AlertEscalation
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.customers.models import Customer
from app.db.session import Database
from app.jobs.models import Job
from app.main import create_app
from app.maintenance.lock import acquire
from app.notifications.delivery import MAX_ATTEMPTS, backoff, deliver_one, due
from app.notifications.models import Notification, NotificationCategory, NotificationDelivery, OwnerType
from app.notifications.provider import FcmPushProvider, MockPushProvider, PushResult
from app.notifications.service import enqueue
from app.offers.models import JobOffer
from app.scheduler.models import SchedulerHeartbeat
from app.scheduler.runner import MAX_BACKOFF_SECONDS, Scheduler, Task, next_delay, run_offer_expiry
from app.workers.models import Worker
from tests.conftest import bearer, make_settings, production_settings, schedule_every_day

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
CUSTOMER = bearer("dev-customer-account:cust-1001")
WORKER = bearer("dev:w-1001:vendor_worker")
OPS = bearer("dev-operations:ops-1")
API = "/api/v1"
JOB = "job-1001"
CYCLE3 = {"instant_otp_enabled": True, "instant_notifications_enabled": True, "instant_extra_work_enabled": True,
          "instant_auto_dispatch_enabled": True, "instant_worker_onboarding_enabled": True,
          "instant_operations_alerts_enabled": True}
ALL_ON = {**CYCLE3, "instant_worker_activation_enabled": True, "instant_scheduler_enabled": True,
          "instant_alert_acks_enabled": True}
ESCALATION = {"instant_alert_escalation_enabled": True, "instant_alert_escalation_after_minutes": 15,
              "instant_alert_oncall_recipients": "oncall-a,oncall-b"}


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


def _rows(db: Database, model: Any, **where: Any) -> list[Any]:
    with db.session_factory() as session:
        rows = list(session.scalars(select(model).filter_by(**where)))
        session.expunge_all()
        return rows


def _reason(response: Any) -> str:
    return str(response.json()["error"]["details"]["reason"])


def _notify(db: Database, **kw: Any) -> str:
    with db.session_factory() as session, session.begin():
        defaults = {"recipient_type": OwnerType.WORKER, "recipient_id": "w-1001",
                    "category": NotificationCategory.OFFER_NEW, "title": "New job offer", "body": "b", "now": NOW,
                    "job_id": JOB, "offer_id": "o-1"}
        return enqueue(session, **{**defaults, **kw}).id


# --- Flags off: Cycles 1–3 unchanged --------------------------------------------------------------------------


def test_every_cycle4_route_is_absent_while_off(seeded_database: Database, clock: Clock) -> None:
    client = next(_client(seeded_database, clock, **CYCLE3))  # Cycle 3 on, Cycle 4 off
    for method, path in (("GET", "/dev/operations/workers/w-1001/activation"),
                         ("POST", "/dev/operations/workers/w-1001/activation"),
                         ("GET", "/dev/operations/workers/w-1001/onboarding"), ("GET", "/dev/operations/scheduler"),
                         ("GET", "/dev/operations/alert-board"),
                         ("POST", "/dev/operations/alert-board/acknowledgements")):
        assert client.request(method, f"{API}{path}", headers=OPS, json={}).status_code == 404, path
    # Cycle 3 alerts keep their shape exactly.
    assert set(client.get(f"{API}/dev/operations/alerts", headers=OPS).json()) == {"generated_at", "items"}


def test_every_cycle4_flag_defaults_off() -> None:
    settings = make_settings()
    assert not (settings.instant_worker_activation_enabled or settings.instant_scheduler_enabled
                or settings.instant_alert_acks_enabled or settings.instant_alert_escalation_enabled)
    assert settings.instant_alert_escalation_after_minutes is None and settings.oncall_recipients == ()


# --- Notifications: deep links, tracking, retry, Ops view -----------------------------------------------------


def test_push_payload_carries_the_deep_link_route(on: TestClient, seeded_database: Database) -> None:
    on.put(f"{API}/worker/devices", headers=WORKER, json={"token": "w-token", "platform": "android"})
    on.put(f"{API}/customer/devices", headers=CUSTOMER, json={"token": "c-token", "platform": "ios"})
    ids = [_notify(seeded_database),
           _notify(seeded_database, category=NotificationCategory.OFFER_EXPIRED),
           _notify(seeded_database, category=NotificationCategory.JOB_CANCELLED, offer_id=None),
           _notify(seeded_database, recipient_type=OwnerType.CUSTOMER, recipient_id="cust-1001",
                   category=NotificationCategory.BOOKING_UPDATE, offer_id=None)]
    provider = MockPushProvider()
    with seeded_database.session_factory() as session, session.begin():
        for nid in ids:
            assert deliver_one(session, nid, provider, NOW) == "simulated"
    assert [p["route"] for p in provider.payloads] == [
        "/offers/o-1", "/offers", f"/jobs/{JOB}", f"/bookings/{JOB}"]
    # The customer / worker feeds keep their Cycle 3 shape (route is derivable, not added).
    item = on.get(f"{API}/customer/notifications", headers=CUSTOMER).json()["items"][0]
    assert "route" not in item and item["delivery"] == "simulated"


def test_delivery_tracking_retry_backoff_and_final_failure(on: TestClient, seeded_database: Database) -> None:
    on.put(f"{API}/worker/devices", headers=WORKER, json={"token": "flaky", "platform": "android"})
    nid = _notify(seeded_database)

    class Failing:
        name, real = "fcm", True

        def send(self, token: str, title: str, body: str, data: dict[str, str]) -> PushResult:
            return PushResult(ok=False, error="UnavailableError")

    now = NOW
    for attempt in range(1, MAX_ATTEMPTS + 1):
        with seeded_database.session_factory() as session, session.begin():
            assert due(session, 10, now) == [nid], attempt
            assert deliver_one(session, nid, Failing(), now) == "failed"
            session.flush()  # the app's sessions don't autoflush
            row = session.get(Notification, nid)
            if attempt < MAX_ATTEMPTS:
                assert row.next_attempt_at.replace(tzinfo=UTC) == now + backoff(attempt)  # SQLite returns naive
                assert due(session, 10, now) == []  # waits for its retry time
                now = row.next_attempt_at.replace(tzinfo=UTC)
            else:
                assert row.next_attempt_at is None
    with seeded_database.session_factory() as session:
        assert due(session, 10, now + timedelta(hours=1)) == []  # no attempts left
    assert [backoff(n).total_seconds() / 60 for n in (1, 2, 3, 4)] == [1, 2, 4, 8]
    tracked = _rows(seeded_database, NotificationDelivery, notification_id=nid)
    assert [(d.attempt, d.outcome, d.error_code) for d in sorted(tracked, key=lambda d: d.id)] == [
        (n, "failed", "UnavailableError") for n in range(1, MAX_ATTEMPTS + 1)]
    detail = on.get(f"{API}/dev/operations/notifications/{nid}", headers=OPS).json()
    assert detail["delivery_status"] == "failed" and detail["delivery_attempts"] == MAX_ATTEMPTS
    assert detail["route"] == "/offers/o-1" and len(detail["deliveries"]) == MAX_ATTEMPTS
    assert "flaky" not in str(detail)  # never the token
    page = on.get(f"{API}/dev/operations/notifications?status=failed", headers=OPS).json()
    assert page["total"] == 1 and page["items"][0]["id"] == nid
    assert on.get(f"{API}/dev/operations/notifications", headers=WORKER).status_code in (401, 403)


def test_fcm_message_id_priority_and_invalid_token_are_tracked(on: TestClient, seeded_database: Database) -> None:
    from firebase_admin import messaging

    on.put(f"{API}/worker/devices", headers=WORKER, json={"token": "good", "platform": "android"})
    on.put(f"{API}/worker/devices", headers=WORKER, json={"token": "gone", "platform": "android"})
    messages: list[Any] = []

    def sender(message: Any) -> str:
        if message.token == "gone":
            raise messaging.UnregisteredError("unregistered")
        messages.append(message)
        return "projects/p/messages/123"

    nid = _notify(seeded_database)
    with seeded_database.session_factory() as session, session.begin():
        assert deliver_one(session, nid, FcmPushProvider("unused.json", sender=sender), NOW) == "sent"
    assert messages[0].android.priority == "high" and messages[0].data["route"] == "/offers/o-1"
    outcomes = {d.outcome: d for d in _rows(seeded_database, NotificationDelivery, notification_id=nid)}
    assert outcomes["sent"].provider_message_id == "projects/p/messages/123"
    assert outcomes["token_invalid"].error_code == "unregistered"
    normal = FcmPushProvider.build_message("t", "x", "y", {"category": "booking_update"})
    assert normal.android.priority == "normal"


# --- Worker activation ---------------------------------------------------------------------------------------

APPLICANT = bearer("dev-applicant:uid-c4-applicant:+919000000044")


def _approve_application(client: TestClient) -> str:
    body = {"name": "Asha K", "service_categories": ["cleaning"]}
    application = client.post(f"{API}/worker/applications", headers=APPLICANT, json=body).json()
    for doc, last4 in (("aadhaar", "1111"), ("bank", "2222"), ("photo", None)):
        client.put(f"{API}/worker/applications/me/documents/{doc}", headers=APPLICANT,
                   json={"number_last4": last4, "declaration": True} if last4 else {"declaration": True})
    base = f"{API}/dev/operations/worker-applications/{application['id']}"
    client.post(f"{base}/start-review", headers=OPS)
    for doc in ("aadhaar", "bank", "photo"):
        client.post(f"{base}/documents/{doc}/decision", headers=OPS, json={"decision": "verified"})
    approved = client.post(f"{base}/decision", headers=OPS, json={"decision": "approved",
                                                                  "workforce_type": "vendor_worker"})
    assert approved.status_code == 200, approved.text
    return str(approved.json()["worker_id"])


def test_approval_creates_an_inactive_worker_that_ops_activate(on: TestClient, seeded_database: Database) -> None:
    worker_id = _approve_application(on)
    assert _rows(seeded_database, Worker, id=worker_id)[0].active is False
    status = on.get(f"{API}/worker/applications/me/status", headers=APPLICANT).json()
    assert status == {"application_id": status["application_id"], "application_status": "approved",
                      "worker_id": worker_id, "worker_active": False}
    me = on.get(f"{API}/worker/me", headers=bearer(f"dev:{worker_id}:vendor_worker"))
    assert me.status_code == 403 and _reason(me) == "worker_inactive"

    base = f"{API}/dev/operations/workers/{worker_id}/activation"
    view = on.get(base, headers=OPS).json()
    assert view["active"] is False and view["dispatch_ready"] is False
    assert view["missing"] == ["territory", "skill", "qualification", "capacity", "schedule"]
    assert [e["event_type"] for e in view["events"]] == ["created_inactive"]
    activated = on.post(base, headers=OPS, json={"active": True})
    assert activated.status_code == 200 and activated.json()["active"] is True
    assert on.post(base, headers=OPS, json={"active": True}).json()["events"][-1]["event_type"] == "activated"
    assert len(_rows(seeded_database, WorkerStatusEvent, worker_id=worker_id)) == 2  # repeat: no new event
    assert on.get(f"{API}/worker/applications/me/status", headers=APPLICANT).json()["worker_active"] is True
    assert on.get(f"{API}/worker/me", headers=bearer(f"dev:{worker_id}:vendor_worker")).status_code == 200

    no_reason = on.post(base, headers=OPS, json={"active": False})
    assert no_reason.status_code == 422 and _reason(no_reason) == "reason_required"
    off = on.post(base, headers=OPS, json={"active": False, "reason": "Documents expired"}).json()
    assert off["active"] is False and off["events"][-1] == {**off["events"][-1], "event_type": "deactivated",
                                                            "reason": "Documents expired", "actor_id": "ops-1"}
    story = on.get(f"{API}/dev/operations/workers/{worker_id}/onboarding", headers=OPS).json()
    assert story["application"]["status"] == "approved" and story["application"]["phone"] == "+919000000044"
    assert [e["event_type"] for e in story["activation"]["events"]] == ["created_inactive", "activated", "deactivated"]
    assert on.post(base, headers=WORKER, json={"active": True}).status_code in (401, 403)


def test_deactivation_is_refused_while_the_worker_holds_open_jobs(on: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        job.status, job.assigned_worker_id = "accepted", "w-1001"
    base = f"{API}/dev/operations/workers/w-1001/activation"
    refused = on.post(base, headers=OPS, json={"active": False, "reason": "Leaving"})
    assert refused.status_code == 409 and _reason(refused) == "worker_has_open_jobs"
    assert refused.json()["error"]["details"]["job_ids"] == [JOB]
    assert _rows(seeded_database, Worker, id="w-1001")[0].active is True
    seeded_view = on.get(base, headers=OPS).json()  # seed worker: set up through the existing Ops routes
    assert seeded_view["active"] is True and seeded_view["events"] == [] and seeded_view["open_job_ids"] == [JOB]
    story = on.get(f"{API}/dev/operations/workers/w-1001/onboarding", headers=OPS).json()
    assert story["application"] is None  # created before Cycle 3 onboarding


def test_approval_without_the_activation_flag_keeps_the_cycle3_behaviour(seeded_database: Database,
                                                                           clock: Clock) -> None:
    client = next(_client(seeded_database, clock, **CYCLE3))
    worker_id = _approve_application(client)
    assert _rows(seeded_database, Worker, id=worker_id)[0].active is True
    assert _rows(seeded_database, WorkerStatusEvent) == []


# --- Scheduler -----------------------------------------------------------------------------------------------


def test_backoff_doubles_and_is_capped() -> None:
    assert [next_delay(60, f) for f in (0, 1, 2, 3, 4)] == [60, 120, 240, 480, MAX_BACKOFF_SECONDS]


def test_scheduler_runs_due_tasks_records_heartbeats_and_backs_off(seeded_database: Database, clock: Clock) -> None:
    calls: list[str] = []
    outcomes = {"good": [0] * 5, "bad": ["boom", 1, 0]}

    def runner(name: str) -> Any:
        def run(database: Any, settings: Any, now: Any) -> tuple[int, dict[str, Any]]:
            calls.append(name)
            result = outcomes[name].pop(0)
            if result == "boom":
                raise RuntimeError("secret detail never stored")
            return int(result), {}
        return run

    registry = (Task("good", lambda s: True, lambda s: 60, runner("good")),
                Task("bad", lambda s: True, lambda s: 60, runner("bad")))
    settings = make_settings(instant_scheduler_enabled=True)
    scheduler = Scheduler(seeded_database, settings, clock=clock, registry=registry, instance_id="sch-test",
                          tasks=("good", "bad"))
    assert scheduler.tick() == {"good": "ok", "bad": "error"}  # one failure never stops the other
    beats = {h.task: h for h in _rows(seeded_database, SchedulerHeartbeat)}
    assert beats["bad"].last_error_type == "RuntimeError" and beats["bad"].consecutive_failures == 1
    assert "secret" not in str(vars(beats["bad"]))
    assert beats["bad"].next_run_at.replace(tzinfo=UTC) == NOW + timedelta(seconds=120)  # backoff
    assert beats["good"].next_run_at.replace(tzinfo=UTC) == NOW + timedelta(seconds=60)
    assert scheduler.tick() == {}  # nothing due yet
    clock.now = NOW + timedelta(seconds=61)
    assert scheduler.tick() == {"good": "ok"}  # bad still backing off
    clock.now = NOW + timedelta(seconds=121)
    assert scheduler.tick() == {"good": "ok", "bad": "problems"}
    assert _rows(seeded_database, SchedulerHeartbeat, task="bad")[0].consecutive_failures == 2
    clock.now = NOW + timedelta(seconds=121 + 239)
    assert scheduler.tick() == {"good": "ok"}  # bad waits 240 s after its second failure
    clock.now = NOW + timedelta(seconds=121 + 240)
    assert scheduler.tick() == {"bad": "ok"}
    assert _rows(seeded_database, SchedulerHeartbeat, task="bad")[0].consecutive_failures == 0
    scheduler.stop()
    assert scheduler.tick() == {}  # stopping: no new task starts


def test_scheduler_survives_a_tick_that_raises_and_backs_off(seeded_database: Database, clock: Clock) -> None:
    """Safe restart: a database outage (even the heartbeat write fails) must not kill the loop."""
    settings = make_settings(instant_scheduler_enabled=True)
    scheduler = Scheduler(seeded_database, settings, clock=clock, registry=(), instance_id="sch-outage")
    ticks: list[int] = []

    def tick() -> dict[str, str]:
        ticks.append(1)
        if len(ticks) <= 2:
            raise ConnectionError("database unreachable")
        scheduler.stop()
        return {}

    scheduler.tick = tick  # type: ignore[method-assign]
    slept: list[float] = []
    scheduler.run_forever(sleep=slept.append, poll_seconds=1.0)
    assert len(ticks) == 3  # kept going after two failed ticks, then stopped cleanly
    assert len(slept) == 10 + 20  # paused 10 s, then 20 s (doubling backoff)


def test_offer_expiry_task_expires_and_respects_the_lease(seeded_database: Database) -> None:
    from app.autodispatch.ops import run_auto_dispatch

    schedule_every_day(seeded_database, "w-1001", "w-2002")
    real_now = datetime.now(UTC)
    run_auto_dispatch(seeded_database, offer_ttl_minutes=10, max_attempts=5, batch=50, max_minutes=1,
                      clock=lambda: real_now)
    later = real_now + timedelta(minutes=11)
    assert acquire(seeded_database.engine, "offer-expiry", "another-instance", now=later, ttl=timedelta(minutes=5))
    code, report = run_offer_expiry(seeded_database, batch=50, max_minutes=1, clock=lambda: later)
    assert code == 3 and report["status"] == "skipped_locked"  # a second instance never runs it twice
    code, report = run_offer_expiry(seeded_database, batch=50, max_minutes=1,
                                    clock=lambda: later + timedelta(minutes=6))  # the other lease expired
    assert code == 0 and report["reconciled"] == ["job-1005"], report
    assert _rows(seeded_database, JobOffer, job_id="job-1005")[0].status == "expired"
    assert _rows(seeded_database, Job, id="job-1005")[0].status == "ready_for_dispatch"  # not re-offered by this task


def test_scheduler_status_and_alerts(on: TestClient, seeded_database: Database, clock: Clock) -> None:
    status = on.get(f"{API}/dev/operations/scheduler", headers=OPS).json()
    tasks = {t["task"]: t for t in status["tasks"]}
    assert status["enabled"] is True and tasks["offer_expiry"]["stale"] is True  # never ran
    assert tasks["alert_escalation"]["enabled"] is False and tasks["alert_escalation"]["stale"] is False
    alerts = on.get(f"{API}/dev/operations/alerts", headers=OPS).json()["items"]
    assert {a["reference_id"] for a in alerts if a["kind"] == "scheduler_stale"} == {
        "offer_expiry", "auto_dispatch", "deliver",
        "trial_reminders"}  # handover 10I: T2's trial reminders run with the notifications flag
    scheduler = Scheduler(seeded_database, make_settings(**ALL_ON), clock=clock, tasks=("offer_expiry", "deliver"))
    assert scheduler.tick() == {"offer_expiry": "ok", "deliver": "ok"}
    tasks = {t["task"]: t for t in on.get(f"{API}/dev/operations/scheduler", headers=OPS).json()["tasks"]}
    assert tasks["offer_expiry"]["stale"] is False and tasks["offer_expiry"]["last_status"] == "ok"
    with seeded_database.session_factory() as session, session.begin():
        session.get(SchedulerHeartbeat, "deliver").consecutive_failures = 3
    alerts = on.get(f"{API}/dev/operations/alerts", headers=OPS).json()["items"]
    assert any(a["kind"] == "scheduler_failing" and a["reference_id"] == "deliver" for a in alerts)
    clock.now = NOW + timedelta(minutes=10)  # 3 × 60 s + 60 s later: stale again
    tasks = {t["task"]: t for t in on.get(f"{API}/dev/operations/scheduler", headers=OPS).json()["tasks"]}
    assert tasks["offer_expiry"]["stale"] is True


def test_a_never_run_task_keeps_one_alert_key_so_acknowledgement_sticks(on: TestClient, clock: Clock) -> None:
    """Regression: `since` of a never-finished task is "now" (display only); its key must not
    change on every read, or an acknowledgement would vanish and escalation would repeat."""
    def stale_auto_dispatch() -> dict[str, Any]:
        items = on.get(f"{API}/dev/operations/alert-board", headers=OPS).json()["items"]
        return next(i for i in items if i["kind"] == "scheduler_stale" and i["reference_id"] == "auto_dispatch")

    first = stale_auto_dispatch()
    assert first["key"] == "scheduler_stale:auto_dispatch:never"
    assert on.post(f"{API}/dev/operations/alert-board/acknowledgements", headers=OPS,
                   json={"key": first["key"]}).status_code == 201
    clock.now = NOW + timedelta(minutes=7)
    later = stale_auto_dispatch()
    assert later["key"] == first["key"] and later["acknowledged"] is True
    assert later["since"] != first["since"]  # display only


# --- Alert board, acknowledgement, escalation ------------------------------------------------------------------


def _stale_request(db: Database) -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, JOB)
        job.status, job.updated_at = "requested", NOW - timedelta(hours=2)


def test_alert_board_acknowledgement(on: TestClient, seeded_database: Database) -> None:
    _stale_request(seeded_database)
    board = on.get(f"{API}/dev/operations/alert-board", headers=OPS).json()
    item = next(i for i in board["items"] if i["kind"] == "requested_awaiting_validation")
    assert item["acknowledged"] is False and item["key"].startswith(f"requested_awaiting_validation:{JOB}:")
    assert board["counts"]["unacknowledged"] == len(board["items"])
    acked = on.post(f"{API}/dev/operations/alert-board/acknowledgements", headers=OPS,
                    json={"key": item["key"], "note": "Calling the customer"})
    assert acked.status_code == 201 and acked.json()["acknowledgement"]["by"] == "ops-1"
    again = on.post(f"{API}/dev/operations/alert-board/acknowledgements", headers=bearer("dev-operations:ops-2"),
                    json={"key": item["key"]})
    assert again.status_code == 200 and again.json()["acknowledgement"]["by"] == "ops-1"  # the first one stands
    gone = on.post(f"{API}/dev/operations/alert-board/acknowledgements", headers=OPS, json={"key": "nope:-:x"})
    assert gone.status_code == 404 and _reason(gone) == "alert_not_active"
    assert len(_rows(seeded_database, AlertAcknowledgement)) == 1
    assert on.get(f"{API}/dev/operations/alert-board", headers=WORKER).status_code in (401, 403)


def test_escalation_is_mock_once_per_alert_and_skips_acknowledged(seeded_database: Database, clock: Clock) -> None:
    with seeded_database.session_factory() as session, session.begin():
        for job_id in ("job-1001", "job-1002"):
            job = session.get(Job, job_id)
            job.status, job.assigned_worker_id, job.updated_at = "ready_for_dispatch", None, NOW
        from app.autodispatch.models import DispatchAttempt
        for job_id in ("job-1001", "job-1002"):
            session.add(DispatchAttempt(run_id="r", job_id=job_id, outcome="no_candidate",
                                        reason="no_candidate_available", created_at=NOW - timedelta(minutes=20)))
    settings = make_settings(**ALL_ON, **ESCALATION)
    from app.alerts.router import compute
    with seeded_database.session_factory() as session:
        keys = {i.job_id: key_of(i) for i in compute(session, NOW, settings) if i.kind == "dispatch_no_candidate"}
    with seeded_database.session_factory() as session, session.begin():
        session.add(AlertAcknowledgement(alert_key=keys["job-1002"], kind="dispatch_no_candidate",
                                         acknowledged_by="ops-1", created_at=NOW))
    notifier = MockAlertNotifier()
    code, report = run_escalation(seeded_database, settings, notifier, clock=clock)
    assert code == 0 and report["real"] is False and report["escalated"] == [keys["job-1001"]]
    assert notifier.sent == [("oncall-a", "ECOHOMELY alert: dispatch_no_candidate"),
                             ("oncall-b", "ECOHOMELY alert: dispatch_no_candidate")]
    rows = _rows(seeded_database, AlertEscalation)
    assert [(r.outcome, r.recipients, r.channel) for r in rows] == [("simulated", 2, "mock")]
    code, report = run_escalation(seeded_database, settings, MockAlertNotifier(), clock=clock)
    assert report["escalated"] == []  # once per alert
    client = next(_client(seeded_database, clock, **ALL_ON, **ESCALATION))
    board = {i["key"]: i for i in client.get(f"{API}/dev/operations/alert-board", headers=OPS).json()["items"]}
    assert board[keys["job-1001"]]["escalated_at"] is not None and board[keys["job-1002"]]["escalated_at"] is None
    clock.now = NOW  # younger than the delay: nothing new
    disabled = make_settings(**ALL_ON)
    assert run_escalation(seeded_database, disabled, MockAlertNotifier(), clock=clock)[0] == 2


# --- Production refusals -------------------------------------------------------------------------------------


def test_escalation_needs_its_owner_decisions_and_is_refused_in_production() -> None:
    with pytest.raises(ValidationError, match="INSTANT_ALERT_ESCALATION_AFTER_MINUTES"):
        make_settings(instant_alert_escalation_enabled=True)
    with pytest.raises(ValidationError, match="INSTANT_ALERT_ESCALATION_AFTER_MINUTES"):
        make_settings(instant_alert_escalation_enabled=True, instant_alert_escalation_after_minutes=10)
    assert make_settings(**ESCALATION).oncall_recipients == ("oncall-a", "oncall-b")
    with pytest.raises(ValidationError, match="not available when APP_ENV=production"):
        production_settings(**ESCALATION)
    for flag in ("instant_worker_activation_enabled", "instant_scheduler_enabled", "instant_alert_acks_enabled"):
        assert getattr(production_settings(**{flag: True}), flag) is True  # no external integration needed
