"""Server-side arrival check, mirroring the Worker App's `ArrivalValidator`
and `ArrivalSettings` defaults (150 m radius, 100 m max accuracy)."""

import math

from pydantic import BaseModel, Field

from app.core.errors import ApiError, ErrorCode

ARRIVAL_RADIUS_METERS = 150.0
MAX_ACCEPTABLE_ACCURACY_METERS = 100.0
_EARTH_RADIUS_METERS = 6_371_000.0


class ArrivalRequest(BaseModel):
    """The device location the app already captured for its arrival check."""

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy_meters: float | None = Field(default=None, ge=0)


def meters_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Haversine distance, same formula as the app's `DistanceCalculator`."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * _EARTH_RADIUS_METERS * math.asin(math.sqrt(a))


def validate_arrival(arrival: ArrivalRequest, job_latitude: float, job_longitude: float,
                     radius_meters: float = ARRIVAL_RADIUS_METERS) -> float:
    """Returns the distance to the job, or raises 422 `validation`. T-M2b (contract D3): the radius is the setting
    INSTANT_ARRIVAL_RADIUS_M (default 150 m); outside it only a staff override with a reason works (E-67)."""
    if arrival.accuracy_meters is not None and arrival.accuracy_meters > MAX_ACCEPTABLE_ACCURACY_METERS:
        raise ApiError(
            ErrorCode.VALIDATION,
            "Location accuracy is too low to confirm arrival.",
            details={"reason": "insufficient_accuracy", "accuracy_meters": arrival.accuracy_meters},
        )
    distance = meters_between(arrival.latitude, arrival.longitude, job_latitude, job_longitude)
    if distance > radius_meters:
        raise ApiError(
            ErrorCode.VALIDATION,
            f"You are about {round(distance)} m from the job location.",
            details={"reason": "outside_radius", "distance_meters": round(distance, 1)},
        )
    return distance
