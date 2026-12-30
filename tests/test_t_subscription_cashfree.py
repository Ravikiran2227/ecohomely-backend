"""Partner subscription paid through Cashfree (sandbox): the payment session and the server-side confirmation.
The provider transport is a fake; no network."""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.session import Database
from app.payments.provider import CashfreePaymentProvider
from tests.gates_support import API, applicant
from tests.test_s1_t3_teams_subscriptions import _order, _partner, _pay, client, clock, db  # noqa: F401  (fixtures)


class Cashfree:
    """One Cashfree account: remembers the order it was asked to create; `paid` decides what it reports."""

    def __init__(self) -> None:
        self.orders: dict[str, float] = {}
        self.paid = False

    def __call__(self, method: str, url: str, body: Any, auth: Any) -> tuple[int, Any]:
        if method == "POST":
            self.orders[body["order_id"]] = body["order_amount"]
            return 200, {"order_id": body["order_id"], "order_amount": body["order_amount"], "order_currency": "INR"}
        order_id = url.split("/orders/")[1].split("/")[0]
        if url.endswith("/payments"):
            return 200, ([{"cf_payment_id": 11, "payment_status": "SUCCESS", "payment_currency": "INR",
                           "payment_amount": self.orders[order_id]}] if self.paid else [])
        return 200, {"payment_session_id": f"session_{order_id}"}


def _verify_order(client: TestClient, order: dict[str, Any]) -> Any:
    ref = order["provider_order_id"]
    return client.post(f"{API}/worker/subscription/orders/{order['order_id']}/verify", headers=applicant(1),
                       json={"provider_order_id": ref, "provider_payment_id": ref, "signature": "cashfree"})


def test_session_then_server_side_confirmation(client: TestClient, db: Database) -> None:  # noqa: F811
    cashfree = Cashfree()
    client.app.state.payment_provider = CashfreePaymentProvider("app-id", "test-secret-not-real", "sandbox",
                                                                transport=cashfree)
    _partner(client, db, 1, "verify")
    _partner(client, db, 2, "verify")
    order = _order(client, 1, 1).json()
    assert order["checkout"]["provider"] == "cashfree"
    url = f"{API}/worker/subscription/orders/{order['order_id']}/session"
    session = client.get(url, headers=applicant(1))
    assert session.status_code == 200, session.text
    assert session.json() == {"provider": "cashfree", "provider_order_id": order["provider_order_id"],
                              "payment_session_id": f"session_{order['provider_order_id']}", "environment": "sandbox"}
    assert client.get(url, headers=applicant(2)).status_code == 404  # another partner's order

    early = _verify_order(client, order)  # not paid yet: nothing activates
    assert early.status_code == 200 and early.json()["outcome"] == "capture_pending"
    assert early.json()["subscription"]["status"] != "active"

    cashfree.paid = True
    done = _verify_order(client, order)
    assert done.json()["outcome"] == "captured" and done.json()["subscription"]["status"] == "active"
    assert _verify_order(client, order).json()["outcome"] == "duplicate"  # e.g. the webhook captured first
    assert client.get(url, headers=applicant(1)).status_code == 409  # paid: no new session


def test_no_session_without_cashfree(client: TestClient, db: Database) -> None:  # noqa: F811
    _partner(client, db, 1, "verify")
    order = _order(client, 1, 1).json()
    assert client.get(f"{API}/worker/subscription/orders/{order['order_id']}/session",
                      headers=applicant(1)).status_code == 404


def test_mock_switch_keeps_cashfree_for_everything_else(client: TestClient, db: Database) -> None:  # noqa: F811
    cashfree = Cashfree()
    client.app.state.payment_provider = CashfreePaymentProvider("app-id", "test-secret-not-real", "sandbox",
                                                                transport=cashfree)
    _partner(client, db, 1, "verify")
    old = _order(client, 1, 1).json()  # left open on Cashfree
    client.app.state.settings.subscription_mock_payments = True
    order = _order(client, 1, 2).json()
    assert order["checkout"]["provider"] == "mock" and order["order_id"] != old["order_id"]
    paid = _pay(client, 1, order)
    assert paid.json()["outcome"] == "captured" and paid.json()["subscription"]["status"] == "active"
    assert list(cashfree.orders) == [old["provider_order_id"]]  # nothing more went to Cashfree


def test_mock_switch_is_refused_in_production() -> None:
    settings = Settings.model_construct(app_env="production", payment_provider="cashfree",
                                        subscription_mock_payments=True)
    with pytest.raises(ValueError, match="SUBSCRIPTION_MOCK_PAYMENTS"):
        settings._payment_provider_fails_closed()
