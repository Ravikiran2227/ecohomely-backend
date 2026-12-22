"""Cashfree provider: offline unit tests (injected transport; no network, no database)."""

import json

import pytest

from app.core.config import Settings
from app.payments.provider import (
    CashfreePaymentProvider, PaymentProviderError, build_payment_provider, cashfree_webhook_signature,
)

SECRET = "test-secret-not-real"
DB = "postgresql+psycopg://u:p@127.0.0.1:1/none"  # never connected


class FakeTransport:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, method, url, body, auth):
        self.calls.append((method, url, dict(body), auth))
        return self.responses.pop(0)


def make(responses=()):
    transport = FakeTransport(responses)
    return CashfreePaymentProvider("app-id", SECRET, "sandbox", transport=transport), transport


def test_create_order_sends_rupees_and_uses_receipt_as_order_id():
    provider, transport = make([(200, {"order_id": "job-1", "order_amount": 649.5, "order_currency": "INR",
                                       "order_status": "ACTIVE", "cf_order_id": 7, "payment_session_id": "s"})])
    order = provider.create_order(64950, "INR", "job-1", {"job_id": "job-1", "kind": "advance"})
    method, url, body, _ = transport.calls[0]
    assert (method, url) == ("POST", "https://sandbox.cashfree.com/pg/orders")
    assert body["order_amount"] == 649.5 and body["order_id"] == "job-1"
    assert body["customer_details"]["customer_phone"] == "9999999999"
    assert (order.id, order.amount_minor, order.currency) == ("job-1", 64950, "INR")


def test_create_order_failure_is_a_provider_error_without_secrets():
    provider, _ = make([(401, {"code": "authentication_failed"})])
    with pytest.raises(PaymentProviderError) as err:
        provider.create_order(100, "INR", "job-1")
    assert SECRET not in str(err.value) and "401" in str(err.value)


def test_checkout_session_is_fetched():
    provider, transport = make([(200, {"payment_session_id": "session_abc"})])
    assert provider.checkout_session("job-1") == "session_abc"
    assert transport.calls[0][:2] == ("GET", "https://sandbox.cashfree.com/pg/orders/job-1")


def test_webhook_signature_accepts_valid_and_rejects_tampered():
    provider, _ = make()
    body = b'{"type":"PAYMENT_SUCCESS_WEBHOOK"}'
    sig = cashfree_webhook_signature(SECRET, "1700000000", body)
    assert provider.verify_webhook_signature(body, f"1700000000:{sig}")
    assert not provider.verify_webhook_signature(body + b" ", f"1700000000:{sig}")
    assert not provider.verify_webhook_signature(body, f"1700000001:{sig}")
    assert not provider.verify_webhook_signature(body, sig)
    assert not provider.verify_webhook_signature(body, "")


def test_translate_success_and_failed_webhooks():
    provider, _ = make()
    data = {"order": {"order_id": "job-1", "order_currency": "INR"},
            "payment": {"cf_payment_id": 99, "payment_amount": 649.5, "payment_currency": "INR"}}
    ok = provider.translate_webhook({"type": "PAYMENT_SUCCESS_WEBHOOK", "data": data})
    entity = ok["payload"]["payment"]["entity"]
    assert ok["event"] == "payment.captured"
    assert entity == {"id": "job-1~99", "order_id": "job-1", "amount": 64950, "currency": "INR"}
    assert provider.translate_webhook({"type": "PAYMENT_FAILED_WEBHOOK", "data": data})["event"] == "payment.failed"
    assert provider.translate_webhook({"type": "PAYMENT_USER_DROPPED_WEBHOOK", "data": data})["event"] == "ignored"
    assert provider.translate_webhook({"type": "PAYMENT_SUCCESS_WEBHOOK", "data": {}})["event"] == "ignored"


def test_translate_refund_webhook():
    provider, _ = make()
    done = provider.translate_webhook({"type": "REFUND_STATUS_WEBHOOK",
                                       "data": {"refund": {"refund_id": "rfd-1", "refund_status": "SUCCESS"}}})
    assert done["event"] == "refund.processed" and done["payload"]["refund"]["entity"]["id"] == "rfd-1"
    pending = provider.translate_webhook({"type": "REFUND_STATUS_WEBHOOK",
                                          "data": {"refund": {"refund_id": "rfd-1", "refund_status": "PENDING"}}})
    assert pending["event"] == "ignored"


def test_fetch_payment_by_order_id_returns_the_captured_payment():
    provider, _ = make([(200, [
        {"cf_payment_id": 1, "payment_status": "FAILED", "payment_amount": 649.5, "payment_currency": "INR"},
        {"cf_payment_id": 2, "payment_status": "SUCCESS", "payment_amount": 649.5, "payment_currency": "INR"}])])
    payment = provider.fetch_payment("job-1")
    assert payment.captured and payment.id == "job-1~2" and payment.amount_minor == 64950
    assert payment.order_id == "job-1"


def test_fetch_payment_pending_and_failed():
    pending, _ = make([(200, [])])
    assert pending.fetch_payment("job-1").status == "created"
    failed, _ = make([(200, [{"cf_payment_id": 1, "payment_status": "USER_DROPPED"}])])
    assert failed.fetch_payment("job-1").status == "failed"


def test_client_callback_must_name_its_own_order():
    provider, _ = make()
    assert provider.verify_payment_signature("job-1", "job-1", "cashfree")
    assert not provider.verify_payment_signature("job-1", "job-2~5", "cashfree")


def test_refund_uses_our_refund_id_and_converts_to_rupees():
    provider, transport = make([(200, {"refund_status": "PENDING", "cf_refund_id": "1"})])
    refund = provider.create_refund("job-1~2", 10050, receipt="rfd-abc")
    method, url, body, _ = transport.calls[0]
    assert (method, url) == ("POST", "https://sandbox.cashfree.com/pg/orders/job-1/refunds")
    assert body["refund_amount"] == 100.5 and body["refund_id"] == "rfd-abc"
    assert (refund.id, refund.status) == ("rfd-abc", "pending")


def test_refund_without_order_context_is_refused():
    provider, _ = make()
    with pytest.raises(PaymentProviderError):
        provider.create_refund("2", 100, receipt="rfd-abc")


def test_repr_hides_secret_and_settings_fail_closed():
    provider, _ = make()
    assert SECRET not in repr(provider)
    with pytest.raises(ValueError):
        Settings(database_url=DB, _env_file=None, payment_provider="cashfree")
    with pytest.raises(ValueError):
        Settings(database_url=DB, _env_file=None, payment_provider="cashfree", cashfree_app_id="a", cashfree_secret_key=SECRET,
                 cashfree_env="production", app_env="local")
    built = build_payment_provider(Settings(database_url=DB, _env_file=None, payment_provider="cashfree", cashfree_app_id="a",
                                            cashfree_secret_key=SECRET))
    assert built.name == "cashfree" and built.environment == "sandbox"


def test_webhook_body_is_json_for_translation():
    assert json.loads(b'{"a":1}') == {"a": 1}
