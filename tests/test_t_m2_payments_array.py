"""T-M2 (contract v0.6 E-42; handover v1.23 10F/10G): the booking response carries the job's `payments[]` array
(kinds advance, balance, extra; at booking it holds the advance), additive to the single `payment` object that earlier
clients read. `checkout` only while a payment awaits the customer. Builds on the Cycle 2 booking fixtures; mock
provider, no network."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database, real_sqlite_transactions
from app.payments.models import Payment
from tests.test_instant_batch_a import (  # noqa: F401 - fixtures and helpers of the Cycle 2 booking tests
    ADVANCE, CUSTOMER, JOBS, NOW, Clock, _book, _client, _customers, _rows, _verify, clock, off, on,
)

ITEM_FIELDS = {"id", "kind", "status", "amount_minor", "currency", "provider_order_id", "expires_at", "checkout"}


@pytest.fixture(autouse=True)
def _transactions(seeded_database: Database) -> None:
    real_sqlite_transactions(seeded_database.engine)


def _add(db: Database, job_id: str, pay_id: str, kind: str, sequence: int, status: str = "created") -> None:
    with db.session_factory() as session, session.begin():
        session.add(Payment(id=pay_id, job_id=job_id, kind=kind, sequence=sequence, provider="mock",
                            provider_order_id=f"order_{pay_id}", receipt=f"receipt-{pay_id}", amount_minor=100,
                            currency="INR", status=status, refunded_minor=0, expires_at=NOW + timedelta(hours=1),
                            created_at=NOW, updated_at=NOW,
                            **({"provider_payment_id": f"pp_{pay_id}", "captured_at": NOW} if status == "captured"
                               else {})))


def test_a_booking_answers_payments_with_the_advance_and_keeps_payment(on: TestClient,
                                                                        seeded_database: Database) -> None:
    created = _book(on)
    assert created.status_code == 201, created.text
    body = created.json()
    [advance] = body["payments"]
    assert set(advance) == ITEM_FIELDS
    [row] = _rows(seeded_database, Payment)
    assert (advance["id"], advance["kind"], advance["status"], advance["amount_minor"], advance["currency"]) == (
        row.id, "advance", "created", ADVANCE, "INR")
    assert advance["provider_order_id"] == row.provider_order_id and advance["expires_at"].endswith("+00:00")
    assert advance["checkout"] == {"key_id": body["payment"]["key_id"], "order_id": row.provider_order_id,
                                   "amount_minor": ADVANCE}
    # additive: the single `payment` object is unchanged and describes the same payment
    assert (body["payment"]["payment_id"], body["payment"]["kind"], body["payment"]["amount_minor"]) == (
        row.id, "advance", ADVANCE)
    replay = _book(on)
    assert replay.status_code == 200 and replay.json()["payments"] == body["payments"]


def test_a_paid_advance_has_no_checkout(on: TestClient) -> None:
    created = _book(on).json()
    assert _verify(on, created["id"], created["payment"]["provider_order_id"]).status_code == 200
    [advance] = _book(on).json()["payments"]  # the idempotent replay answers the job as it is now
    assert (advance["status"], advance["checkout"]) == ("captured", None)


def test_every_kind_is_listed_advance_then_balance_then_extras(on: TestClient, seeded_database: Database) -> None:
    created = _book(on).json()
    _add(seeded_database, created["id"], "pay-ext2", "extra", 2, status="captured")
    _add(seeded_database, created["id"], "pay-ext1", "extra", 1)
    _add(seeded_database, created["id"], "pay-bal", "balance", 1)
    payments = _book(on).json()["payments"]
    assert [(p["kind"], p["id"]) for p in payments] == [
        ("advance", created["payment"]["payment_id"]), ("balance", "pay-bal"), ("extra", "pay-ext1"),
        ("extra", "pay-ext2")]
    assert [p["checkout"] is None for p in payments] == [False, False, False, True]  # only awaiting ones


def test_a_job_without_a_payment_keeps_its_earlier_shape(seeded_database: Database) -> None:
    from app.customers.schemas import CustomerJobResponse
    from app.jobs.models import Job
    from app.payments.views import job_payments

    with seeded_database.session_factory() as session:
        job = session.get(Job, "job-1001")
        assert job is not None and job_payments(session, job) is None
        data = CustomerJobResponse.from_job(job).model_dump(mode="json")
        assert "payments" not in data and "payment" not in data  # omitted, exactly like `payment`
    assert job_payments(None, job) is None


def test_no_secret_or_provider_internals_are_exposed(on: TestClient) -> None:
    [advance] = _book(on).json()["payments"]
    assert set(advance) == ITEM_FIELDS and set(advance["checkout"]) == {"key_id", "order_id", "amount_minor"}
    text = str(advance)
    for word in ("signature", "secret", "receipt", "provider_payment_id", "refunded"):
        assert word not in text, word
