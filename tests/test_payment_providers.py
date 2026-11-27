"""Instant contract v1: the payment provider layer (`app/payments/`).
Offline only: the Razorpay provider is always given a fake transport, and
every key here is a TEST value, not a credential."""

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any

import pytest
from pydantic import ValidationError

from app.payments.provider import (
    RAZORPAY_API_BASE, MockPaymentProvider, PaymentProviderError, RazorpayPaymentProvider, build_payment_provider,
    mock_payment_signature, mock_webhook_signature,
)
from tests.conftest import make_settings, production_settings

KEY_ID = "rzp_test_FAKEKEYID"
KEY_SECRET = "test-key-secret-not-real"
WEBHOOK_SECRET = "test-webhook-secret-not-real"
RAZORPAY = {"payment_provider": "razorpay", "razorpay_key_id": KEY_ID, "razorpay_key_secret": KEY_SECRET,
            "razorpay_webhook_secret": WEBHOOK_SECRET}


class FakeTransport:
    def __init__(self, status: int = 200, payload: Mapping[str, Any] | None = None) -> None:
        self.status = status
        self.payload = payload or {}
        self.calls: list[tuple[str, str, Mapping[str, Any], tuple[str, str]]] = []

    def __call__(self, method: str, url: str, body: Mapping[str, Any],
                 auth: tuple[str, str]) -> tuple[int, Mapping[str, Any]]:
        self.calls.append((method, url, body, auth))
        return self.status, self.payload


def _razorpay(transport: FakeTransport | None = None) -> RazorpayPaymentProvider:
    return RazorpayPaymentProvider(KEY_ID, KEY_SECRET, WEBHOOK_SECRET, transport=transport or FakeTransport())


def _hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


# --- Settings ----------------------------------------------------------------------------------------------


def test_mock_is_the_default() -> None:
    settings = make_settings()
    assert settings.payment_provider == "mock"
    assert isinstance(build_payment_provider(settings), MockPaymentProvider)


@pytest.mark.parametrize("missing", ["razorpay_key_id", "razorpay_key_secret", "razorpay_webhook_secret"])
def test_razorpay_requires_all_three_values(missing: str) -> None:
    with pytest.raises(ValidationError, match=missing.upper()):
        make_settings(**{**RAZORPAY, missing: ""})
    with pytest.raises(ValidationError, match=missing.upper()):
        make_settings(**{k: v for k, v in RAZORPAY.items() if k != missing})


def test_razorpay_settings_never_echo_secrets() -> None:
    settings = make_settings(**RAZORPAY)
    assert KEY_SECRET not in repr(settings) and WEBHOOK_SECRET not in repr(settings)
    provider = build_payment_provider(settings, transport=FakeTransport())
    assert isinstance(provider, RazorpayPaymentProvider)
    assert KEY_SECRET not in repr(provider)
    with pytest.raises(ValidationError) as error:
        make_settings(**{**RAZORPAY, "razorpay_key_id": ""})
    assert KEY_SECRET not in str(error.value) and WEBHOOK_SECRET not in str(error.value)


def test_production_refuses_an_explicit_mock() -> None:
    with pytest.raises(ValidationError, match="PAYMENT_PROVIDER must not be mock"):
        production_settings(payment_provider="mock")


def test_production_refuses_to_build_the_mock() -> None:
    # The unset default keeps every existing production configuration starting
    # (payments are not wired yet), but the mock is never built for production.
    settings = production_settings()
    with pytest.raises(RuntimeError, match="mock payment provider"):
        build_payment_provider(settings)


def test_production_accepts_razorpay() -> None:
    settings = production_settings(**RAZORPAY)
    assert isinstance(build_payment_provider(settings, transport=FakeTransport()), RazorpayPaymentProvider)


def test_production_mock_refusal_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAYMENT_PROVIDER", "mock")
    with pytest.raises(ValidationError, match="PAYMENT_PROVIDER must not be mock"):
        production_settings()


# --- Mock ------------------------------------------------------------------------------------------------


def test_mock_orders_are_deterministic() -> None:
    provider = MockPaymentProvider()
    first = provider.create_order(117_882, "INR", "rcpt-1", {"job_id": "job-1"})
    assert first == provider.create_order(117_882, "INR", "rcpt-1", {"job_id": "job-1"})
    assert first.id.startswith("order_mock_") and first.amount_minor == 117_882 and first.status == "created"
    assert provider.create_order(117_882, "INR", "rcpt-2").id != first.id


