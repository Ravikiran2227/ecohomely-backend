"""T-M2, finding F7 (handover v1.23 10F): `service_area_waitlist` references `customers` with RESTRICT, so the future
two-person customer deletion must delete or anonymise the customer's waitlist rows.

- Every foreign key to `customers.id` is classified (handled by a named deletion step, or kept pending the retention
  policy); a new unclassified one fails here.
- `erase_waitlist_rows` removes only that customer's rows, after which the waitlist no longer blocks the customer row.
SQLite and the disposable PostgreSQL (`seeded_database`); synthetic data."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select

import app.db.models  # noqa: F401 - registers every model
from app.customers import account_deletion
from app.customers.account_deletion import DELETION_HANDLED, KEPT_PENDING_POLICY, erase_waitlist_rows
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database
from app.service_area.status_models import ServiceAreaWaitlist
from app.service_area.table import load_service_area_table, seed_service_area_table

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"


def test_every_customer_foreign_key_is_classified_for_the_deletion() -> None:
    referencing = {t.name for t in Base.metadata.sorted_tables for fk in t.foreign_keys
                   if fk.column.table.name == "customers"}
    assert referencing == set(DELETION_HANDLED) | set(KEPT_PENDING_POLICY), (
        "classify the new customer reference in app/customers/account_deletion.py")
    assert not set(DELETION_HANDLED) & set(KEPT_PENDING_POLICY)
    for step in DELETION_HANDLED.values():
        assert callable(getattr(account_deletion, step))


def test_the_waitlist_is_handled_and_no_deletion_command_is_enabled() -> None:
    assert DELETION_HANDLED["service_area_waitlist"] == "erase_waitlist_rows"
    assert account_deletion.DELETION_AVAILABLE is False  # the retention policy is still not approved


@pytest.fixture
def waitlisted(seeded_database: Database) -> Database:
    with seeded_database.session_factory() as session, session.begin():
        seed_service_area_table(session, load_service_area_table(CSV), actor="seed-script", now=NOW)
        session.add_all([Customer(id="cust-f7a", name="F7 A", active=True),
                         Customer(id="cust-f7b", name="F7 B", active=True)])
        session.flush()
        for n, (customer, pincode, product) in enumerate([("cust-f7a", "530001", "instant"),
                                                          ("cust-f7a", "530002", "regular"),
                                                          ("cust-f7b", "530001", "instant")]):
            session.add(ServiceAreaWaitlist(pincode=pincode, product=product, customer_id=customer,
                                            consent_channel="app", consent_purpose="service_area_waitlist",
                                            consent_text_version="v1", created_at=NOW))
    return seeded_database


def _count(db: Database, customer_id: str) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(ServiceAreaWaitlist)
                              .where(ServiceAreaWaitlist.customer_id == customer_id)) or 0


def test_the_waitlist_reference_is_restrict_and_not_null() -> None:
    """The reason for F7 (the SQLite test database does not enforce foreign keys, so this is read from the model)."""
    [fk] = [fk for fk in ServiceAreaWaitlist.__table__.foreign_keys if fk.column.table.name == "customers"]
    assert (fk.ondelete, fk.parent.nullable) == ("RESTRICT", False)


def test_erasing_removes_only_that_customers_entries(waitlisted: Database) -> None:
    with waitlisted.session_factory() as session, session.begin():
        assert erase_waitlist_rows(session, "cust-f7a") == 2
        session.execute(delete(Customer).where(Customer.id == "cust-f7a"))  # no longer blocked by the waitlist
    assert _count(waitlisted, "cust-f7a") == 0
    assert _count(waitlisted, "cust-f7b") == 1  # another customer's entry is untouched
    with waitlisted.session_factory() as session:
        assert session.get(Customer, "cust-f7b") is not None


def test_erasing_twice_or_for_a_customer_without_entries_is_harmless(waitlisted: Database) -> None:
    with waitlisted.session_factory() as session, session.begin():
        assert erase_waitlist_rows(session, "cust-nobody") == 0
        assert erase_waitlist_rows(session, "cust-f7b") == 1
        assert erase_waitlist_rows(session, "cust-f7b") == 0
    assert _count(waitlisted, "cust-f7a") == 2
