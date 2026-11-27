"""Instant Cycle 2 — the Owner's decisions on the remaining work (2026-11-11):

- unpaid bookings expire after INSTANT_PAYMENT_EXPIRY_MINUTES (default 15):
  frozen `payments.expires_at`, checkout withdrawn after it, and the
  `expire-unpaid` run cancels them (system, `payment_expired`, no fee) after
  asking the provider whether they were paid after all;
- dispatch needs a CONFIRMED capture: a valid checkout signature is checked
  with the provider (`capture_pending` / `failed` / captured) and no job with
  an unconfirmed payment can move towards a worker;
- cancellation fee zero and full refund; no automatic no-show charge/refund.
SQLite (create_all); mock provider and fakes only — no network, no credentials."""

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.cancellations import policy
from app.core.errors import ApiError
from app.db.session import Database, real_sqlite_transactions
from app.jobs.enums import JobStatus
from app.jobs.events import SYSTEM
from app.jobs.models import Job
from app.jobs.transitions import PAYMENT_GATED, compare_and_set
from app.payments import expiry, ops
from app.payments.models import Payment, PaymentAttempt, Refund
from app.payments.provider import MockPaymentProvider, PaymentProviderError, ProviderPayment
from tests.conftest import make_settings
from tests.test_instant_batch_a import (  # noqa: F401 - fixtures
    ADVANCE, ALL_ON, CUSTOMER, JOBS, NOW, OPS, TOTAL, Clock, _book, _captured_event, _client, _customers, _events, _job,
    _rows, _verify, _webhook, clock,
)

EXPIRY = timedelta(minutes=15)


class StubProvider(MockPaymentProvider):
    """The mock, with a scripted provider record of payments."""

    def __init__(self, status: str = "captured", order_payments: list[ProviderPayment] | None = None,
                 down: bool = False, amount: int | None = None) -> None:
        self.status, self._order_payments, self.down, self.amount = status, order_payments or [], down, amount

    def fetch_payment(self, payment_id: str) -> ProviderPayment:
        if self.down:
            raise PaymentProviderError("unreachable")
        return ProviderPayment(id=payment_id, status=self.status, amount_minor=self.amount,
                               currency="INR" if self.amount is not None else None)

    def order_payments(self, order_id: str) -> list[ProviderPayment]:
        if self.down:
            raise PaymentProviderError("unreachable")
        return self._order_payments


@pytest.fixture(autouse=True)
def _real_transactions(seeded_database: Database) -> None:
    real_sqlite_transactions(seeded_database.engine)  # F3: reservations are undone with a refused request


@pytest.fixture
def on(seeded_database: Database, clock: Clock) -> Iterator[TestClient]:  # noqa: F811
    yield from _client(seeded_database, clock, **ALL_ON)


def _use(client: TestClient, provider: MockPaymentProvider) -> None:
    client.app.state.payment_provider = provider  # type: ignore[attr-defined]


def _payment(db: Database, job_id: str) -> Payment:
    [payment] = _rows(db, Payment, job_id=job_id)
    return payment


def _attempts(db: Database, payment_id: str) -> list[tuple[str, str]]:
    return [(a.source, a.outcome) for a in sorted(_rows(db, PaymentAttempt, payment_id=payment_id),
                                                  key=lambda a: a.id)]


def _expire(db: Database, clock: Clock, provider: MockPaymentProvider | None = None,  # noqa: F811
            batch: int = 50) -> tuple[int, dict[str, Any]]:
    return ops.run_expire_unpaid(db, provider or MockPaymentProvider(), batch=batch, max_minutes=5, clock=clock)


# --- Expiry: setting, frozen deadline, checkout --------------------------------------------------------


def test_expiry_defaults_to_15_minutes_and_is_bounded() -> None:
    assert make_settings().instant_payment_expiry_minutes == 15
    for bad in (0, 1441):
        with pytest.raises(ValidationError):
            make_settings(instant_payment_expiry_minutes=bad)


