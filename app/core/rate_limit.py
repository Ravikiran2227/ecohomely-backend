"""A small fixed-window rate limiter for public endpoints (contract section 1: 429 `rate_limited` with `Retry-After`).
In memory and per process: it slows scripted guessing of the public pincode check; it is not a replacement for an
ingress or CDN limit at go-live.

F2 (handover 10F): clients are keyed by `client_key`, so one IPv6 customer does not get 2^64 addresses (the whole /64 is
one client) and an IPv4-mapped IPv6 address is the IPv4 one; memory is bounded: at most `MAX_KEYS` windows are kept, and
each call does at most `CLEANUP_BATCH` units of clean-up work (expired windows are dropped from the front of an ordered
table), never a rescan of the whole table. Behind an ingress the client address is only meaningful when
`FORWARDED_ALLOW_IPS` names the ingress: `config_check` refuses a production configuration without it."""

import ipaddress
import threading
from collections import OrderedDict
from datetime import datetime, timedelta

from app.core.errors import ApiError, ErrorCode

MAX_KEYS = 10_000
CLEANUP_BATCH = 64


def client_key(host: str | None) -> str:
    """The rate-limit identity of a client address: an IPv4 address as it is, an IPv6 address by its /64 network, an
    IPv4-mapped IPv6 address as the IPv4 one; anything else (a test client, an unknown peer) as a short string."""
    text = (host or "").strip()
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return text[:64] or "unknown"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


class FixedWindowLimiter:
    def __init__(self, limit: int, window: timedelta = timedelta(minutes=1), *, max_keys: int = MAX_KEYS,
                 cleanup_batch: int = CLEANUP_BATCH) -> None:
        self.limit, self.window = limit, window
        self.max_keys, self.cleanup_batch = max_keys, cleanup_batch
        self._lock = threading.Lock()
        # key -> (window start, count), ordered by window start (a renewed window moves to the end).
        self._hits: OrderedDict[str, tuple[datetime, int]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._hits)

    def _clean(self, now: datetime) -> None:
        for _ in range(self.cleanup_batch):  # bounded work per call
            if not self._hits:
                return
            oldest = next(iter(self._hits))
            if now - self._hits[oldest][0] < self.window:
                return  # the oldest window is still running: so are all the others
            del self._hits[oldest]

    def check(self, key: str, now: datetime) -> None:
        """Counts one request for `key`; raises 429 once the window's limit is exceeded."""
        with self._lock:
            self._clean(now)
            start, count = self._hits.get(key, (now, 0))
            if now - start >= self.window:
                start, count = now, 0
            count += 1
            self._hits[key] = (start, count)
            self._hits.move_to_end(key)
            while len(self._hits) > self.max_keys:  # a hard cap: the oldest windows go first
                self._hits.popitem(last=False)
            if count > self.limit:
                retry = max(1, int((start + self.window - now).total_seconds()))
                raise ApiError(ErrorCode.RATE_LIMITED, "Too many requests. Try again shortly.",
                               details={"reason": "rate_limited"}, headers={"Retry-After": str(retry)})
