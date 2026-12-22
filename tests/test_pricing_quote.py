"""Instant contract v1: catalog package prices and `GET /customer/quote`,
behind INSTANT_PRICING_ENABLED (off by default). Prices are the PROVISIONAL
placeholders of `app/pricing/price_book.py` (or test-swapped books)."""

import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.db.session import Database
from app.main import create_app
from app.packages import catalog
from app.pricing import price_book
from app.pricing.price_book import PackagePriceEntry, gst_minor
from tests.conftest import bearer, make_settings, production_settings

CUSTOMER = bearer("dev-customer-account:cust-1001")
WORKER = bearer("dev:w-1001:vendor_worker")
CATALOG = "/api/v1/customer/catalog"
QUOTE = "/api/v1/customer/quote"


def _client(db: Database, **settings: Any) -> Iterator[TestClient]:
    app = create_app(make_settings(**settings), database=db, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def default(seeded_database: Database) -> Iterator[TestClient]:
    yield from _client(seeded_database)


@pytest.fixture
def packages_only(seeded_database: Database) -> Iterator[TestClient]:
    yield from _client(seeded_database, bathroom_cleaning_customer_enabled=True)


@pytest.fixture
def priced(seeded_database: Database) -> Iterator[TestClient]:
    yield from _client(seeded_database, bathroom_cleaning_customer_enabled=True, instant_pricing_enabled=True)


def _details(response: Any) -> list[dict[str, Any]]:
    assert response.status_code == 422, response.text
    return response.json()["error"]["details"]


# --- Flags ---------------------------------------------------------------------------------------------


def test_flags_default_off() -> None:
    settings = make_settings()
    assert settings.instant_pricing_enabled is False
    assert settings.instant_gst_rate_bps == 1800


@pytest.mark.parametrize("bps", [-1, 10001])
def test_gst_rate_is_bounded(bps: int) -> None:
    with pytest.raises(ValidationError):
        make_settings(instant_gst_rate_bps=bps)


def test_production_refuses_provisional_prices() -> None:
    with pytest.raises(ValidationError, match="PROVISIONAL"):
        production_settings(instant_pricing_enabled=True)
    assert production_settings().instant_pricing_enabled is False  # off: production unchanged


def test_production_accepts_a_final_price_book(monkeypatch: pytest.MonkeyPatch) -> None:
    final = tuple(dataclasses.replace(e, status="final") for e in price_book.PRICE_BOOK)
    monkeypatch.setattr(price_book, "PRICE_BOOK", final)
    assert production_settings(instant_pricing_enabled=True).instant_pricing_enabled is True


def test_create_app_refuses_provisional_prices_in_production_too(monkeypatch: pytest.MonkeyPatch) -> None:
    # Defence in depth: settings built while the book was final, app built after it changed.
    final = tuple(dataclasses.replace(e, status="final") for e in price_book.PRICE_BOOK)
    monkeypatch.setattr(price_book, "PRICE_BOOK", final)
    settings = production_settings(instant_pricing_enabled=True)
    monkeypatch.setattr(price_book, "PRICE_BOOK", tuple(dataclasses.replace(e, status="provisional") for e in final))
    with pytest.raises(RuntimeError, match="PROVISIONAL"):
        create_app(settings, database=Database("sqlite://"))


def test_the_price_book_is_marked_provisional_and_covers_every_package_version() -> None:
    assert price_book.has_provisional_prices()
    assert all(e.status == "provisional" and e.currency == "INR" for e in price_book.PRICE_BOOK)
    for version in catalog.PACKAGE_VERSIONS:
        assert price_book.price_for(version.package_id, version.version) is not None


# --- Flag off: unchanged ---------------------------------------------------------------------------------


def test_flag_off_catalog_has_no_price(packages_only: TestClient, default: TestClient) -> None:
    body = packages_only.get(CATALOG, headers=CUSTOMER).json()
    assert body["packages"] and all("price" not in p for p in body["packages"])
    assert "packages" not in default.get(CATALOG, headers=CUSTOMER).json()


def test_flag_off_catalog_is_byte_identical(seeded_database: Database) -> None:
    def raw(**settings: Any) -> bytes:
        for client in _client(seeded_database, bathroom_cleaning_customer_enabled=True, **settings):
            return client.get(CATALOG, headers=CUSTOMER).content
        raise AssertionError

    assert raw() == raw(instant_pricing_enabled=False)


def test_flag_off_quote_route_does_not_exist(packages_only: TestClient) -> None:
    response = packages_only.get(QUOTE, headers=CUSTOMER, params={"package_id": "bathroom-basic", "quantity": 1})
    assert response.status_code == 404
    unknown = packages_only.get("/api/v1/customer/no-such-route", headers=CUSTOMER)
    assert response.json() == unknown.json()


# --- Flag on ---------------------------------------------------------------------------------------------


def test_flag_on_catalog_prices_each_package(priced: TestClient) -> None:
    packages = {p["id"]: p for p in priced.get(CATALOG, headers=CUSTOMER).json()["packages"]}
    assert packages["bathroom-full-deep"]["price"] == {
        "currency": "INR", "base_minor": 69_900, "additional_unit_minor": 69_900, "gst_rate_bps": 1800,
        "status": "provisional",
    }
    assert all(p["price"]["status"] == "provisional" for p in packages.values())


def test_flag_on_without_launched_packages_catalog_is_unchanged(seeded_database: Database,
                                                                default: TestClient) -> None:
    for client in _client(seeded_database, instant_pricing_enabled=True):
        assert client.get(CATALOG, headers=CUSTOMER).json() == default.get(CATALOG, headers=CUSTOMER).json()


def test_quote(priced: TestClient) -> None:
    response = priced.get(QUOTE, headers=CUSTOMER, params={"package_id": "bathroom-full-deep", "quantity": 1})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "package_id": "bathroom-full-deep", "package_version": 1, "quantity": 1, "subtotal_minor": 69_900,
        "gst_minor": 12_582, "total_minor": 82_482, "currency": "INR", "price_status": "provisional",
        # T-M1b (contract E-37): the 50/50 split, advance = ceil(total / 2), frozen on the job at booking
        "advance_minor": 41_241, "balance_minor": 41_241, "split_rule": "50_50_v1",
    }