@pytest.mark.parametrize(("amount", "currency"), [(0, "INR"), (-1, "INR"), (1.5, "INR"), (True, "INR"),
                                                  (100, "inr"), (100, "RUPEE")])
def test_amounts_are_positive_integer_minor_units(amount: Any, currency: str) -> None:
    with pytest.raises(ValueError):
        MockPaymentProvider().create_order(amount, currency, "rcpt")


def test_mock_payment_signatures() -> None:
    provider = MockPaymentProvider()
    signature = mock_payment_signature("order_1", "pay_1")
    assert provider.verify_payment_signature("order_1", "pay_1", signature)
    assert provider.verify_payment_signature("order_1", "pay_1", signature.upper())
    assert not provider.verify_payment_signature("order_1", "pay_2", signature)
    assert not provider.verify_payment_signature("order_1", "pay_1", "")
    assert not provider.verify_payment_signature("order_1", "pay_1", "zz")


def test_mock_webhook_signatures() -> None:
    provider = MockPaymentProvider()
    body = b'{"event":"payment.captured"}'
    assert provider.verify_webhook_signature(body, mock_webhook_signature(body))
    assert not provider.verify_webhook_signature(body + b" ", mock_webhook_signature(body))


def test_mock_refund() -> None:
    refund = MockPaymentProvider().create_refund("pay_1", 5_000)
    assert refund == MockPaymentProvider().create_refund("pay_1", 5_000)
    assert (refund.payment_id, refund.amount_minor, refund.status) == ("pay_1", 5_000, "processed")


# --- Razorpay (no network) ---------------------------------------------------------------------------------


def test_razorpay_payment_signature_semantics() -> None:
    provider = _razorpay()
    expected = _hex(KEY_SECRET, b"order_ABC|pay_XYZ")
    assert provider.verify_payment_signature("order_ABC", "pay_XYZ", expected)
    assert not provider.verify_payment_signature("order_ABC", "pay_XYZ", _hex(WEBHOOK_SECRET, b"order_ABC|pay_XYZ"))
    assert not provider.verify_payment_signature("order_ABC", "pay_XYZ", mock_payment_signature("order_ABC",
                                                                                                 "pay_XYZ"))


def test_razorpay_webhook_signature_semantics() -> None:
    provider = _razorpay()
    body = b'{"entity":"event","event":"payment.captured"}'
    assert provider.verify_webhook_signature(body, _hex(WEBHOOK_SECRET, body))
    assert not provider.verify_webhook_signature(body, _hex(KEY_SECRET, body))
    assert not provider.verify_webhook_signature(body.replace(b" ", b""), _hex(WEBHOOK_SECRET, body + b"x"))


def test_razorpay_create_order_request() -> None:
    transport = FakeTransport(payload={"id": "order_Test1", "amount": 117_882, "currency": "INR",
                                       "receipt": "rcpt-1", "status": "created"})
    order = _razorpay(transport).create_order(117_882, "INR", "rcpt-1", {"job_id": "job-1"})
    assert transport.calls == [("POST", f"{RAZORPAY_API_BASE}/orders",
                                {"amount": 117_882, "currency": "INR", "receipt": "rcpt-1",
                                 "notes": {"job_id": "job-1"}}, (KEY_ID, KEY_SECRET))]
    assert RAZORPAY_API_BASE == "https://api.razorpay.com/v1"
    assert (order.id, order.amount_minor, order.currency, order.status) == ("order_Test1", 117_882, "INR", "created")


def test_razorpay_errors_do_not_leak_secrets() -> None:
    transport = FakeTransport(status=401, payload={"error": {"code": "BAD_REQUEST_ERROR"}})
    with pytest.raises(PaymentProviderError) as error:
        _razorpay(transport).create_order(100, "INR", "rcpt")
    assert "401" in str(error.value) and KEY_SECRET not in str(error.value)


def test_razorpay_refund_request() -> None:
    transport = FakeTransport(payload={"id": "rfnd_1", "payment_id": "pay_1", "amount": 5_000, "status": "processed"})
    refund = _razorpay(transport).create_refund("pay_1", 5_000)
    assert transport.calls[0][:3] == ("POST", f"{RAZORPAY_API_BASE}/payments/pay_1/refund", {"amount": 5_000})
    assert (refund.id, refund.amount_minor) == ("rfnd_1", 5_000)


def test_razorpay_needs_every_value() -> None:
    with pytest.raises(ValueError):
        RazorpayPaymentProvider(KEY_ID, "", WEBHOOK_SECRET, transport=FakeTransport())
