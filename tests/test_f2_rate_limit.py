"""F2 (handover 10F): the public rate limit keys IPv6 clients by /64, keeps its memory bounded without rescanning the
table, and a production configuration needs FORWARDED_ALLOW_IPS."""

from datetime import UTC, datetime, timedelta

import pytest

from app.core import config_check
from app.core.errors import ApiError
from app.core.rate_limit import CLEANUP_BATCH, FixedWindowLimiter, client_key
from tests.conftest import PRODUCTION_SETTINGS

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)


@pytest.mark.parametrize("host, expected", [
    ("203.0.113.9", "203.0.113.9"),
    ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
    ("2001:db8:1:2:1111:2222:3333:4444", "2001:db8:1:2::/64"),  # the same /64: the same client
    ("2001:db8:1:3::1", "2001:db8:1:3::/64"),  # another /64: another client
    ("::ffff:203.0.113.9", "203.0.113.9"),  # an IPv4-mapped address is the IPv4 client
    ("fe80::1%eth0", "fe80::/64"),  # a scope id is ignored
    ("::1", "::/64"),
    ("testclient", "testclient"), ("", "unknown"), (None, "unknown"),
    ("x" * 200, "x" * 64),
])
def test_client_key(host: str | None, expected: str) -> None:
    assert client_key(host) == expected


def test_one_ipv6_network_shares_one_limit_and_another_does_not() -> None:
    limiter = FixedWindowLimiter(2)
    for suffix in ("a", "b"):
        limiter.check(client_key(f"2001:db8:9:9::{suffix}"), NOW)  # two different hosts of one /64
    with pytest.raises(ApiError) as error:
        limiter.check(client_key("2001:db8:9:9::c"), NOW)
    assert error.value.code.value == "rate_limited" and int(error.value.headers["Retry-After"]) >= 1  # type: ignore[index]
    limiter.check(client_key("2001:db8:9:8::a"), NOW)  # a different /64 is not limited


def test_the_table_never_exceeds_its_cap() -> None:
    limiter = FixedWindowLimiter(5, max_keys=100)
    for n in range(10_000):
        limiter.check(f"10.0.{n // 250}.{n % 250}", NOW)
    assert len(limiter) == 100


def test_expired_windows_are_dropped_with_bounded_work_per_call() -> None:
    limiter = FixedWindowLimiter(1_000, max_keys=10_000)  # a high limit: this test counts table entries
    for n in range(1_000):
        limiter.check(f"192.0.2.{n % 250}-{n}", NOW)
    assert len(limiter) == 1_000
    later = NOW + timedelta(minutes=2)  # every window has ended
    limiter.check("198.51.100.1", later)
    assert len(limiter) == 1_000 - CLEANUP_BATCH + 1  # one call removed at most CLEANUP_BATCH, it did not rescan
    for _ in range(20):
        limiter.check("198.51.100.1", later)
    assert len(limiter) == 1  # the clean-up catches up over the next calls


def test_a_renewed_window_resets_and_the_table_stays_ordered() -> None:
    limiter = FixedWindowLimiter(1)
    limiter.check("a", NOW)
    with pytest.raises(ApiError):
        limiter.check("a", NOW)
    limiter.check("a", NOW + timedelta(minutes=1))  # a new window
    limiter.check("b", NOW + timedelta(minutes=1, seconds=5))
    assert list(limiter._hits) == ["a", "b"]


PROD_DB = "postgresql+psycopg://ecohomely:not-a-real-password@db.internal.example:5432/ecohomely?sslmode=require"


def _production_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in [*PRODUCTION_SETTINGS, "database_url", "app_env", "deployment_env", "hsts_max_age_seconds",
                "api_docs_enabled", "forwarded_allow_ips"]:
        monkeypatch.delenv(key.upper(), raising=False)
    values = {**PRODUCTION_SETTINGS, "database_url": PROD_DB, "deployment_env": "production",
              "firebase_project_id": "ecohomely-app", "worker_firebase_project_id": "ecohomely-app"}
    for key, value in values.items():
        monkeypatch.setenv(key.upper(), str(value).lower() if isinstance(value, bool) else str(value))


def test_config_check_refuses_production_without_the_ingress_range(monkeypatch: pytest.MonkeyPatch) -> None:
    _production_env(monkeypatch)
    refused = config_check.check({}, env_file=None)
    assert not refused.ok and any("FORWARDED_ALLOW_IPS must be set" in e for e in refused.errors)
    accepted = config_check.check({"FORWARDED_ALLOW_IPS": "10.0.0.0/16"}, env_file=None)
    assert not any("FORWARDED_ALLOW_IPS" in e for e in accepted.errors), accepted.errors
    wildcard = config_check.check({"FORWARDED_ALLOW_IPS": "*"}, env_file=None)
    assert any("must not be '*'" in e for e in wildcard.errors)  # the existing rule still holds
