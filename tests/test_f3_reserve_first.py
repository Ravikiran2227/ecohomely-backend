"""F3 (handover 10F): the key is reserved FIRST and the payment provider is called only afterwards.

Unit tests (any engine) prove the order of events: when the provider is called, the reservation already exists in the
same transaction, and a refusal or provider failure leaves nothing behind. Concurrency tests (PostgreSQL only, real
parallel transactions) prove the provider is called exactly once for the advance (booking), a refund and the balance."""

import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app.db.models  # noqa: F401
from app.customers.booking_schemas import CustomerBookingDetail
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.core.errors import ApiError, ErrorCode
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.dev.seed import seed
from app.idempotency import service as idem
from app.idempotency.models import IdempotencyRecord
from app.jobs.models import Job
from app.main import create_app
from app.payments import service as payments
from app.payments.models import Payment, PaymentKind, Refund
from app.payments.provider import MockPaymentProvider, PaymentProviderError
from tests.conftest import bearer, make_settings
from tests.disposable_db import disposable_postgres_url
from tests.test_instant_batch_a import ADVANCE, BALANCE, JOBS, OPS, PACKAGE, _book, _verify

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
API = "/api/v1"
ALL_ON = {"instant_pricing_enabled": True, "instant_payments_enabled": True, "instant_cancellation_enabled": True,
          "bathroom_cleaning_customer_enabled": True}
CUSTOMER = bearer("dev-customer-account:cust-1001")
PG_URL = disposable_postgres_url()
needs_pg = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")


# --- idempotency service: reserve first ------------------------------------------------------------------------------


@pytest.fixture
def sqlite_db(tmp_path: Any) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'f3.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    yield db
    db.dispose()


def test_the_key_is_reserved_before_the_work_runs(sqlite_db: Database) -> None:
    seen: list[int] = []

    with sqlite_db.session_factory() as session, session.begin():
        def produce() -> tuple[int, Any]:
            # `produce` is where a payment provider would be called: the reservation must already exist.
            row = session.scalar(select(IdempotencyRecord).where(IdempotencyRecord.key == "k-1"))
            seen.append(-1 if row is None else row.status_code)
            return 201, {"ok": True}

        assert idem.run_once(session, scope="s", actor="a", key="k-1", body={"x": 1}, now=NOW, produce=produce) == (
            201, {"ok": True}, False)
    assert seen == [idem.PENDING]  # reserved (status 0) while `produce` ran
    with sqlite_db.session_factory() as session:
        record = session.scalar(select(IdempotencyRecord))
        assert (record.status_code, record.response) == (201, {"ok": True})  # then completed


def test_a_replay_does_not_run_the_work_again_and_a_different_body_is_refused(sqlite_db: Database) -> None:
    calls: list[int] = []

    def produce() -> tuple[int, Any]:
        calls.append(1)
        return 201, {"n": len(calls)}

    with sqlite_db.session_factory() as session, session.begin():
        first = idem.run_once(session, scope="s", actor="a", key="k-2", body={"x": 1}, now=NOW, produce=produce)
    with sqlite_db.session_factory() as session, session.begin():
        again = idem.run_once(session, scope="s", actor="a", key="k-2", body={"x": 1}, now=NOW, produce=produce)
        assert again == (201, {"n": 1}, True) and first == (201, {"n": 1}, False) and calls == [1]
        with pytest.raises(ApiError) as error:
            idem.run_once(session, scope="s", actor="a", key="k-2", body={"x": 2}, now=NOW, produce=produce)
        assert error.value.details == {"reason": "idempotency_key_reused"}


def test_a_failed_work_leaves_no_reservation(sqlite_db: Database) -> None:
    def refuses() -> tuple[int, Any]:
        raise ApiError(ErrorCode.UNAVAILABLE, "provider down")

    with sqlite_db.session_factory() as session:
        with pytest.raises(ApiError):
            idem.run_once(session, scope="s", actor="a", key="k-3", body={}, now=NOW, produce=refuses)
        session.rollback()  # what the request does with a refusal
    with sqlite_db.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 0
        assert idem.run_once(session, scope="s", actor="a", key="k-3", body={}, now=NOW,
                             produce=lambda: (200, {})) == (200, {}, False)  # the same key runs again


# --- payments: the row is reserved before the provider is called -----------------------------------------------------


class SpyProvider(MockPaymentProvider):
    """Records, at the moment the provider is called, what the same transaction already holds."""

    def __init__(self, db_session: Any, fail: bool = False) -> None:
        super().__init__()
        self.session, self.fail, self.snapshots = db_session, fail, []

    def create_order(self, amount_minor: int, currency: str, receipt: str, notes: Any = None) -> Any:
        rows = list(self.session.scalars(select(Payment)))
        self.snapshots.append([(p.kind, p.provider_order_id.startswith(payments.RESERVED)) for p in rows])
        if self.fail:
            raise PaymentProviderError("down")
        return super().create_order(amount_minor, currency, receipt, notes)


