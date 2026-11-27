"""Authenticated worker identity and the pluggable provider boundary.

Production authentication (OTP / identity provider) is NOT implemented. It
will be added later as another `AuthProvider`; routes depend only on
`get_current_worker`, so they will not change.
"""

from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict


class WorkforceType(StrEnum):
    """Mirrors the Worker App's `WorkforceType` (employee / vendorWorker)."""

    EMPLOYEE = "employee"
    VENDOR_WORKER = "vendor_worker"


class AuthenticatedWorker(BaseModel):
    model_config = ConfigDict(frozen=True)

    worker_id: str
    workforce_type: WorkforceType


class AuthProvider(Protocol):
    def authenticate(self, token: str) -> AuthenticatedWorker | None:
        """Return the worker for a valid bearer token, or None if invalid."""
        ...
