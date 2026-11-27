"""T-M1b: the 50/50 split, payment kinds, ASAP-only booking, the 5-minute offer window and the automatic cancel with a
full refund of a booking nobody accepted (decision D1). Builds on the Cycle 2 booking fixtures."""

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.cancellations import no_partner
from app.db.session import Database, real_sqlite_transactions
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.payments.models import Payment, Refund
from app.payments.provider import MockPaymentProvider
from app.pricing import price_book
from app.scheduler import runner
from tests.conftest import make_settings
from tests.test_instant_batch_a import (  # noqa: F401 - fixtures and helpers of the Cycle 2 booking tests
    ADVANCE, BALANCE, CUSTOMER, GST, JOBS, NOW, PACKAGE, SUBTOTAL, TOTAL, Clock, _book, _client, _customers, _job,
    _paid_booking, _rows, _set, _verify, clock, off, on,
)

API = "/api/v1"


@pytest.fixture(autouse=True)
def _transactions(seeded_database: Database) -> None:
    real_sqlite_transactions(seeded_database.engine)  # a refused request must undo its reservation, as on PostgreSQL


# --- the split rule ---------------------------------------------------------------------------------------------------


def test_the_split_is_ceil_half_and_always_adds_up() -> None:
    assert price_book.split_minor(100) == (50, 50)
    assert price_book.split_minor(99_999) == (50_000, 49_999)  # the odd paisa goes to the advance
    assert price_book.split_minor(1) == (1, 0) and price_book.split_minor(0) == (0, 0)
    for total in [*range(0, 2001), 117_882, 10**9 + 1, 10**12 + 7]:
        advance, balance = price_book.split_minor(total)
        assert advance + balance == total and advance >= balance and advance - balance in (0, 1) and balance >= 0


def test_the_quote_carries_the_split(on: TestClient) -> None:
    quote = on.get(f"{API}/customer/quote?package_id=bathroom-full-deep&quantity=1", headers=CUSTOMER)
    assert quote.status_code == 200, quote.text
    body = quote.json()
    assert (body["total_minor"], body["advance_minor"], body["balance_minor"], body["split_rule"]) == (
        TOTAL, ADVANCE, BALANCE, "50_50_v1")
    assert body["advance_minor"] + body["balance_minor"] == body["total_minor"]
    assert {"subtotal_minor", "gst_minor", "price_status", "package_version"} <= set(body)  # nothing was removed