@pytest.fixture
def booked(tmp_path: Any) -> Iterator[tuple[Database, str]]:
    db = Database(f"sqlite:///{tmp_path / 'f3pay.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        seed(session, now=NOW)
        session.add(Job(id="job-f3", customer_id="cust-1001", customer_name="C", service_category="x",
                        package_name="p", address="a", area="a", latitude=1.0, longitude=1.0, scheduled_at=NOW,
                        estimated_duration_minutes=60, priority="normal", status="payment_pending", created_at=NOW,
                        updated_at=NOW, price_book_version="v", price_status="provisional", subtotal_minor=100_000,
                        gst_rate_bps=1800, gst_minor=18_000, total_minor=118_000, advance_minor=59_000,
                        balance_minor=59_000, price_currency="INR"))
    yield db, "job-f3"
    db.dispose()


def test_the_payment_row_exists_when_the_provider_is_called(booked: tuple[Database, str]) -> None:
    db, job_id = booked
    with db.session_factory() as session, session.begin():
        spy = SpyProvider(session)
        job = session.get(Job, job_id)
        payment = payments.open_advance_payment(session, job, spy, NOW, 15)
        assert spy.snapshots == [[("advance", True)]]  # reserved, order id not yet known, when the provider ran
        assert (payment.kind, payment.amount_minor, payment.provider_order_id.startswith("order_mock_")) == (
            "advance", 59_000, True)
        again = payments.open_advance_payment(session, job, spy, NOW, 15)  # a replay: no second provider call
        assert again.id == payment.id and len(spy.snapshots) == 1


def test_a_provider_failure_is_a_503_and_the_reservation_is_undone(booked: tuple[Database, str]) -> None:
    db, job_id = booked
    with db.session_factory() as session:
        spy = SpyProvider(session, fail=True)
        with pytest.raises(ApiError) as error:
            payments.open_advance_payment(session, session.get(Job, job_id), spy, NOW, 15)
        assert error.value.code is ErrorCode.UNAVAILABLE
        session.rollback()
    with db.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Payment)) == 0


def test_the_balance_needs_the_captured_advance_and_is_once_per_job(booked: tuple[Database, str]) -> None:
    db, job_id = booked
    with db.session_factory() as session, session.begin():
        job = session.get(Job, job_id)
        provider = MockPaymentProvider()
        with pytest.raises(ApiError) as error:
            payments.open_balance_payment(session, job, provider, NOW, 15)
        assert error.value.details == {"reason": "advance_not_captured"}
        advance = payments.open_advance_payment(session, job, provider, NOW, 15)
        advance.status, advance.provider_payment_id, advance.captured_at = "captured", "pay_x", NOW
        balance = payments.open_balance_payment(session, job, provider, NOW, 15)
        assert (balance.kind, balance.sequence, balance.amount_minor) == ("balance", 1, 59_000)
        assert payments.open_balance_payment(session, job, provider, NOW, 15).id == balance.id
        assert len(balance.receipt) <= 40 and balance.receipt != advance.receipt


def test_the_booking_detail_lists_the_advance_and_the_balance(booked: tuple[Database, str]) -> None:
    db, job_id = booked
    with db.session_factory() as session, session.begin():
        job = session.get(Job, job_id)
        provider = MockPaymentProvider()
        advance = payments.open_advance_payment(session, job, provider, NOW, 15)
        advance.status, advance.provider_payment_id, advance.captured_at = "captured", "pay_x", NOW
        payments.open_balance_payment(session, job, provider, NOW, 15)
        detail = CustomerBookingDetail.from_job(job, NOW).model_dump()
        assert [p["kind"] for p in detail["payments"]] == ["advance", "balance"]


# --- concurrency on real PostgreSQL ----------------------------------------------------------------------------------


class Counter:
    def __init__(self) -> None:
        self.orders = 0
        self.refunds = 0
        self.lock = threading.Lock()


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Counter:
    counter = Counter()
    real_order, real_refund = MockPaymentProvider.create_order, MockPaymentProvider.create_refund

    def slow_order(self: Any, *args: Any, **kwargs: Any) -> Any:
        with counter.lock:
            counter.orders += 1
        time.sleep(0.6)  # keep the window open: a second request would get in here without the reservation
        return real_order(self, *args, **kwargs)

    def slow_refund(self: Any, *args: Any, **kwargs: Any) -> Any:
        with counter.lock:
            counter.refunds += 1
        time.sleep(0.6)
        return real_refund(self, *args, **kwargs)

    monkeypatch.setattr(MockPaymentProvider, "create_order", slow_order)
    monkeypatch.setattr(MockPaymentProvider, "create_refund", slow_refund)
    return counter


