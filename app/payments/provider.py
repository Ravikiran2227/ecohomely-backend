"""The payment provider protocol and its two implementations.

Money is integer minor units (paise) plus an ISO 4217 currency. Signatures
are compared in constant time (`hmac.compare_digest`) and never logged.

- `MockPaymentProvider`: deterministic and offline. Its signatures are the
  same HMAC-SHA256 constructions as Razorpay's, keyed with a fixed,
  PUBLIC development secret, so they prove nothing — never valid in
  production (`build_payment_provider` and `Settings` refuse it there).
  `mock_payment_signature` / `mock_webhook_signature` produce valid ones
  for tests and development.
- `RazorpayPaymentProvider`: Razorpay's documented semantics. Payment
  signature: hex HMAC-SHA256(key_secret, f"{order_id}|{payment_id}");
  webhook: hex HMAC-SHA256(webhook_secret, raw_body); orders: POST
  https://api.razorpay.com/v1/orders with basic auth key_id:key_secret and
  the amount in paise; refunds: POST /v1/payments/{id}/refund; capture
  confirmation (Owner decision: dispatch needs a CONFIRMED capture): GET
  /v1/payments/{id} and GET /v1/orders/{id}/payments. Every
  network call goes through an injectable `transport`; the default uses
  httpx (already a dependency) and is never called by tests."""

import hashlib
import hmac
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import SecretStr

from app.core.config import Settings

RAZORPAY_API_BASE = "https://api.razorpay.com/v1"
# PUBLIC, development-only key material for the mock provider. Not a secret.
MOCK_KEY_SECRET = "ecohomely-mock-payment-key-secret"
MOCK_WEBHOOK_SECRET = "ecohomely-mock-webhook-secret"
# Mock provider payment ids that the mock reports as not captured (tests / development).
MOCK_AUTHORIZED_PREFIX = "pay_authorized"
MOCK_FAILED_PREFIX = "pay_failed"


class PaymentProviderError(RuntimeError):
    """The provider refused the request or could not be reached. The message
    never carries credentials or signatures."""


@dataclass(frozen=True)
class ProviderOrder:
    id: str
    amount_minor: int
    currency: str
    receipt: str
    status: str
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ProviderRefund:
    id: str
    payment_id: str
    amount_minor: int
    status: str
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ProviderPayment:
    """The provider's own record of a payment (server-to-server, so it can
    confirm a capture a client callback only claims). Razorpay statuses:
    created | authorized | captured | refunded | failed. `None` amount /
    currency / order: the provider did not say (the mock)."""

    id: str
    status: str
    order_id: str | None = None
    amount_minor: int | None = None
    currency: str | None = None

    @property
    def captured(self) -> bool:
        return self.status in ("captured", "refunded")  # refunded: it was captured first


class PaymentProvider(Protocol):
    name: str
    key_id: str  # public checkout key id (never a secret)

    def create_order(self, amount_minor: int, currency: str, receipt: str,
                     notes: Mapping[str, str] | None = None) -> ProviderOrder: ...

    def verify_payment_signature(self, order_id: str, payment_id: str, signature: str) -> bool: ...

    def verify_webhook_signature(self, raw_body: bytes, signature: str) -> bool: ...

    def create_refund(self, payment_id: str, amount_minor: int, receipt: str | None = None) -> ProviderRefund: ...

    def fetch_payment(self, payment_id: str) -> ProviderPayment: ...

    def order_payments(self, order_id: str) -> list[ProviderPayment]: ...


def _hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _matches(expected: str, signature: str) -> bool:
    if not isinstance(signature, str) or not signature:
        return False
    return hmac.compare_digest(expected.encode("ascii"), signature.strip().lower().encode("utf-8"))


def payment_signature(secret: str, order_id: str, payment_id: str) -> str:
    """Razorpay's checkout signature: hex HMAC-SHA256 of "order_id|payment_id"."""
    return _hmac_hex(secret, f"{order_id}|{payment_id}".encode("utf-8"))


def webhook_signature(secret: str, raw_body: bytes) -> str:
    """Razorpay's `X-Razorpay-Signature`: hex HMAC-SHA256 of the raw body."""
    return _hmac_hex(secret, raw_body)


