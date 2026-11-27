"""T2-M1: SMS providers (contract section 10: "Mock SMS provider: records `simulated` with recipient last 4 digits;
sends nothing").

Only the mock exists. It is used for SMS rows only when the push provider is the mock too (a local or test run);
with a real push provider (production) there is no SMS provider yet, so SMS rows fail with
`sms_provider_unavailable` and nothing is sent (a real SMS provider is a go-live item)."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class SmsResult:
    ok: bool
    error: str | None = None
    message_id: str | None = None


class SmsProvider(Protocol):
    name: str
    real: bool

    def send(self, last4: str | None, category: str, body: str) -> SmsResult:
        ...


class MockSmsProvider:
    name = "mock_sms"
    real = False

    def __init__(self) -> None:
        self.sent: list[tuple[str | None, str]] = []  # (recipient last 4, category) - for tests only

    def send(self, last4: str | None, category: str, body: str) -> SmsResult:
        self.sent.append((last4, category))
        return SmsResult(ok=True)
