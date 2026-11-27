"""S1-T5 (FINAL_BUILD_PACK section 3.1; PROPOSED contract R1 section 5; E-157 to E-159): daily reconciliation of
provider captures against 05's records. SQLite with real transactions; the mock payment provider and a fixed test
source; Entra-shaped staff tokens. Synthetic data only; no network."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.payments.provider import mock_payment_signature
from app.reconciliation import service as rec
from app.reconciliation.models import ReconciliationGap, ReconciliationRun
from app.reconciliation.service import ProviderRow
from tests.conftest import bearer, make_settings
from tests.gates_support import API, NOW, gates_app, key, reason, seed_staff, who

ON = {"tolet_enabled": True, "reconciliation_enabled": True, "instant_payments_enabled": True,
      "instant_pricing_enabled": True, "internal_service_auth_provider": "dev"}
SERVICE = bearer("dev-service:ecohomely-functions")
OWNER = "cust-1001"
DAY = NOW.date()  # 2030-01-01 (NOW is 11:30 IST)
RUNS = f"{API}/operations/reconciliation/runs"


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> Any:
        return self.now


@dataclass
class Fixed:
    """A provider report the test controls."""

    report: list[ProviderRow] = field(default_factory=list)
    name: str = "fixed"

    def rows(self, db: Any, start: datetime, end: datetime) -> list[ProviderRow]:
        return [r for r in self.report if start <= r.captured_at < end]


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _capture(client: TestClient, k: int, listing: str, payment_id: str) -> dict[str, Any]:
    """A ToLet order paid through the mock provider (05's own capture record)."""
    order = client.post(f"{API}/internal/tolet/orders", headers={**SERVICE, **key(k)},
                        json={"listing_id": listing, "owner_uid": OWNER, "plan_code": "weekly"})
    assert order.status_code == 201, order.text
    body = order.json()
    po = body["provider_order_id"]
    paid = client.post(f"{API}/customer/tolet/orders/{body['order_id']}/verify",
                       headers=bearer(f"dev-customer-account:{OWNER}"),
                       json={"provider_order_id": po, "provider_payment_id": payment_id,
                             "signature": mock_payment_signature(po, payment_id)})
    assert paid.status_code == 200, paid.text
    return body


def _start(client: TestClient, k: int, scope: str = "all", day: date = DAY, who_: str = "fo1",
           **extra: Any) -> Any:
    return client.post(RUNS, headers={**who(who_), **key(k)},
                       json={"business_date": day.isoformat(), "scope": scope, **extra})


def _gaps(client: TestClient, run_id: str, **params: Any) -> list[dict[str, Any]]:
    answer = client.get(f"{RUNS}/{run_id}/gaps", headers=who("fa1"), params=params)
    assert answer.status_code == 200, answer.text
    return answer.json()["items"]


def _kinds(db: Database) -> list[str]:
    with db.session_factory() as session:
        return [e.kind for e in session.scalars(select(StaffAuditEvent))]


def test_the_routes_are_absent_while_reconciliation_is_off(db: Database, tmp_path: Path) -> None:
    for off in gates_app(db, tmp_path / "kyc", **{**ON, "reconciliation_enabled": False}):
        assert off.get(RUNS, headers=who("fo1")).status_code == 404


def test_the_mock_source_matches_every_own_capture_and_a_repeat_returns_the_same_run(
        client: TestClient, clock: Clock, db: Database) -> None:
    _capture(client, 1, "lst_1", "pay_tl_1")
    _capture(client, 2, "lst_2", "pay_tl_2")
    clock.now = NOW + timedelta(days=1)
    first = _start(client, 10)
    assert first.status_code == 201, first.text
    run = first.json()
    assert run["source"] == "mock" and run["generation"] == 1 and run["scope"] == "all"
    assert run["counts"] == {"provider_rows": 2, "ledger_rows": 2, "matched": 2, "gaps": 0}
    replay = _start(client, 10)
    assert replay.status_code == 200 and replay.json() == run  # the same key: the stored answer
    again = _start(client, 11)
    assert again.status_code == 200 and again.json()["id"] == run["id"]  # a new key without rerun: the existing run
    rerun = _start(client, 12, rerun=True)
    assert rerun.status_code == 201 and rerun.json()["generation"] == 2
    instant = _start(client, 13, scope="instant")
    assert instant.status_code == 201 and instant.json()["counts"]["provider_rows"] == 0
    assert _kinds(db).count("reconciliation.run") == 2 and _kinds(db).count("reconciliation.rerun") == 1


def test_a_day_that_has_not_ended_is_refused(client: TestClient) -> None:
    answer = _start(client, 1)
    assert answer.status_code == 422 and reason(answer) == "day_not_ended"
    assert _start(client, 2, day=DAY + timedelta(days=3)).status_code == 422


def test_every_gap_kind_is_found(client: TestClient, clock: Clock, db: Database) -> None:
    a = _capture(client, 1, "lst_1", "pay_ok")
    _capture(client, 2, "lst_2", "pay_amount")
    _capture(client, 3, "lst_3", "pay_status_x")
    _capture(client, 4, "lst_4", "pay_refund")
    _capture(client, 5, "lst_5", "pay_silent")  # the provider never reports it
    _capture(client, 6, "lst_6", "pay_dup")
    clock.now = NOW + timedelta(days=1)
    late_order = _capture(client, 7, "lst_7", "pay_late")  # 05 recorded it on 2 Jan
    at = NOW
    fixed = Fixed([
        ProviderRow("pay_ok", a["provider_order_id"], 9_900, "captured", at, "tolet"),
        ProviderRow("pay_amount", None, 1_000, "captured", at, "tolet"),
        ProviderRow("pay_status_x", None, 9_900, "failed", at, "tolet"),
        ProviderRow("pay_refund", None, 9_900, "refunded", at, "tolet", refunded_minor=9_900),
        ProviderRow("pay_dup", None, 9_900, "captured", at, "tolet"),
        ProviderRow("pay_dup", None, 9_900, "captured", at, "tolet"),
        ProviderRow("pay_late", late_order["provider_order_id"], 9_900, "captured", at, "tolet"),
        ProviderRow("pay_unknown", "order_unknown", 5_000, "captured", at, "tolet"),
    ])
    client.app.state.reconciliation_source = fixed  # type: ignore[attr-defined]
    answer = _start(client, 20, scope="tolet")
    assert answer.status_code == 201, answer.text
    run = answer.json()
    assert run["source"] == "fixed"
    assert run["counts"] == {"provider_rows": 8, "ledger_rows": 6, "matched": 1, "gaps": 7}
    found = {(g["kind"], g["payment_ref"]) for g in _gaps(client, run["id"])}
    assert found == {("amount_mismatch", "pay_amount"), ("status_mismatch", "pay_status_x"),
                     ("refund_mismatch", "pay_refund"), ("duplicate_capture", "pay_dup"),
                     ("late_capture", "pay_late"), ("missing_in_ledger", "pay_unknown"),
                     ("missing_at_provider", "pay_silent")}
    amount = _gaps(client, run["id"], kind="amount_mismatch")[0]
    assert amount["provider_amount_minor"] == 1_000 and amount["ledger_amount_minor"] == 9_900
    assert amount["job_or_order_ref"].startswith("tord")
    assert _gaps(client, run["id"], status="explained") == []


def test_explaining_a_gap(client: TestClient, clock: Clock, db: Database) -> None:
    _capture(client, 1, "lst_1", "pay_silent")
    clock.now = NOW + timedelta(days=1)
    client.app.state.reconciliation_source = Fixed()  # type: ignore[attr-defined]
    run = _start(client, 2, scope="tolet").json()
    gap = _gaps(client, run["id"])[0]
    url = f"{API}/operations/reconciliation/gaps/{gap['gap_id']}/explain"
    need = client.post(url, headers=who("fo1"), json={"reason_code": "other"})
    assert need.status_code == 422 and reason(need) == "note_required"
    assert client.post(url, headers=who("fa1"), json={"reason_code": "bank_delay"}).status_code == 403
    done = client.post(url, headers=who("fo1"), json={"reason_code": "bank_delay", "note": "Settles on day 2."})
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "explained" and done.json()["reason_code"] == "bank_delay"
    twice = client.post(url, headers=who("fo1"), json={"reason_code": "bank_delay"})
    assert twice.status_code == 409 and reason(twice) == "gap_already_explained"
    missing = client.post(f"{API}/operations/reconciliation/gaps/gap-none/explain", headers=who("fo1"),
                          json={"reason_code": "bank_delay"})
    assert missing.status_code == 404 and reason(missing) == "gap_not_found"
    assert "reconciliation.gap_explained" in _kinds(db)


def test_who_may_start_and_read(client: TestClient, clock: Clock) -> None:
    clock.now = NOW + timedelta(days=1)
    for name in ("fa1", "au1", "dh7", "io1", "cs1"):
        assert _start(client, 1, who_=name).status_code == 403
    run = _start(client, 2).json()
    for name in ("fo1", "fa1", "au1", "dh7"):
        assert client.get(f"{RUNS}/{run['id']}", headers=who(name)).status_code == 200, name
        assert client.get(RUNS, headers=who(name)).json()["items"][0]["id"] == run["id"]
    other_head = client.get(RUNS, headers=who("dh4"))
    assert other_head.status_code == 403 and reason(other_head) == "department_scope"
    for name in ("io1", "cs1", "pm1"):
        assert client.get(RUNS, headers=who(name)).status_code == 403
    assert client.get(f"{RUNS}/rc-none", headers=who("fo1")).status_code == 404
    assert client.get(RUNS).status_code == 401


def test_without_a_source_a_run_is_unavailable(client: TestClient, clock: Clock) -> None:
    clock.now = NOW + timedelta(days=1)
    client.app.state.reconciliation_source = None  # type: ignore[attr-defined]
    answer = _start(client, 1)
    assert answer.status_code == 503 and reason(answer) == "reconciliation_source_not_configured"
    assert rec.build_source(SimpleNamespace(payment_provider="razorpay")) is None  # no real settlement adapter yet


def test_the_daily_task_runs_yesterday_once(client: TestClient, db: Database) -> None:
    _capture(client, 1, "lst_1", "pay_tl_1")
    settings = make_settings(reconciliation_enabled=True)
    early = datetime(2030, 1, 1, 20, 0, tzinfo=NOW.tzinfo)  # 01:30 IST on 2 Jan: before the hour
    assert rec.daily(db, settings, early) == {"skipped": "before_hour"}
    later = datetime(2030, 1, 1, 21, 0, tzinfo=NOW.tzinfo)  # 02:30 IST
    first = rec.daily(db, settings, later)
    assert first["created"] is True and first["gaps"] == 0
    assert rec.daily(db, settings, later + timedelta(hours=1))["created"] is False
    with db.session_factory() as session:
        runs = list(session.scalars(select(ReconciliationRun)))
        assert [(r.business_date, r.scope, r.created_by) for r in runs] == [("2030-01-01", "all", "system:scheduler")]
        assert session.scalar(select(ReconciliationGap)) is None
