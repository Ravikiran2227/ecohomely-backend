"""Journey support (T-M3 tests; the seed of the T-I API journey harness): an app with the MVP rules on (gates enforced, payments,
pricing, cancellation, extra work), the mock payment provider, staff and dev tokens over one database, a movable test clock.
Synthetic data; no network."""

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.customers.models import Customer
from app.db.session import Database
from app.jobs.models import Job
from app.payments.models import Payment
from app.payments.provider import mock_payment_signature
from tests.conftest import VENDOR, bearer
from tests.gates_support import API, NOW, gates_app, seed_staff
from tests.test_instant_batch_a import ADVANCE, BALANCE, PACKAGE, TOTAL  # noqa: F401 - the booking fixtures and amounts

CUSTOMER = bearer("dev-customer-account:cust-1001")
OTHER_CUSTOMER = bearer("dev-customer-account:cust-2001")
PARTNER = VENDOR  # the seeded dev worker w-1001
PARTNER_ID = "w-1001"
OPS = bearer("dev-operations:ops-1")
JOBS = f"{API}/customer/jobs"
MVP_FLAGS: dict[str, Any] = {
    "bathroom_cleaning_customer_enabled": True, "instant_pricing_enabled": True, "instant_payments_enabled": True,
    "instant_cancellation_enabled": True, "instant_extra_work_enabled": True, "instant_operations_alerts_enabled": True,
    "kyc_storage_provider": "none", "kyc_local_dir": None, "kyc_retention_days": None,
}


def prepare(db: Database) -> None:
    """Staff, the area table, a second customer."""
    seed_staff(db)
    with db.session_factory() as session, session.begin():
        if session.get(Customer, "cust-2001") is None:
            session.add(Customer(id="cust-2001", name="Second Customer", active=True))


def mvp_app(db: Database, tmp_path: Path, clock: list[datetime], **settings: Any) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=lambda: clock[0], **{**MVP_FLAGS, **settings})


def book_and_pay(client: TestClient, key: str = "journey-0001", customer: dict[str, str] = CUSTOMER) -> dict[str, Any]:
    """Books the bathroom package and pays the advance (mock checkout): the job is `requested`."""
    created = client.post(JOBS, headers={**customer, "Idempotency-Key": key}, json=PACKAGE)
    assert created.status_code == 201, created.text
    body = created.json()
    order = body["payment"]["provider_order_id"]
    paid = client.post(f"{JOBS}/{body['id']}/payment/verify", headers=customer, json={
        "provider_order_id": order, "provider_payment_id": f"pay_{key}",
        "signature": mock_payment_signature(order, f"pay_{key}")})
    assert paid.status_code == 200 and paid.json()["outcome"] == "captured", paid.text
    return body


def stage(db: Database, job_id: str, status: str, worker_id: str | None = PARTNER_ID, **columns: Any) -> None:
    """Puts a booked job straight into a later stage (the dispatch steps are proven elsewhere)."""
    with db.session_factory() as session, session.begin():
        job = session.get(Job, job_id)
        assert job is not None
        job.status = status
        job.assigned_worker_id = worker_id
        for name, value in columns.items():
            setattr(job, name, value)


def payments_of(db: Database, job_id: str) -> list[Payment]:
    with db.session_factory() as session:
        rows = list(session.scalars(select(Payment).where(Payment.job_id == job_id)
                                    .order_by(Payment.kind, Payment.sequence)))
        session.expunge_all()
        return rows


def pay(client: TestClient, job_id: str, order_id: str, customer: dict[str, str] = CUSTOMER,
        payment_id: str | None = None) -> Any:
    payment_id = payment_id or f"pay_{order_id[-8:]}"
    return client.post(f"{JOBS}/{job_id}/payment/verify", headers=customer, json={
        "provider_order_id": order_id, "provider_payment_id": payment_id,
        "signature": mock_payment_signature(order_id, payment_id)})


__all__ = ["ADVANCE", "BALANCE", "TOTAL", "NOW", "API", "CUSTOMER", "OTHER_CUSTOMER", "PARTNER", "PARTNER_ID", "OPS"]