def _check_amount(amount_minor: int, currency: str) -> None:
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor <= 0:
        raise ValueError("amount_minor must be a positive integer (minor units).")
    if not (isinstance(currency, str) and len(currency) == 3 and currency.isalpha() and currency.isupper()):
        raise ValueError("currency must be an ISO 4217 code (e.g. INR).")


# --- Mock -----------------------------------------------------------------------------------------


def mock_payment_signature(order_id: str, payment_id: str) -> str:
    """A signature `MockPaymentProvider` accepts (tests / development)."""
    return payment_signature(MOCK_KEY_SECRET, order_id, payment_id)


def mock_webhook_signature(raw_body: bytes) -> str:
    """A webhook signature `MockPaymentProvider` accepts (tests / development)."""
    return webhook_signature(MOCK_WEBHOOK_SECRET, raw_body)


class MockPaymentProvider:
    """Deterministic and offline: ids derive from the inputs (same input,
    same id), nothing is stored, nothing leaves the process."""

    name = "mock"
    # Cycle 2: the public "key id" a checkout client is given (no secret).
    key_id = "mock_key_id"

    def create_order(self, amount_minor: int, currency: str, receipt: str,
                     notes: Mapping[str, str] | None = None) -> ProviderOrder:
        _check_amount(amount_minor, currency)
        digest = hashlib.sha256(f"{receipt}|{amount_minor}|{currency}".encode("utf-8")).hexdigest()[:14]
        return ProviderOrder(id=f"order_mock_{digest}", amount_minor=amount_minor, currency=currency,
                             receipt=receipt, status="created", raw={"notes": dict(notes or {})})

    def verify_payment_signature(self, order_id: str, payment_id: str, signature: str) -> bool:
        return _matches(mock_payment_signature(order_id, payment_id), signature)

    def verify_webhook_signature(self, raw_body: bytes, signature: str) -> bool:
        return _matches(mock_webhook_signature(raw_body), signature)

    def create_refund(self, payment_id: str, amount_minor: int, receipt: str | None = None) -> ProviderRefund:
        _check_amount(amount_minor, "INR")
        # Cycle 2: the receipt (our refund id) keeps two equal partial refunds apart.
        seed = f"{payment_id}|{amount_minor}" + (f"|{receipt}" if receipt else "")
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:14]
        return ProviderRefund(id=f"rfnd_mock_{digest}", payment_id=payment_id, amount_minor=amount_minor,
                              status="processed")

    def fetch_payment(self, payment_id: str) -> ProviderPayment:
        """Stateless: every payment is `captured`, except development/test
        ids that ask otherwise (`pay_authorized…` → authorized, `pay_failed…`
        → failed). The amount is not known to the mock (None)."""
        status = ("authorized" if payment_id.startswith(MOCK_AUTHORIZED_PREFIX)
                  else "failed" if payment_id.startswith(MOCK_FAILED_PREFIX) else "captured")
        return ProviderPayment(id=payment_id, status=status)

    def order_payments(self, order_id: str) -> list[ProviderPayment]:
        return []  # stateless: the mock knows no payments of an order


# --- Razorpay -------------------------------------------------------------------------------------

# (method, url, json body, basic-auth pair) -> (HTTP status, parsed JSON body)
Transport = Callable[[str, str, Mapping[str, Any], tuple[str, str]], tuple[int, Mapping[str, Any]]]


def httpx_transport(method: str, url: str, body: Mapping[str, Any],
                    auth: tuple[str, str]) -> tuple[int, Mapping[str, Any]]:  # pragma: no cover - network
    """The production transport. Never used by tests (they inject one)."""
    import httpx

    try:
        response = httpx.request(method, url, json=dict(body) if body else None, auth=auth, timeout=15.0)
    except httpx.HTTPError as exc:
        raise PaymentProviderError(f"Razorpay could not be reached ({type(exc).__name__}).") from None
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    return response.status_code, payload if isinstance(payload, dict) else {}


