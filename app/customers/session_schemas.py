"""`POST /api/v1/customer/session` contract (Module 55E-2).

The request may carry only the customer's `name`, used solely when a new
account is created. Everything identifying — customer id, provider, UID,
phone, role, active — is server-owned (`extra="forbid"`: 422)."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from app.customers.models import Customer

CustomerName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class CustomerSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Required to create a new account; ignored for an existing one.
    name: CustomerName | None = None
    # Contract 17.3 (additive): a referral code, read only when this call creates the account and referrals are on.
    referral_code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16)] | None = None


class SessionCustomer(BaseModel):
    """The signed-in customer's own account: its id (the reference the app
    already uses), name and verified phone (null for dev accounts). No UID,
    provider, token or claim."""

    id: str
    name: str
    phone_e164: str | None


class CustomerSessionResponse(BaseModel):
    customer: SessionCustomer

    @classmethod
    def from_customer(cls, customer: Customer) -> "CustomerSessionResponse":
        return cls(customer=SessionCustomer(id=customer.id, name=customer.name, phone_e164=customer.phone_e164))
