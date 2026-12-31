"""Admin-set prices, discounts and offers reach the quote and the offers list."""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.db.session import Database
from app.instant_settings.models import InstantSetting
from app.instant_settings.service import InstantSettings
from tests.test_pricing_quote import CUSTOMER, QUOTE, _client


@pytest.fixture
def client(seeded_database: Database) -> Iterator[TestClient]:
    yield from _client(seeded_database, instant_pricing_enabled=True, bathroom_cleaning_customer_enabled=True)


def test_unknown_package_is_refused() -> None:
    with pytest.raises(ValidationError):
        InstantSettings(prices={"nope": {"base_minor": 1000}})


def test_saved_price_and_first_booking_discount_reach_the_quote(client: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session:
        session.add(InstantSetting(id=1, version=1, updated_by="t", updated_at=datetime.now(UTC), data={
            "prices": {"bathroom-basic": {"base_minor": 60_000, "additional_unit_minor": 60_000}}}))
        session.commit()
    body = client.get(QUOTE, headers=CUSTOMER, params={"package_id": "bathroom-basic", "quantity": 1}).json()
    # 60,000 less the 30% first-booking discount, then 18% GST
    assert (body["discount_minor"], body["subtotal_minor"], body["total_minor"]) == (18_000, 42_000, 49_560)
    assert body["advance_minor"] + body["balance_minor"] == body["total_minor"]


def test_password_only_staff_sign_in_is_off_by_default_and_only_for_the_development_project() -> None:
    from tests.conftest import make_settings

    firebase = {"staff_auth_provider": "firebase", "staff_password_only_enabled": True}
    assert make_settings().staff_password_only_enabled is False
    assert make_settings(staff_firebase_project_id="ecohomely-dev-4e198", **firebase).staff_password_only_enabled
    with pytest.raises(ValueError):
        make_settings(staff_firebase_project_id="some-other-project", **firebase)
    with pytest.raises(ValueError):
        make_settings(app_env="production", staff_firebase_project_id="ecohomely-app", **firebase)


def test_single_admin_setting_is_only_for_the_development_project() -> None:
    from tests.conftest import make_settings

    firebase = {"staff_auth_provider": "firebase", "staff_single_admin_enabled": True}
    assert make_settings().staff_single_admin_enabled is False
    assert make_settings(staff_firebase_project_id="ecohomely-dev-4e198", **firebase).staff_single_admin_enabled
    with pytest.raises(ValueError):
        make_settings(staff_firebase_project_id="some-other-project", **firebase)