class RazorpayPaymentProvider:
    name = "razorpay"

    def __init__(self, key_id: str, key_secret: str, webhook_secret: str,
                 transport: Transport | None = None) -> None:
        if not (key_id and key_secret and webhook_secret):
            raise ValueError("Razorpay needs a key id, a key secret and a webhook secret.")
        self._key_id = key_id
        self.key_id = key_id  # public (Razorpay checkout needs it); the secrets stay private
        self._key_secret = key_secret
        self._webhook_secret = webhook_secret
        self._transport = transport or httpx_transport

    def __repr__(self) -> str:  # never show the secrets
        return "RazorpayPaymentProvider(key_id=***)"

    def _call(self, method: str, path: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        status, payload = self._transport(method, f"{RAZORPAY_API_BASE}{path}", body,
                                          (self._key_id, self._key_secret))
        if not 200 <= status < 300:
            error = payload.get("error") if isinstance(payload, Mapping) else None
            code = error.get("code") if isinstance(error, Mapping) else None
            raise PaymentProviderError(f"Razorpay refused the request (HTTP {status}{f', {code}' if code else ''}).")
        return payload

    def create_order(self, amount_minor: int, currency: str, receipt: str,
                     notes: Mapping[str, str] | None = None) -> ProviderOrder:
        _check_amount(amount_minor, currency)
        body: dict[str, Any] = {"amount": amount_minor, "currency": currency, "receipt": receipt}
        if notes:
            body["notes"] = dict(notes)
        payload = self._call("POST", "/orders", body)
        return ProviderOrder(id=str(payload["id"]), amount_minor=int(payload["amount"]),
                             currency=str(payload["currency"]), receipt=str(payload.get("receipt") or receipt),
                             status=str(payload.get("status", "created")), raw=payload)

    def verify_payment_signature(self, order_id: str, payment_id: str, signature: str) -> bool:
        return _matches(payment_signature(self._key_secret, order_id, payment_id), signature)

    def verify_webhook_signature(self, raw_body: bytes, signature: str) -> bool:
        return _matches(webhook_signature(self._webhook_secret, raw_body), signature)

    def create_refund(self, payment_id: str, amount_minor: int, receipt: str | None = None) -> ProviderRefund:
        _check_amount(amount_minor, "INR")
        body: dict[str, Any] = {"amount": amount_minor}
        if receipt:
            body["receipt"] = receipt
        payload = self._call("POST", f"/payments/{payment_id}/refund", body)
        return ProviderRefund(id=str(payload["id"]), payment_id=str(payload.get("payment_id") or payment_id),
                              amount_minor=int(payload["amount"]), status=str(payload.get("status", "pending")),
                              raw=payload)

    @staticmethod
    def _payment(payload: Mapping[str, Any]) -> ProviderPayment:
        amount = payload.get("amount")
        return ProviderPayment(id=str(payload.get("id", "")), status=str(payload.get("status", "")),
                               order_id=str(payload["order_id"]) if payload.get("order_id") else None,
                               amount_minor=amount if isinstance(amount, int) and not isinstance(amount, bool)
                               else None,
                               currency=str(payload["currency"]) if payload.get("currency") else None)

    def fetch_payment(self, payment_id: str) -> ProviderPayment:
        return self._payment(self._call("GET", f"/payments/{payment_id}", {}))

    def order_payments(self, order_id: str) -> list[ProviderPayment]:
        items = self._call("GET", f"/orders/{order_id}/payments", {}).get("items")
        return [self._payment(item) for item in items if isinstance(item, Mapping)] if isinstance(items, list) else []


def build_payment_provider(settings: Settings, transport: Transport | None = None) -> PaymentProvider:
    """The configured provider. `Settings` already refuses `razorpay` without
    its three values and an explicit `mock` in production; this re-checks
    (defence in depth) and never builds the mock for production."""
    if settings.payment_provider == "razorpay":
        def secret(value: SecretStr | None) -> str:
            return value.get_secret_value() if value is not None else ""

        return RazorpayPaymentProvider(settings.razorpay_key_id or "", secret(settings.razorpay_key_secret),
                                       secret(settings.razorpay_webhook_secret), transport=transport)
    if settings.app_env == "production":
        raise RuntimeError("The mock payment provider may not run when APP_ENV=production.")
    return MockPaymentProvider()
