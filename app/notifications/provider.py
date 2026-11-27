"""Instant Cycle 3 / 4: push providers.

- `MockPushProvider` (default): sends NOTHING to any device. Every delivery
  it handles is recorded as `simulated`, never `sent`: no push delivery is
  claimed without a real provider.
- `FcmPushProvider`: Firebase Cloud Messaging through the Firebase Admin SDK
  (already a dependency), with a service-account file (FCM_CREDENTIALS_FILE,
  never committed). `sent` means FCM ACCEPTED the message — not that it
  reached the phone. Never exercised against Google here (no credentials);
  tests inject a fake `send` callable.

Cycle 4: the result carries FCM's message id (delivery tracking), the data
payload carries the app-internal `route` (deep link), and job offers are sent
with Android priority `high` (everything else `normal`).
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

HIGH_PRIORITY_CATEGORIES = frozenset({"offer_new"})


@dataclass(frozen=True)
class PushResult:
    ok: bool
    # The token is no longer valid (unregistered / invalid argument): deactivate it.
    token_invalid: bool = False
    error: str | None = None
    # Cycle 4: the provider's id for the accepted message (FCM), if any.
    message_id: str | None = None


class PushProvider(Protocol):
    name: str
    real: bool

    def send(self, token: str, title: str, body: str, data: dict[str, str]) -> PushResult:
        ...


class MockPushProvider:
    name = "mock"
    real = False

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []  # (token prefix, title) — for tests only
        self.payloads: list[dict[str, str]] = []  # data payloads — for tests only

    def send(self, token: str, title: str, body: str, data: dict[str, str]) -> PushResult:
        self.sent.append((token[:8], title))
        self.payloads.append(dict(data))
        return PushResult(ok=True)


class FcmPushProvider:
    name = "fcm"
    real = True

    def __init__(self, credentials_file: str, *, sender: Callable[..., Any] | None = None) -> None:
        self._credentials_file = credentials_file
        self._sender = sender
        self._app: Any = None

    def _send(self, message: Any) -> Any:  # pragma: no cover - needs real credentials
        import firebase_admin
        from firebase_admin import credentials, messaging

        if self._app is None:
            self._app = firebase_admin.initialize_app(credentials.Certificate(self._credentials_file),
                                                      name="ecohomely-fcm")
        return messaging.send(message, app=self._app)

    @staticmethod
    def build_message(token: str, title: str, body: str, data: dict[str, str]) -> Any:
        from firebase_admin import messaging

        priority = "high" if data.get("category") in HIGH_PRIORITY_CATEGORIES else "normal"
        return messaging.Message(token=token, notification=messaging.Notification(title=title, body=body),
                                 data=data, android=messaging.AndroidConfig(priority=priority))

    def send(self, token: str, title: str, body: str, data: dict[str, str]) -> PushResult:
        from firebase_admin import exceptions, messaging

        message = self.build_message(token, title, body, data)
        try:
            message_id = (self._sender or self._send)(message)
        except messaging.UnregisteredError:
            return PushResult(ok=False, token_invalid=True, error="unregistered")
        except exceptions.InvalidArgumentError:
            return PushResult(ok=False, token_invalid=True, error="invalid_argument")
        except exceptions.FirebaseError as exc:
            return PushResult(ok=False, error=type(exc).__name__)
        return PushResult(ok=True, message_id=str(message_id)[:200] if message_id else None)


def build_push_provider(settings: Any) -> PushProvider:
    if settings.notification_provider == "fcm":
        return FcmPushProvider(settings.fcm_credentials_file)
    return MockPushProvider()
