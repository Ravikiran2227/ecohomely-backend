"""ANL-RM-001 (contract section 16.4; T2-83/T2-84): the Regular read-model intake `POST /internal/regular/events` and
the Regular KPIs it unlocks. SQLite; the dev service token (Functions emulator); synthetic data only; no network."""

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.session import Database
from app.reconciliation import kpis
from app.reconciliation.models import KpiSnapshot
from app.regular_rm.models import RegularRmBooking, RegularRmEvent
from tests.conftest import bearer, make_settings
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who

ON = {"regular_read_model_enabled": True, "internal_service_auth_provider": "dev", "kpi_reports_enabled": True}
SERVICE = bearer("dev-service:ecohomely-functions")
URL = f"{API}/internal/regular/events"
T0 = NOW - timedelta(hours=3)  # inside the IST week ending 2030-01-02 00:00 IST
SNAP_DAY = date(2030, 1, 2)


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    return seeded_database


@pytest.fixture
def client(db: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", **ON)


def event(booking: str, seq: int, action: str, at: datetime, status: str = "pending", **extra: Any) -> dict[str, Any]:
    body = {"event_id": f"rb-{booking}-{seq}", "schema": 1, "type": f"regular.booking.{action}", "seq": seq,
            "occurred_at": at.isoformat(), "booking_id": booking, "customer_uid": "c-1", "partner_uid": "p-1",
            "status": status, "job_stage": None, "profession": "Plumber", "city": "Visakhapatnam",
            "scheduled_at": (T0 + timedelta(hours=2)).isoformat(), "time_slot_hour": None,
            "booked_at": T0.isoformat(), "price_source": "server", "amount_minor": 50_000,
            "additional_work_minor": None, "total_minor": 50_000, "additional_work_status": None,
            "payment_status": "unpaid", "payment_source": None, "customer_payment_confirmed": False,
            "cancelled_by": None, "cancellation_reason_code": None, "invoice_linked": False,
            "completed_with_otp": False}
    body.update(extra)
    return body


def send(client: TestClient, body: dict[str, Any], key: str | None = None) -> Any:
    return client.post(URL, headers={**SERVICE, "Idempotency-Key": key or body["event_id"]}, json=body)


def test_the_route_is_absent_while_off(db: Database, tmp_path: Path) -> None:
    for off in gates_app(db, tmp_path / "kyc", internal_service_auth_provider="dev"):
        assert send(off, event("b1", 1, "create", T0)).status_code == 404


def test_newest_seq_wins_and_repeats_are_answered_again(client: TestClient, db: Database) -> None:
    created = send(client, event("b1", 1, "create", T0))
    assert created.status_code == 200, created.text
    assert created.json() == {"event_id": "rb-b1-1", "booking_id": "b1", "seq": 1, "applied": True, "stored_seq": 1}
    third = send(client, event("b1", 3, "complete", T0 + timedelta(hours=3), status="completed",
                               payment_status="paid", payment_source="online"))
    assert third.json()["applied"] is True
    late = send(client, event("b1", 2, "accept", T0 + timedelta(minutes=10), status="accepted"))
    assert late.status_code == 200 and (late.json()["applied"], late.json()["stored_seq"]) == (False, 3)
    assert send(client, event("b1", 2, "accept", T0 + timedelta(minutes=10), status="accepted")).json() == late.json()
    other = send(client, event("b1", 2, "accept", T0 + timedelta(minutes=11), status="accepted"))
    assert other.status_code == 409  # the same event id with another body
    with db.session_factory() as s:
        row = s.get(RegularRmBooking, "b1")
        assert (row.seq, row.status, row.payment_source, row.last_action) == (3, "completed", "online", "complete")
        assert [e.action for e in s.scalars(select(RegularRmEvent).order_by(RegularRmEvent.seq))] == [
            "create", "accept", "complete"]


def test_refusals(client: TestClient) -> None:
    good = event("b2", 1, "create", T0)
    assert reason(send(client, good, key="rb-b2-9")) == "key_mismatch"
    assert reason(send(client, {**good, "event_id": "rb-bX-1"}, key="rb-bX-1")) == "event_id_mismatch"
    for extra in ({"phone": "+919000000001"}, {"address": "x"}, {"schema": 2}, {"type": "regular.booking.hide"},
                  {"amount_minor": -1}, {"payment_status": "partial"}, {"occurred_at": "2030-01-01T05:00:00"}):
        assert send(client, {**good, **extra}).status_code == 422, extra
    assert client.post(URL, headers={**who("pm1"), "Idempotency-Key": "rb-b2-1"}, json=good).status_code in (401, 403)
    assert client.post(URL, headers={"Idempotency-Key": "rb-b2-1"}, json=good).status_code == 401
    assert send(client, good).status_code == 200


def _seed_week(client: TestClient) -> None:
    sched = T0 + timedelta(hours=2)
    for b, accept_after, arrive in (("b1", 10, sched - timedelta(minutes=5)), ("b2", 30, sched + timedelta(minutes=20))):
        assert send(client, event(b, 1, "create", T0)).status_code == 200
        send(client, event(b, 2, "accept", T0 + timedelta(minutes=accept_after), status="accepted"))
        send(client, event(b, 3, "arrived", arrive, status="accepted"))
        send(client, event(b, 4, "complete", sched + timedelta(hours=1), status="completed"))
    send(client, event("b3", 1, "create", T0, customer_uid="c-3"))
    send(client, event("b3", 2, "cancel", T0 + timedelta(minutes=5), status="cancelled", customer_uid="c-3",
                       cancelled_by="customer"))
    send(client, event("b4", 1, "create", T0, customer_uid="c-4"))
    send(client, event("b4", 2, "reject", T0 + timedelta(minutes=7), status="rejected", customer_uid="c-4"))


def _snapshot(db: Database, **settings: Any) -> dict[str, KpiSnapshot]:
    with db.session_factory() as s, s.begin():
        kpis.snapshot(s, make_settings(**settings), SNAP_DAY, NOW + timedelta(days=1))
    with db.session_factory() as s:
        return {r.kpi_code: r for r in s.scalars(select(KpiSnapshot)) if r.pincode is None}


def test_the_regular_kpis_from_the_read_model(client: TestClient, db: Database) -> None:
    _seed_week(client)
    v = _snapshot(db, regular_read_model_enabled=True)
    pairs = {code: (v[code].numerator, v[code].denominator) for code in (
        "d2.offer_acceptance_regular", "d3.on_time_rate", "d3.cancellation_rate", "d3.fill_rate", "d1.repeat_rate")}
    assert pairs == {"d2.offer_acceptance_regular": (2, 3), "d3.on_time_rate": (1, 2), "d3.cancellation_rate": (1, 4),
                     "d3.fill_rate": (2, 4), "d1.repeat_rate": (1, 1)}
    tta = v["d3.time_to_assign"]
    assert (tta.value, tta.denominator, tta.status) == (20.0, 2, "ok")
    for code in ("d9.ticket_rate", "d10.dispute_rate"):
        assert (v[code].status, v[code].not_available_reason) == ("not_available", "not_built")


def test_the_regular_kpis_stay_not_available_while_off(client: TestClient, db: Database) -> None:
    _seed_week(client)
    v = _snapshot(db)
    assert (v["d3.on_time_rate"].status, v["d3.on_time_rate"].not_available_reason) == (
        "not_available", "read_model_missing")


def test_the_definitions_follow_the_switch(client: TestClient) -> None:
    items = {i["kpi_code"]: i for i in client.get(f"{API}/operations/kpis/definitions", headers=who("pm1"))
             .json()["items"]}
    assert (items["d3.fill_rate"]["computed"], items["d3.fill_rate"]["not_available_reason"]) == (True, None)
