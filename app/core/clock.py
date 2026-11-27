"""Server clock. Every time-based decision (offer expiry, timestamps on
transitions) uses this, never the client's clock. Tests override it via
`app.dependency_overrides[get_now]`.

T-I (E2E proof): a LOCAL server started with `TEST_CLOCK_ENABLED=true` (development only; production refuses it) can have its
clock moved forward through `/api/v1/dev/test-clock`, so the deadlines of the journey (5-minute offer, 15-minute no-partner
cancel, 15-minute payment orders, 7-day trial and rating window ...) are proven by moving a test clock, never by shortening
a setting. The offset lives in this process only."""

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends

_offset = timedelta(0)


def clock_offset() -> timedelta:
    return _offset


def set_clock_offset(offset: timedelta) -> None:
    """Test clock only (`app.dev.test_clock`): the server's `now` is the real time plus this offset."""
    global _offset
    _offset = offset


def get_now() -> datetime:
    return datetime.now(UTC) + _offset


Now = Annotated[datetime, Depends(get_now)]