def test_a_booking_freezes_the_split_and_orders_only_the_advance(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    assert created["price"]["advance_minor"] == ADVANCE and created["price"]["balance_minor"] == BALANCE
    assert created["payment"]["amount_minor"] == ADVANCE and created["payment"]["kind"] == "advance"
    job = _job(seeded_database, created["id"])
    assert (job.total_minor, job.advance_minor, job.balance_minor) == (TOTAL, ADVANCE, BALANCE)
    [payment] = _rows(seeded_database, Payment)
    assert (payment.kind, payment.sequence, payment.amount_minor) == ("advance", 1, ADVANCE)
    again = _book(on)  # a replay answers the same booking and writes nothing
    assert again.status_code == 200 and again.json()["id"] == created["id"] and len(_rows(seeded_database, Payment)) == 1


def test_a_split_that_does_not_add_up_is_refused_by_the_database(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    with pytest.raises(IntegrityError):
        _set(seeded_database, created["id"], advance_minor=1, balance_minor=1)
    with pytest.raises(IntegrityError):
        _set(seeded_database, created["id"], balance_minor=None)  # both set, or neither


def test_one_payment_per_job_kind_and_sequence(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    [advance] = _rows(seeded_database, Payment)

    def add(kind: str, sequence: int, order: str) -> None:
        with seeded_database.session_factory() as session, session.begin():
            session.add(Payment(id=f"pay-{order}", job_id=created["id"], kind=kind, sequence=sequence, provider="mock",
                                provider_order_id=f"order_{order}", receipt=f"receipt-{order}", amount_minor=100,
                                currency="INR", status="created", refunded_minor=0, expires_at=NOW + timedelta(hours=1),
                                created_at=NOW, updated_at=NOW))

    with pytest.raises(IntegrityError):
        add("advance", 1, "dup")  # a second advance of the same sequence
    add("balance", 1, "bal1")  # one balance and several extras are allowed
    add("extra", 1, "ext1")
    add("extra", 2, "ext2")
    with pytest.raises(IntegrityError):
        add("balance", 1, "bal2")
    with pytest.raises(IntegrityError):
        add("refund", 1, "bad")  # unknown kind
    with pytest.raises(IntegrityError):
        add("extra", 0, "zero")  # sequence starts at 1
    assert len(_rows(seeded_database, Payment)) == 4 and advance.kind == "advance"


def test_the_advance_lookup_ignores_the_other_kinds(on: TestClient, seeded_database: Database) -> None:
    from app.payments import service as payments

    created = _book(on).json()
    with seeded_database.session_factory() as session, session.begin():
        session.add(Payment(id="pay-bal", job_id=created["id"], kind="balance", sequence=1, provider="mock",
                            provider_order_id="order_bal", receipt="receipt-bal", amount_minor=5, currency="INR",
                            status="created", refunded_minor=0, expires_at=NOW, created_at=NOW, updated_at=NOW))
    with seeded_database.session_factory() as session:
        assert payments.payment_for_job(session, created["id"]).kind == "advance"
        assert payments.payment_for_job(session, created["id"], "balance").id == "pay-bal"
        assert payments.payment_for_job(session, created["id"], "extra") is None


# --- ASAP only (E-42) -------------------------------------------------------------------------------------------------


def test_the_mvp_books_asap_only(on: TestClient, seeded_database: Database) -> None:
    scheduled = _book(on, {**PACKAGE, "timing": "scheduled"}, key="tm1b-timing-key-1")
    assert scheduled.status_code == 422
    assert scheduled.json()["error"]["details"] == {"reason": "scheduled_not_enabled", "field": "timing"}
    assert _book(on, {**PACKAGE, "timing": "asap"}, key="tm1b-timing-key-2").status_code == 201
    assert _book(on, PACKAGE, key="tm1b-timing-key-3").status_code == 201  # `timing` is optional
    assert _book(on, {**PACKAGE, "timing": "later"}, key="tm1b-timing-key-4").status_code == 422
    mine = [j for j in _rows(seeded_database, Job) if j.customer_id == "cust-1001"]
    assert len(mine) == 2  # the refusals created nothing


def test_scheduled_booking_works_only_when_switched_on(seeded_database: Database, clock: Clock) -> None:
    client = next(_client(seeded_database, clock, instant_pricing_enabled=True, instant_payments_enabled=True,
                          instant_scheduled_booking_enabled=True))
    assert _book(client, {**PACKAGE, "timing": "scheduled"}, key="tm1b-timing-key-on").status_code == 201


def test_an_asap_booking_keeps_its_old_fingerprint(on: TestClient, seeded_database: Database) -> None:
    first = _book(on, {**PACKAGE, "timing": "asap"}, key="tm1b-fp-key-1")
    same = _book(on, PACKAGE, key="tm1b-fp-key-1")  # the same booking without the optional field replays
    assert same.status_code == 200 and same.json()["id"] == first.json()["id"]


def test_cr_a7_an_asap_booking_needs_no_scheduled_at(on: TestClient, seeded_database: Database, clock: Clock) -> None:
    """CR-A7 (handover 10I): ASAP without `scheduled_at` books (201); the server sets the visit time
    (`instant_asap_lead_minutes`, default 120, to the minute); a replay later still answers the same booking; a
    scheduled booking without a time is refused (422); and the advance verify (E-44) needs no `payment_id`."""
    body = {k: v for k, v in PACKAGE.items() if k != "scheduled_at"}
    created = _book(on, {**body, "timing": "asap"}, key="cr-a7-asap-key-1")
    assert created.status_code == 201, created.text
    job = _job(seeded_database, created.json()["id"])
    visit = job.scheduled_at if job.scheduled_at.tzinfo else job.scheduled_at.replace(tzinfo=NOW.tzinfo)
    assert visit == (NOW + timedelta(minutes=120)).replace(second=0, microsecond=0)
    clock.now = NOW + timedelta(minutes=3)  # a replay later: the server-chosen time is not in the fingerprint
    again = _book(on, {**body, "timing": "asap"}, key="cr-a7-asap-key-1")
    assert again.status_code == 200 and again.json()["id"] == job.id
    assert _book(on, body, key="cr-a7-asap-key-2").status_code == 201  # `timing` omitted = ASAP
    scheduled = _book(on, {**body, "timing": "scheduled"}, key="cr-a7-asap-key-3")
    assert scheduled.status_code == 422
    # E-44: the body is the provider's order id, payment id and signature; the server finds the advance by job
    from app.payments.router import PaymentVerifyRequest

    assert "payment_id" not in PaymentVerifyRequest.model_fields
    paid = _verify(on, job.id, created.json()["payment"]["provider_order_id"], payment_id="pay_cr_a7")
    assert paid.status_code == 200 and paid.json()["outcome"] == "captured"


# --- the offer window -------------------------------------------------------------------------------------------------


def test_the_offer_window_defaults_to_five_minutes() -> None:
    assert make_settings().instant_offer_ttl_minutes == 5
    assert make_settings(instant_offer_ttl_minutes=7).instant_offer_ttl_minutes == 7


# --- no partner: cancel with a full refund (D1) --------------------------------------------------------------------------


def _dispatching(client: TestClient, db: Database, key: str, status: str = "ready_for_dispatch",
                 started_at: Any = NOW) -> str:
    created = _book(client, key=key).json()  # a distinct provider payment per booking (its id is unique)
    assert _verify(client, created["id"], created["payment"]["provider_order_id"],
                   payment_id=f"pay_{key}").status_code == 200
    _set(db, created["id"], status=status)
    with db.session_factory() as session, session.begin():
        session.add(JobEvent(job_id=created["id"], event_type="dispatch_ready", from_status="validated",
                             to_status="ready_for_dispatch", actor_type="system", created_at=started_at))
    return created["id"]


def _run(db: Database, now: Any, minutes: int = 15) -> dict[str, list[str]]:
    return no_partner.run(db, MockPaymentProvider(), minutes=minutes, now=now)


def test_an_unassigned_booking_is_cancelled_and_fully_refunded_after_15_minutes(on: TestClient,
                                                                              seeded_database: Database) -> None:
    job_id = _dispatching(on, seeded_database, "tm1b-np-key-1")
    assert _run(seeded_database, NOW + timedelta(minutes=14, seconds=59)) == {"cancelled": [], "skipped": [], "failed": []}
    assert _job(seeded_database, job_id).status == "ready_for_dispatch"
    assert _run(seeded_database, NOW + timedelta(minutes=15))["cancelled"] == [job_id]
    job = _job(seeded_database, job_id)
    assert (job.status, job.cancellation_reason, job.cancelled_by_type, job.cancellation_fee_minor) == (
        "cancelled", "no_partner_assigned", "system", 0)
    [payment] = _rows(seeded_database, Payment)
    assert (payment.status, payment.refunded_minor, payment.amount_minor) == ("refunded", ADVANCE, ADVANCE)
    [refund] = _rows(seeded_database, Refund)
    assert (refund.requested_by_type, refund.reason, refund.amount_minor, refund.status) == (
        "system", "cancellation", ADVANCE, "processed")
    assert _run(seeded_database, NOW + timedelta(hours=2)) == {"cancelled": [], "skipped": [], "failed": []}  # once
    assert len(_rows(seeded_database, Refund)) == 1


def test_an_offered_booking_is_cancelled_and_its_offer_withdrawn(on: TestClient, seeded_database: Database) -> None:
    job_id = _dispatching(on, seeded_database, "tm1b-np-key-2", status="offered")
    with seeded_database.session_factory() as session, session.begin():
        session.add(JobOffer(id="offer-np", job_id=job_id, worker_id="w-1001", offered_at=NOW,
                             expires_at=NOW + timedelta(minutes=5), status="pending", priority="normal"))
    assert _run(seeded_database, NOW + timedelta(minutes=16))["cancelled"] == [job_id]
    [offer] = _rows(seeded_database, JobOffer, id="offer-np")
    assert offer.status == "cancelled"


@pytest.mark.parametrize("status", ["accepted", "en_route", "requested", "payment_pending"])
def test_an_assigned_or_not_yet_dispatched_booking_is_left_alone(on: TestClient, seeded_database: Database,
                                                                 status: str) -> None:
    job_id = _dispatching(on, seeded_database, f"tm1b-np-key-{status}")
    _set(seeded_database, job_id, status=status,
         assigned_worker_id="w-1001" if status not in ("requested", "payment_pending") else None)
    assert _run(seeded_database, NOW + timedelta(hours=1))["cancelled"] == []
    assert _job(seeded_database, job_id).status == status
    assert _rows(seeded_database, Refund) == []


def test_a_booking_without_a_dispatch_start_is_never_cancelled(on: TestClient, seeded_database: Database) -> None:
    created = _paid_booking(on, key="tm1b-np-key-none")
    _set(seeded_database, created["id"], status="ready_for_dispatch")  # no `dispatch_ready` event
    assert _run(seeded_database, NOW + timedelta(days=1))["cancelled"] == []


def test_the_window_is_measured_from_the_first_dispatch_not_from_a_reopening(on: TestClient,
                                                                              seeded_database: Database) -> None:
    job_id = _dispatching(on, seeded_database, "tm1b-np-key-3")
    with seeded_database.session_factory() as session, session.begin():  # an offer expired: the job reopened later
        session.add(JobEvent(job_id=job_id, event_type="dispatch_reopened", from_status="offered",
                             to_status="ready_for_dispatch", actor_type="system", created_at=NOW + timedelta(minutes=12)))
    assert _run(seeded_database, NOW + timedelta(minutes=15))["cancelled"] == [job_id]


def _event(db: Database, job_id: str, kind: str, from_status: str, at: Any) -> None:
    with db.session_factory() as session, session.begin():
        session.add(JobEvent(job_id=job_id, event_type=kind, from_status=from_status, to_status="ready_for_dispatch",
                             actor_type="system", created_at=at))


def test_g2_a_redispatched_job_gets_a_fresh_window(on: TestClient, seeded_database: Database) -> None:
    """G2: an operator released an assignment at minute 10: the job is back in the queue with a fresh 15 minutes."""
    job_id = _dispatching(on, seeded_database, "tm1b-np-key-g2a")
    _event(seeded_database, job_id, "dispatch_reopened", "assigned", NOW + timedelta(minutes=10))
    assert _run(seeded_database, NOW + timedelta(minutes=24, seconds=59))["cancelled"] == []
    assert _job(seeded_database, job_id).status == "ready_for_dispatch"
    assert _run(seeded_database, NOW + timedelta(minutes=25))["cancelled"] == [job_id]


def test_g2_a_second_dispatch_ready_event_also_restarts_the_window(on: TestClient, seeded_database: Database) -> None:
    job_id = _dispatching(on, seeded_database, "tm1b-np-key-g2b")
    _event(seeded_database, job_id, "dispatch_ready", "validated", NOW + timedelta(minutes=5))
    assert _run(seeded_database, NOW + timedelta(minutes=19))["cancelled"] == []
    assert _run(seeded_database, NOW + timedelta(minutes=20))["cancelled"] == [job_id]


def test_g2_a_job_with_several_dispatch_starts_appears_once(on: TestClient, seeded_database: Database) -> None:
    job_id = _dispatching(on, seeded_database, "tm1b-np-key-g2c")
    for minute in (1, 2, 3):
        _event(seeded_database, job_id, "dispatch_ready", "validated", NOW + timedelta(minutes=minute))
        _event(seeded_database, job_id, "dispatch_reopened", "offered", NOW + timedelta(minutes=minute, seconds=30))
    with seeded_database.session_factory() as session:
        assert no_partner.due_job_ids(session, NOW + timedelta(hours=1), 15) == [job_id]  # DISTINCT
    assert _run(seeded_database, NOW + timedelta(hours=1))["cancelled"] == [job_id]
    assert len(_rows(seeded_database, Refund)) == 1


def _two_due_jobs_the_first_with_several_starts(client: TestClient, db: Database, tag: str) -> tuple[str, str]:
    """`first`: dispatch_ready at 0, 1, 2, 3 min and a released assignment re-dispatched at each +30 s (latest start
    3:30, due from 18:30); `second`: one dispatch start at 10:00 (due from 25:00). Both due an hour later."""
    first = _dispatching(client, db, f"tm1b-np-key-{tag}-1")
    for minute in (1, 2, 3):
        _event(db, first, "dispatch_ready", "validated", NOW + timedelta(minutes=minute))
        _event(db, first, "dispatch_reopened", "assigned", NOW + timedelta(minutes=minute, seconds=30))
    second = _dispatching(client, db, f"tm1b-np-key-{tag}-2", started_at=NOW + timedelta(minutes=10))
    return first, second


def test_g2_the_sql_itself_lists_each_due_job_once(on: TestClient, seeded_database: Database) -> None:
    """REVIEW_S1 A1(b): the query (not only the Python de-duplication after it) returns one row per job, so a job with
    seven dispatch starts cannot use up the limit: with limit 2 both due jobs are listed."""
    first, second = _two_due_jobs_the_first_with_several_starts(on, seeded_database, "g2e")
    later = NOW + timedelta(hours=1)
    with seeded_database.session_factory() as session:
        rows = [row[0] for row in session.execute(no_partner.due_query(later, 15, limit=10))]
        assert rows == [first, second]  # one row each, ordered by the latest start (3:30, then 10:00)
        assert [row[0] for row in session.execute(no_partner.due_query(later, 15, limit=2))] == [first, second]
        assert no_partner.due_job_ids(session, later, 15, limit=2) == [first, second]


def test_g2_one_run_with_limit_two_cancels_both_due_jobs(on: TestClient, seeded_database: Database) -> None:
    """The limit counts jobs, not dispatch starts: rows per start would fill a limit of 2 with the first job twice and
    leave the second for a later run (and with the default 100, a busy job could push others back the same way)."""
    first, second = _two_due_jobs_the_first_with_several_starts(on, seeded_database, "g2f")
    later = NOW + timedelta(hours=1)
    run = lambda: no_partner.run(seeded_database, MockPaymentProvider(), minutes=15, now=later, limit=2)  # noqa: E731
    assert run()["cancelled"] == [first, second]
    assert run() == {"cancelled": [], "skipped": [], "failed": []}
    assert len(_rows(seeded_database, Refund)) == 2


@pytest.mark.parametrize("status", ["ready_for_dispatch", "offered", "assigned"])
def test_g2_no_cancel_while_an_active_assignment_exists(on: TestClient, seeded_database: Database, status: str) -> None:
    """A worker on the job (direct assignment awaiting acceptance, or any status with a worker): never auto-cancelled."""
    job_id = _dispatching(on, seeded_database, f"tm1b-np-key-g2d-{status}")
    _set(seeded_database, job_id, status=status, assigned_worker_id="w-1001")
    assert _run(seeded_database, NOW + timedelta(hours=1))["cancelled"] == []
    assert _job(seeded_database, job_id).status == status
    assert _rows(seeded_database, Refund) == []


def test_the_window_is_configurable(on: TestClient, seeded_database: Database) -> None:
    job_id = _dispatching(on, seeded_database, "tm1b-np-key-4")
    assert _run(seeded_database, NOW + timedelta(minutes=29), minutes=30)["cancelled"] == []
    assert _run(seeded_database, NOW + timedelta(minutes=30), minutes=30)["cancelled"] == [job_id]


def test_one_job_failing_does_not_stop_the_others(on: TestClient, seeded_database: Database,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    first = _dispatching(on, seeded_database, "tm1b-np-key-5")
    second = _dispatching(on, seeded_database, "tm1b-np-key-6")
    real = no_partner.cancel_job

    def flaky(db: Any, job_id: str, **kwargs: Any) -> Any:
        if job_id == first:
            raise RuntimeError("provider exploded")
        return real(db, job_id, **kwargs)

    monkeypatch.setattr(no_partner, "cancel_job", flaky)
    result = _run(seeded_database, NOW + timedelta(minutes=20))
    assert result["failed"] == [first] and result["cancelled"] == [second]
    assert _job(seeded_database, first).status == "ready_for_dispatch"  # left for the next run, nothing half-done
    monkeypatch.undo()
    assert _run(seeded_database, NOW + timedelta(minutes=21))["cancelled"] == [first]


# --- the scheduler tasks ----------------------------------------------------------------------------------------------


def test_the_scheduler_has_the_payment_expiry_and_no_partner_tasks() -> None:
    tasks = {t.name: t for t in runner.TASKS}
    assert {"payment_expiry", "no_partner_cancel"} <= set(tasks)
    off_settings, on_settings = make_settings(), make_settings(instant_payments_enabled=True,
                                                               instant_pricing_enabled=True,
                                                               instant_cancellation_enabled=True)
    assert not tasks["payment_expiry"].enabled(off_settings) and not tasks["no_partner_cancel"].enabled(off_settings)
    assert tasks["payment_expiry"].enabled(on_settings) and tasks["no_partner_cancel"].enabled(on_settings)
    assert not tasks["no_partner_cancel"].enabled(make_settings(instant_payments_enabled=True,
                                                                instant_pricing_enabled=True))  # needs cancellation


def test_the_no_partner_task_runs_with_the_configured_window(on: TestClient, seeded_database: Database) -> None:
    job_id = _dispatching(on, seeded_database, "tm1b-np-key-7")
    settings = make_settings(instant_payments_enabled=True, instant_pricing_enabled=True,
                             instant_cancellation_enabled=True, instant_no_partner_cancel_minutes=10)
    code, report = runner._no_partner_cancel(seeded_database, settings, lambda: NOW + timedelta(minutes=10))
    assert code == 0 and report["cancelled"] == [job_id] and report["command"] == "no-partner-cancel"
