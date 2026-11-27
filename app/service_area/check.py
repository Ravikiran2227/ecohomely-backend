"""The booking-time service-area check (M6), used only when enforcement is
on (`app.state.service_area` is a loaded config; None when off).

A NEW customer booking is accepted only when its pin falls inside the
boundary of an ENABLED pincode whose territory (by code) exists and is
active. Anything else is one 422, `area_not_serviceable`, in the existing
request-validation shape; nothing is created. The booking request, the job
row and `territory_id` (still None; Operations assigns it) are unchanged.

Logs carry the reason and the resolved pincode only — never the
coordinates or the address."""

import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.service_area.config import PincodeEntry, ServiceAreaConfig
from app.territories.models import ServiceTerritory

logger = logging.getLogger(__name__)

AREA_NOT_SERVICEABLE = "area_not_serviceable"


@dataclass(frozen=True)
class ServiceAreaDecision:
    serviceable: bool
    # "accepted", "outside_enabled_pincodes", "territory_missing" or "territory_inactive".
    reason: str
    pincode: str | None


def enabled_pincode_at(config: ServiceAreaConfig, latitude: float, longitude: float) -> PincodeEntry | None:
    """The enabled pincode containing the pin. On a shared edge of two
    enabled pincodes, the lowest pincode (deterministic)."""
    for entry in sorted(config.enabled, key=lambda e: e.pincode):
        if config.areas[entry.pincode].contains(latitude, longitude):
            return entry
    return None


def decide(db: Session, config: ServiceAreaConfig, latitude: float, longitude: float) -> ServiceAreaDecision:
    entry = enabled_pincode_at(config, latitude, longitude)
    if entry is None:
        return ServiceAreaDecision(False, "outside_enabled_pincodes", None)
    active = db.scalar(select(ServiceTerritory.active).where(ServiceTerritory.code == entry.territory_code))
    if active is None:
        return ServiceAreaDecision(False, "territory_missing", entry.pincode)
    if not active:
        return ServiceAreaDecision(False, "territory_inactive", entry.pincode)
    return ServiceAreaDecision(True, "accepted", entry.pincode)


def single_active_territory_at(db: Session, config: ServiceAreaConfig, latitude: float,
                               longitude: float) -> ServiceTerritory | None:
    """Instant contract v1 (`INSTANT_AUTO_TERRITORY`): the one ACTIVE
    territory of the enabled pincodes containing the pin, or None when
    there is none or more than one (e.g. a pin on the shared edge of two
    pincodes of different territories) — Operations then assigns it as
    before. Read-only."""
    codes = {e.territory_code for e in config.enabled if config.areas[e.pincode].contains(latitude, longitude)}
    if not codes:
        return None
    active = list(db.scalars(select(ServiceTerritory).where(ServiceTerritory.code.in_(codes),
                                                            ServiceTerritory.active.is_(True))))
    return active[0] if len(active) == 1 else None


def require_serviceable(db: Session, config: ServiceAreaConfig, latitude: float, longitude: float) -> None:
    decision = decide(db, config, latitude, longitude)
    if decision.serviceable:
        return
    if decision.reason in ("territory_missing", "territory_inactive"):
        # A configuration/operations mismatch Ops must fix; the customer
        # sees the same answer as any other unserved location.
        logger.error("Service area: enabled pincode %s rejected a booking: %s.", decision.pincode, decision.reason)
    else:
        logger.info("Service area: booking rejected: %s.", decision.reason)
    raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details=[{
        "loc": ["body", "location"], "msg": "This location is outside the enabled service area.",
        "type": AREA_NOT_SERVICEABLE}])