def test_the_order_expiry_is_frozen_and_offered_with_the_checkout(on: TestClient, seeded_database: Database,
                                                                   clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    assert created["payment"]["expires_at"] == (NOW + EXPIRY).isoformat()
    view = on.get(f"{JOBS}/{created['id']}/payment", headers=CUSTOMER).json()
    assert view["checkout"]["expires_at"] == created["payment"]["expires_at"]
    clock.now = NOW + EXPIRY  # at the deadline: no more checkout
    view = on.get(f"{JOBS}/{created['id']}/payment", headers=CUSTOMER).json()
    assert view["checkout"] is None and view["payment"]["status"] == "created"


def test_the_expiry_is_configurable(seeded_database: Database, clock: Clock) -> None:  # noqa: F811
    for client in _client(seeded_database, clock, instant_payment_expiry_minutes=30, **ALL_ON):
        created = _book(client).json()
    payment = _payment(seeded_database, created["id"])
    assert payment.expires_at.replace(tzinfo=NOW.tzinfo) == NOW + timedelta(minutes=30)


# --- Expiry run -----------------------------------------------------------------------------------------


def test_nothing_expires_before_the_deadline(on: TestClient, seeded_database: Database,
                                             clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    clock.now = NOW + EXPIRY - timedelta(seconds=1)
    code, report = _expire(seeded_database, clock)
    assert (code, report["status"], report["expired"]) == (ops.EXIT_OK, "ok", [])
    assert _job(seeded_database, created["id"]).status == "payment_pending"


def test_an_expired_unpaid_booking_is_cancelled_by_the_system(on: TestClient, seeded_database: Database,
                                                              clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    payment_id = created["payment"]["payment_id"]
    clock.now = NOW + EXPIRY
    code, report = _expire(seeded_database, clock)
    assert (code, report["expired"], report["more_due"]) == (ops.EXIT_OK, [payment_id], False)
    job = _job(seeded_database, created["id"])
    assert (job.status, job.cancellation_reason, job.cancelled_by_type, job.cancellation_fee_minor) == (
        "cancelled", "payment_expired", "system", 0)
    assert _payment(seeded_database, created["id"]).status == "cancelled"
    assert _events(seeded_database, created["id"]) == ["payment_pending", "cancelled"]
    assert _rows(seeded_database, Refund) == []  # nothing was paid
    detail = on.get(f"{JOBS}/{created['id']}", headers=CUSTOMER).json()
    assert detail["cancellation"]["reason"] == "payment_expired"
    assert detail["cancellation"]["cancelled_by"] == "system"
    # A second run finds nothing more to do.
    assert _expire(seeded_database, clock)[1]["expired"] == []


def test_a_capture_after_expiry_is_refunded_in_full(on: TestClient, seeded_database: Database,
                                                     clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    clock.now = NOW + EXPIRY
    _expire(seeded_database, clock)
    response = _verify(on, created["id"], created["payment"]["provider_order_id"])
    assert response.status_code == 200 and response.json()["outcome"] == "late_capture"
    [refund] = _rows(seeded_database, Refund)
    assert (refund.amount_minor, refund.reason) == (ADVANCE, "late_capture")
    assert _job(seeded_database, created["id"]).status == "cancelled"


def test_a_confirmation_before_the_run_is_honoured(on: TestClient, seeded_database: Database,
                                                   clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    clock.now = NOW + EXPIRY + timedelta(minutes=1)  # past the deadline, the run hasn't happened yet
    assert _verify(on, created["id"], created["payment"]["provider_order_id"]).json()["outcome"] == "captured"
    assert _expire(seeded_database, clock)[1]["expired"] == []
    assert _job(seeded_database, created["id"]).status == "requested"


def test_the_run_confirms_an_order_the_provider_reports_paid(on: TestClient, seeded_database: Database,
                                                             clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    clock.now = NOW + EXPIRY
    paid = StubProvider(order_payments=[ProviderPayment(id="pay_late_hook", status="captured",
                                                        order_id=created["payment"]["provider_order_id"],
                                                        amount_minor=ADVANCE, currency="INR")])
    code, report = _expire(seeded_database, clock, paid)
    assert (code, report["captured"], report["expired"]) == (ops.EXIT_OK, [created["payment"]["payment_id"]], [])
    assert _job(seeded_database, created["id"]).status == "requested"
    assert _attempts(seeded_database, created["payment"]["payment_id"]) == [("reconciliation", "captured")]


def test_an_unreachable_provider_leaves_the_booking_for_the_next_run(on: TestClient, seeded_database: Database,
                                                                    clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    clock.now = NOW + EXPIRY
    code, report = _expire(seeded_database, clock, StubProvider(down=True))
    assert (code, report["status"], report["provider_unavailable"]) == (
        ops.EXIT_PROBLEMS, "problems", [created["payment"]["payment_id"]])
    assert _job(seeded_database, created["id"]).status == "payment_pending"


def test_runs_never_overlap_and_batches_are_bounded(on: TestClient, seeded_database: Database,
                                                    clock: Clock) -> None:  # noqa: F811
    from app.maintenance.lock import acquire, release

    ids = {_book(on, key=key).json()["payment"]["payment_id"] for key in ("expiry-0001", "expiry-0002")}
    clock.now = NOW + EXPIRY
    assert acquire(seeded_database.engine, ops.EXPIRE_LOCK, "someone-else", now=clock.now, ttl=timedelta(minutes=5))
    code, report = _expire(seeded_database, clock)
    assert (code, report["status"]) == (ops.EXIT_LOCKED, "skipped_locked")
    release(seeded_database.engine, ops.EXPIRE_LOCK, "someone-else")
    code, report = _expire(seeded_database, clock, batch=1)
    assert len(report["expired"]) == 1 and report["more_due"] is True  # same deadline: either goes first
    rest = _expire(seeded_database, clock)[1]["expired"]
    assert set(report["expired"]) | set(rest) == ids


def test_the_command_does_nothing_while_payments_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.core.config.get_settings", lambda: make_settings())
    assert ops.main(["expire-unpaid"]) == ops.EXIT_DISABLED


def test_only_expired_payment_pending_bookings_are_due(on: TestClient, seeded_database: Database,
                                                       clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    clock.now = NOW + EXPIRY
    with seeded_database.session_factory() as session:
        assert expiry.due(session, clock.now, 10) == [created["payment"]["payment_id"]]
        assert expiry.due(session, NOW, 10) == []


# --- Confirmed capture --------------------------------------------------------------------------------


def test_a_signature_alone_does_not_move_the_booking(on: TestClient, seeded_database: Database) -> None:
    _use(on, StubProvider(status="authorized"))
    created = _book(on).json()
    order_id, payment_id = created["payment"]["provider_order_id"], created["payment"]["payment_id"]
    response = _verify(on, created["id"], order_id, "pay_auth_1")
    assert response.status_code == 200
    assert response.json()["outcome"] == "capture_pending"
    assert response.json()["booking"]["stage"]["code"] == "awaiting_payment"
    assert _payment(seeded_database, created["id"]).status == "created"
    # The provider's signed webhook confirms the capture.
    assert _webhook(on, _captured_event(order_id, "pay_auth_1")).json() == {"status": "processed"}
    assert _job(seeded_database, created["id"]).status == "requested"
    assert _attempts(seeded_database, payment_id) == [("client", "capture_pending"), ("webhook", "captured")]


def test_a_failed_payment_is_reported_and_the_booking_waits(on: TestClient, seeded_database: Database) -> None:
    _use(on, StubProvider(status="failed"))
    created = _book(on).json()
    response = _verify(on, created["id"], created["payment"]["provider_order_id"], "pay_fail_1")
    assert response.json()["outcome"] == "failed"
    assert _job(seeded_database, created["id"]).status == "payment_pending"
    view = on.get(f"{JOBS}/{created['id']}/payment", headers=CUSTOMER).json()
    assert view["checkout"] is not None  # the customer can try again


def test_the_mock_reports_marked_ids_as_not_captured(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    order_id = created["payment"]["provider_order_id"]
    assert _verify(on, created["id"], order_id, "pay_authorized_1").json()["outcome"] == "capture_pending"
    assert _verify(on, created["id"], order_id, "pay_failed_1").json()["outcome"] == "failed"
    assert _verify(on, created["id"], order_id, "pay_ok_1").json()["outcome"] == "captured"


def test_the_provider_amount_must_match(on: TestClient, seeded_database: Database) -> None:
    _use(on, StubProvider(amount=ADVANCE - 1))
    created = _book(on).json()
    response = _verify(on, created["id"], created["payment"]["provider_order_id"])
    assert response.json()["outcome"] == "amount_mismatch"
    assert _job(seeded_database, created["id"]).status == "payment_pending"


def test_an_unreachable_provider_is_503_and_writes_nothing(on: TestClient, seeded_database: Database) -> None:
    _use(on, StubProvider(down=True))
    created = _book(on).json()
    response = _verify(on, created["id"], created["payment"]["provider_order_id"])
    assert response.status_code == 503
    assert _attempts(seeded_database, created["payment"]["payment_id"]) == []


def test_a_replay_after_capture_needs_no_provider_call(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    order_id = created["payment"]["provider_order_id"]
    assert _verify(on, created["id"], order_id).json()["outcome"] == "captured"
    _use(on, StubProvider(down=True))
    assert _verify(on, created["id"], order_id).json()["outcome"] == "duplicate"


@pytest.mark.parametrize("target", sorted(PAYMENT_GATED, key=lambda s: s.value))
def test_no_job_moves_towards_a_worker_without_a_confirmed_capture(on: TestClient, seeded_database: Database,
                                                                   target: JobStatus) -> None:
    created = _book(on).json()
    with seeded_database.session_factory() as session:
        job = session.get(Job, created["id"])
        assert job is not None
        with pytest.raises(ApiError) as refused:
            compare_and_set(session, job, expected=JobStatus.PAYMENT_PENDING, target=target, now=NOW, actor=SYSTEM)
    assert refused.value.details == {"reason": "payment_not_captured", "payment_status": "created"}
    assert _job(seeded_database, created["id"]).status == "payment_pending"


# --- Fee zero / full refund / no-show -------------------------------------------------------------------


def test_a_late_customer_cancellation_is_free_and_refunded_in_full(on: TestClient, seeded_database: Database,
                                                                   clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    _verify(on, created["id"], created["payment"]["provider_order_id"])
    clock.now = NOW + timedelta(hours=21)  # inside the 2 h window before the 10:00 IST visit
    terms = on.get(f"{JOBS}/{created['id']}/cancellation", headers=CUSTOMER).json()
    assert (terms["late"], terms["fee_active"], terms["fee_minor"], terms["refund_minor"]) == (True, False, 0, ADVANCE)
    assert on.post(f"{JOBS}/{created['id']}/cancel", headers=CUSTOMER, json={"reason": "other"}).status_code == 200
    [refund] = _rows(seeded_database, Refund)
    assert (refund.amount_minor, refund.reason) == (ADVANCE, "cancellation")
    assert policy.FEE_ACTIVE is False and policy.fee_minor(True, ADVANCE) == 0


def test_no_show_never_refunds_or_charges_automatically(on: TestClient, seeded_database: Database) -> None:
    from tests.test_instant_batch_a import _set

    created = _book(on).json()
    _verify(on, created["id"], created["payment"]["provider_order_id"])
    _set(seeded_database, created["id"], status="en_route")
    assert on.post(f"/api/v1/dev/operations/jobs/{created['id']}/no-show", headers=OPS).status_code == 200
    assert _rows(seeded_database, Refund) == []
    assert _payment(seeded_database, created["id"]).status == "captured"