def test_quote_uses_the_configured_gst_rate(seeded_database: Database) -> None:
    for client in _client(seeded_database, bathroom_cleaning_customer_enabled=True, instant_pricing_enabled=True,
                          instant_gst_rate_bps=500):
        body = client.get(QUOTE, headers=CUSTOMER, params={"package_id": "bathroom-basic", "quantity": 1}).json()
        assert (body["subtotal_minor"], body["gst_minor"], body["total_minor"]) == (49_900, 2_495, 52_395)
        price = client.get(CATALOG, headers=CUSTOMER).json()["packages"][0]["price"]
        assert price["gst_rate_bps"] == 500


def test_quote_needs_a_customer(priced: TestClient) -> None:
    params = {"package_id": "bathroom-basic", "quantity": 1}
    assert priced.get(QUOTE, params=params).status_code == 401
    assert priced.get(QUOTE, headers=WORKER, params=params).status_code in (401, 403)


@pytest.mark.parametrize(("params", "loc", "kind"), [
    ({"package_id": "nope", "quantity": 1}, "package_id", "package_unknown"),
    ({"package_id": "bathroom-basic", "quantity": 6}, "quantity", "quantity_out_of_range"),
])
def test_quote_validation_mirrors_booking(priced: TestClient, params: dict[str, Any], loc: str, kind: str) -> None:
    [detail] = _details(priced.get(QUOTE, headers=CUSTOMER, params=params))
    assert (detail["loc"], detail["type"]) == (["query", loc], kind)
    assert detail["msg"]


@pytest.mark.parametrize("params", [{"package_id": "bathroom-basic", "quantity": 0},
                                    {"package_id": "bathroom-basic"}, {"quantity": 1},
                                    {"package_id": "bathroom-basic", "quantity": "x"}])
def test_quote_schema_validation(priced: TestClient, params: dict[str, Any]) -> None:
    assert _details(priced.get(QUOTE, headers=CUSTOMER, params=params))


def test_quote_of_an_unlaunched_service_is_unknown(seeded_database: Database) -> None:
    for client in _client(seeded_database, instant_pricing_enabled=True):
        details = _details(client.get(QUOTE, headers=CUSTOMER, params={"package_id": "bathroom-basic",
                                                                       "quantity": 1}))
        assert details[0]["type"] == "package_unknown"


def test_quote_of_an_inactive_package(priced: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "PACKAGE_VERSIONS", tuple(
        dataclasses.replace(v, active=False) if v.package_id == "bathroom-basic" else v
        for v in catalog.PACKAGE_VERSIONS))
    details = _details(priced.get(QUOTE, headers=CUSTOMER, params={"package_id": "bathroom-basic", "quantity": 1}))
    assert details[0]["type"] == "package_inactive"


def test_quote_without_a_price(priced: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(price_book, "PRICE_BOOK", ())
    details = _details(priced.get(QUOTE, headers=CUSTOMER, params={"package_id": "bathroom-basic", "quantity": 1}))
    assert details[0]["type"] == "price_unavailable"


def test_quote_with_additional_units(priced: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "PACKAGE_VERSIONS", tuple(
        dataclasses.replace(v, additional_unit_minutes=45, maximum_quantity=3) if v.package_id == "bathroom-basic"
        else v for v in catalog.PACKAGE_VERSIONS))
    monkeypatch.setattr(price_book, "PRICE_BOOK", (PackagePriceEntry("bathroom-basic", 1, "INR", 49_900, 30_000,
                                                                     "provisional"),))
    body = priced.get(QUOTE, headers=CUSTOMER, params={"package_id": "bathroom-basic", "quantity": 3}).json()
    assert (body["quantity"], body["subtotal_minor"]) == (3, 109_900)
    assert body["gst_minor"] == 19_782 and body["total_minor"] == 129_682


# --- Rounding --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("subtotal", "bps", "expected"), [
    (0, 1800, 0), (1, 1800, 0), (3, 1800, 1),  # 0.18 -> 0, 0.54 -> 1
    (25, 1800, 5),  # 4.5 -> 5 (half up)
    (50, 500, 3),  # 2.5 -> 3 (half up, not banker's)
    (99_900, 1800, 17_982), (10_000, 0, 0), (10_000, 10000, 10_000),
])
def test_gst_rounds_half_up(subtotal: int, bps: int, expected: int) -> None:
    assert gst_minor(subtotal, bps) == expected
