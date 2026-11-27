"""Contract 17.4: the five marketing KPIs (D8) computed by the KPI snapshot from 05 data, their label note, and their
visibility (MK, DH(D8), FO, FA, DH(D7), SA, AU; not other roles, not PA). SQLite, mock payment provider; no network."""

from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from app.marketing.coupons import sync_redemptions
from app.reconciliation import kpis
from tests.conftest import make_settings
from tests.gates_support import NOW, gates_app, who
from tests.test_instant_batch_a import _verify
from tests.test_t_coupons import ON, DISCOUNT, Clock, _book, _live, _validate, clock, db  # noqa: F401 - fixtures

API = "/api/v1"


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:  # noqa: F811
    yield from gates_app(db, tmp_path / "kyc", now=clock, kpi_reports_enabled=True, **ON)
CODES = {"d8.mkt_cac", "d8.mkt_conversion", "d8.mkt_coupon_cost", "d8.mkt_coupon_redemption_rate",
         "d8.mkt_optout_rate"}


def _snapshot(db: Database) -> None:  # noqa: F811
    with db.session_factory() as s, s.begin():
        sync_redemptions(s, NOW)
        kpis.snapshot(s, make_settings(**ON), date(2030, 1, 2), NOW)


def _values(client: TestClient, name: str = "mk1") -> dict[str, tuple]:  # noqa: F811
    answer = client.get(f"{API}/operations/kpis", headers=who(name), params={"department": "D8", "limit": 50})
    assert answer.status_code == 200, answer.text
    items = answer.json()["items"]
    assert all(i["label_note"] == "baseline definition, to be tuned" and i["status"] == "ok" for i in items)
    return {i["kpi_code"]: (i["value"], i["numerator"], i["denominator"]) for i in items}


def test_the_marketing_kpis_from_one_coupon_booking(client: TestClient, db: Database) -> None:  # noqa: F811
    assert CODES <= set(kpis.BY_CODE) and {kpis.BY_CODE[c].department for c in CODES} == {"D8"}
    _live(client)
    _validate(client)
    booked = _book(client).json()
    assert _verify(client, booked["id"], booked["payment"]["provider_order_id"]).status_code == 200
    _snapshot(db)
    values = _values(client)
    assert set(values) == CODES
    assert values["d8.mkt_coupon_cost"] == (float(DISCOUNT), DISCOUNT, None)
    assert values["d8.mkt_cac"] == (float(DISCOUNT), DISCOUNT, 1)  # one new paying customer
    assert values["d8.mkt_coupon_redemption_rate"] == (1.0, 1, 1)
    assert values["d8.mkt_optout_rate"] == (None, 0, 0)  # no campaign sends
    assert values["d8.mkt_conversion"][2] is not None


def test_who_sees_the_marketing_kpis(client: TestClient, db: Database) -> None:  # noqa: F811
    _snapshot(db)
    for name in ("mk1", "dh8", "fo1", "fa1", "dh7", "sa1", "au1"):
        answer = client.get(f"{API}/operations/kpis", headers=who(name), params={"department": "D8"})
        assert answer.status_code == 200 and answer.json()["items"], name
    for name in ("sm1", "cs1", "io1", "dh4"):
        answer = client.get(f"{API}/operations/kpis", headers=who(name), params={"department": "D8"})
        assert answer.status_code == 403, name