@pytest.fixture
def pg() -> Iterator[Database]:
    assert PG_URL
    db = Database(PG_URL)
    Base.metadata.drop_all(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        seed(session, now=NOW)
    yield db
    Base.metadata.drop_all(db.engine)
    db.dispose()


def _app(db: Database) -> Any:
    app = create_app(make_settings(**ALL_ON), database=db, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: NOW
    return app


def _parallel(*calls: Any) -> list[Any]:
    barrier = threading.Barrier(len(calls))

    def go(call: Any) -> Any:
        barrier.wait()
        return call()

    with ThreadPoolExecutor(len(calls)) as pool:
        return [f.result() for f in [pool.submit(go, c) for c in calls]]


@needs_pg
def test_concurrent_bookings_with_one_key_call_the_provider_once(pg: Database, counted: Counter) -> None:
    app = _app(pg)
    clients = [TestClient(app, raise_server_exceptions=False) for _ in range(2)]
    results = _parallel(*[lambda c=c: _book(c, PACKAGE, key="f3-advance-key-1") for c in clients])
    assert sorted(r.status_code for r in results) == [200, 201], [r.text for r in results]
    assert results[0].json()["id"] == results[1].json()["id"]
    assert counted.orders == 1  # ONE provider order for the advance
    with pg.session_factory() as session:
        payments_rows = list(session.scalars(select(Payment)))
        assert [(p.kind, p.amount_minor) for p in payments_rows] == [("advance", ADVANCE)]
        assert session.scalar(select(func.count()).select_from(Job).where(Job.idempotency_key == "f3-advance-key-1")) == 1


@needs_pg
def test_concurrent_balance_orders_call_the_provider_once(pg: Database, counted: Counter) -> None:
    app = _app(pg)
    with TestClient(app, raise_server_exceptions=False) as client:
        created = _book(client, PACKAGE, key="f3-balance-key-1").json()
        assert _verify(client, created["id"], created["payment"]["provider_order_id"], "pay_f3_bal").status_code == 200
    counted.orders = 0

    def open_balance() -> str:
        with pg.session_factory() as session, session.begin():
            job = session.get(Job, created["id"])
            return payments.open_balance_payment(session, job, MockPaymentProvider(), NOW, 15).id

    ids = _parallel(open_balance, open_balance)
    assert ids[0] == ids[1] and counted.orders == 1  # ONE provider order for the balance
    with pg.session_factory() as session:
        rows = {(p.kind, p.sequence): p.amount_minor for p in session.scalars(select(Payment))}
        assert rows == {("advance", 1): ADVANCE, ("balance", 1): BALANCE}


def _paid(pg: Database, client: TestClient, key: str) -> dict[str, Any]:
    created = _book(client, PACKAGE, key=key).json()
    assert _verify(client, created["id"], created["payment"]["provider_order_id"], f"pay_{key}").status_code == 200
    return created


@needs_pg
def test_concurrent_refunds_with_one_key_call_the_provider_once(pg: Database, counted: Counter) -> None:
    app = _app(pg)
    with TestClient(app, raise_server_exceptions=False) as client:
        created = _paid(pg, client, "f3-refund-key-1")
        with pg.session_factory() as session:
            payment_id = session.scalar(select(Payment.id))
    counted.refunds = 0
    clients = [TestClient(app, raise_server_exceptions=False) for _ in range(2)]

    def refund(c: TestClient) -> Any:
        return c.post(f"{API}/dev/operations/payments/{payment_id}/refunds",
                      headers={**OPS, "Idempotency-Key": "f3-refund-idem-1"},
                      json={"amount_minor": 10_000, "reason": "goodwill"})

    results = _parallel(*[lambda c=c: refund(c) for c in clients])
    assert sorted(r.status_code for r in results) == [200, 201] or all(r.status_code in (200, 201) for r in results), \
        [r.text for r in results]
    assert results[0].json()["id"] == results[1].json()["id"]
    assert counted.refunds == 1  # ONE provider refund
    with pg.session_factory() as session:
        assert [r.amount_minor for r in session.scalars(select(Refund))] == [10_000]
        assert session.scalar(select(Payment.refunded_minor)) == 10_000 and created["id"]


@needs_pg
def test_concurrent_refunds_cannot_exceed_the_payment(pg: Database, counted: Counter) -> None:
    app = _app(pg)
    with TestClient(app, raise_server_exceptions=False) as client:
        _paid(pg, client, "f3-refund-key-2")
        with pg.session_factory() as session:
            payment_id = session.scalar(select(Payment.id))
    counted.refunds = 0
    clients = [TestClient(app, raise_server_exceptions=False) for _ in range(2)]

    def refund(c: TestClient, n: int) -> Any:
        return c.post(f"{API}/dev/operations/payments/{payment_id}/refunds",
                      headers={**OPS, "Idempotency-Key": f"f3-refund-idem-{n}"},
                      json={"amount_minor": ADVANCE - 1_000, "reason": "goodwill"})

    results = _parallel(*[lambda c=c, n=n: refund(c, n) for n, c in enumerate(clients, start=2)])
    assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
    assert counted.refunds == 1  # the loser never reached the provider
    with pg.session_factory() as session:
        assert session.scalar(select(Payment.refunded_minor)) == ADVANCE - 1_000
        assert session.scalar(select(func.count()).select_from(Refund)) == 1
