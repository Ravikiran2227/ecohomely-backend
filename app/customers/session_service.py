"""Customer identity mapping and session bootstrap (Module 55E-2).

Consumes an already VERIFIED identity (`customers.identity`, Module 55E-1);
never sees a token, header or JWT claim.

Lookup is by (`auth_provider`, `auth_subject`) ONLY — the Firebase UID is
authoritative. The phone is never used to find, claim or link a customer:
it matters only when a NEW UID creates an account, where a phone already
held by any customer is a conflict (`PhoneInUse`), because numbers get
recycled and a recycled number must not inherit someone else's account.

    existing UID           → that customer (active: else the Module 54 403);
                             no write — its name and stored phone are kept even
                             if the token's phone has changed
    new UID, phone free    → a new active customer (name required)
    new UID, phone in use  → PhoneInUse (409), nothing written

Races: the partial unique indexes are the final boundary. The insert runs in
a SAVEPOINT; on `IntegrityError` the winner is re-read — same UID → that
customer (idempotent), phone taken by another → PhoneInUse — and anything
else is re-raised, never swallowed.
"""

from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.customers import service
from app.customers.models import AUTH_PROVIDER_FIREBASE, Customer

if TYPE_CHECKING:
    from app.customers.identity import VerifiedCustomerIdentity


class NameRequired(Exception):
    """A new customer account needs the customer's name."""


class PhoneInUse(Exception):
    """A new identity's verified phone already belongs to another customer."""


def find_by_auth_identity(db: Session, provider: str, subject: str) -> Customer | None:
    return db.scalar(select(Customer).where(Customer.auth_provider == provider, Customer.auth_subject == subject))


def _phone_in_use(db: Session, phone: str) -> bool:
    return db.scalar(select(Customer.id).where(Customer.phone_e164 == phone)) is not None


def mapped_customer(db: Session, identity: "VerifiedCustomerIdentity") -> Customer | None:
    """The customer an external identity maps to, if any. Read-only."""
    if identity.provider != AUTH_PROVIDER_FIREBASE:
        return None
    return find_by_auth_identity(db, AUTH_PROVIDER_FIREBASE, identity.subject)


def bootstrap_session(db: Session, identity: "VerifiedCustomerIdentity", name: str | None) -> tuple[Customer, bool]:
    """Returns (customer, created). Raises `NameRequired`, `PhoneInUse`, or the
    Module 54 401/403 `ApiError` (unknown / inactive account).

    Dev identities (Module 54 `dev-customer-account`) are the customer id
    itself: resolved as before, never created or mapped."""
    if identity.provider == "dev":
        return service.load_active_customer(db, identity.subject), False

    existing = mapped_customer(db, identity)
    if existing is not None:
        return service.load_active_customer(db, existing.id), False

    if name is None:
        raise NameRequired
    phone = identity.phone_number
    if phone is not None and _phone_in_use(db, phone):
        # The same UID may have committed its account since the lookup above
        # (a burst of first sessions): idempotent, as in the IntegrityError race.
        winner = mapped_customer(db, identity)
        if winner is not None:
            return service.load_active_customer(db, winner.id), False
        raise PhoneInUse

    customer = Customer(id=f"cust-{uuid4().hex}", name=name, active=True, auth_provider=AUTH_PROVIDER_FIREBASE,
                        auth_subject=identity.subject, phone_e164=phone)
    try:
        with db.begin_nested():  # a concurrent first session fails here, on a unique index
            db.add(customer)
            db.flush()
    except IntegrityError:
        winner = mapped_customer(db, identity)
        if winner is not None:  # the same UID won the race: idempotent
            return service.load_active_customer(db, winner.id), False
        if phone is not None and _phone_in_use(db, phone):  # another UID took the phone first
            raise PhoneInUse from None
        raise  # not an identity race: a genuine integrity failure
    return customer, True
