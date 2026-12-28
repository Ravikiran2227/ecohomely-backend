"""Tips and withdrawals. SQLite; mock payments; a throwaway key."""

from collections.abc import Iterator

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.db.session import Database
from app.payments.provider import mock_payment_signature
from app.wallet.router import balance
from tests.test_instant_cycle3 import (API, CUSTOMER, JOB, WORKER, Clock, _client, _reason, _set,
                                       _setup)  # noqa: F401  (_setup is autouse)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def on(seeded_database: Database, clock: Clock) -> Iterator[TestClient]:
    yield from _client(seeded_database, clock, instant_wallet_enabled=True, instant_payments_enabled=True, instant_pricing_enabled=True,
                       wallet_bank_key=Fernet.generate_key().decode(), payout_hold_hours=0, payout_minimum_minor=1000)


def test_tip_reaches_the_partner_and_can_be_withdrawn(on: TestClient, seeded_database: Database) -> None:
    _set(seeded_database, customer_id="cust-1001", assigned_worker_id="w-1001", status="completed")
    tip = on.post(f"{API}/customer/jobs/{JOB}/tip", headers=CUSTOMER, json={"amount_minor": 5000})
    assert tip.status_code == 200, tip.text
    order = tip.json()["checkout"]["order_id"]
    verify = {"order_id": order, "payment_id": "pay_tip_1", "signature": mock_payment_signature(order, "pay_tip_1")}
    assert on.post(f"{API}/customer/jobs/{JOB}/tip/verify", headers=CUSTOMER, json=verify).json()["status"] == "captured"
    early = on.post(f"{API}/worker/withdrawals", headers=WORKER, json={"amount_minor": 5000})
    assert _reason(early) == "no_bank_account"
    saved = on.put(f"{API}/worker/bank-account", headers=WORKER,
                   json={"holder_name": "Test Partner", "account_number": "000011112222", "ifsc": "TEST0000001"})
    assert saved.json()["account_last4"] == "2222" and "000011112222" not in saved.text
    with seeded_database.session_factory() as db:
        available = balance(db, "w-1001")["available_minor"]
    assert available >= 5000
    made = on.post(f"{API}/worker/withdrawals", headers=WORKER, json={"amount_minor": 5000})
    assert made.status_code == 201, made.text
    again = on.post(f"{API}/worker/withdrawals", headers=WORKER, json={"amount_minor": 1000})
    assert _reason(again) == "withdrawal_open"
    assert on.get(f"{API}/worker/wallet", headers=WORKER).json()["pending_minor"] == 5000
