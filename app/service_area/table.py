"""T-B1: load the per-pincode status table from the owner's area list.

Source: `00_PROJECT_DOCUMENTATION/VIZAG_SERVICE_AREAS_v1.csv` (57 areas,
35 pincodes). The file is read as bytes and its SHA-256 is compared with the
expected value BEFORE anything is parsed; a different file is refused, so a
silent edit can never change who is served (register v1.4 records the hash).

Mapping (handover 10B, "Pincode service areas"):

- Regular: the CSV's `regular_status` per pincode (Live everywhere).
- Instant at launch: Wave 1 -> Pilot; Wave 2 and Wave 3 -> Not served until
  promoted with a second approval (`status.py`).
- Instant promotion is BLOCKED for 531173 (Pendurthi), 530011 (Scindia) and
  531019 (Parvada) until the owner confirms them (`INSTANT_PROMOTION_BLOCKED`).
- One zone per pincode (Q8): the zone most areas of that pincode carry
  (530003 -> Central although Chinna Waltair is labelled Beach & East). A tie,
  a pincode with two different waves or with two different Regular statuses is
  refused rather than guessed.
- An area with two pincodes ("530016 / 530004") counts for both.

Seeding is an audited, one-time initial load: it refuses to run when the
table already holds rows, so it can never overwrite a governed status."""

import csv
import hashlib
import io
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.service_area.status_models import (
    AreaStatus, AuditEvent, Product, ServiceAreaAuditEvent, ServiceAreaPincode,
)

# SHA-256 of VIZAG_SERVICE_AREAS_v1.csv after the Q8 zone edit (register v1.4; handover 10B: "32FA88F2...").
VIZAG_SERVICE_AREAS_V1_SHA256 = "32fa88f2b5e97a69b80256503cf23d157fdc7cd3aaeebc9ccfa8b1f4e5c3eb50"
CITY_ID = "visakhapatnam"
# Owner has not confirmed these pincodes: Regular stays Live, Instant promotion is blocked.
INSTANT_PROMOTION_BLOCKED = frozenset({"531173", "530011", "531019"})
HEADER = ["area", "proposed_zone", "pincode", "regular_status", "instant_wave", "notes"]
PINCODE = re.compile(r"[1-9][0-9]{5}")
REGULAR_STATUSES = {"Live": AreaStatus.LIVE, "Pilot": AreaStatus.PILOT, "Waitlist": AreaStatus.WAITLIST,
                    "Not served": AreaStatus.NOT_SERVED}
# Instant at launch, by wave. Waves 2 and 3 stay Not served until promoted with second approval.
INSTANT_LAUNCH = {"Wave 1": AreaStatus.PILOT, "Wave 2": AreaStatus.NOT_SERVED, "Wave 3": AreaStatus.NOT_SERVED}


class ServiceAreaTableError(ValueError):
    """The area list is missing, changed, or not valid."""


@dataclass(frozen=True)
class PincodeRow:
    pincode: str
    zone: str
    regular_status: AreaStatus
    instant_status: AreaStatus
    instant_promotion_blocked: bool
    areas: tuple[str, ...]


@dataclass(frozen=True)
class ServiceAreaTable:
    sha256: str
    area_count: int
    rows: tuple[PincodeRow, ...]


def _pincodes(cell: str, where: str) -> list[str]:
    parts = [p.strip() for p in cell.split("/")]
    if not parts or any(not PINCODE.fullmatch(p) for p in parts) or len(set(parts)) != len(parts):
        raise ServiceAreaTableError(f"{where}: pincode must be one or more distinct 6-digit codes joined by '/'")
    return parts


def load_service_area_table(path: str | Path, expected_sha256: str = VIZAG_SERVICE_AREAS_V1_SHA256) -> ServiceAreaTable:
    """Reads, hash-checks and validates the area list. Reads nothing else."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        raise ServiceAreaTableError(f"the area list cannot be read: {path}") from None
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha256.strip().lower():
        raise ServiceAreaTableError("the area list's SHA-256 does not match the expected value; refusing to load")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ServiceAreaTableError("the area list is not valid UTF-8") from None
    reader = csv.reader(io.StringIO(text, newline=""))
    records = list(reader)
    if not records or records[0] != HEADER:
        raise ServiceAreaTableError(f"the area list header must be exactly: {','.join(HEADER)}")

    zones: dict[str, Counter[str]] = defaultdict(Counter)
    regular: dict[str, set[AreaStatus]] = defaultdict(set)
    waves: dict[str, set[str]] = defaultdict(set)
    areas: dict[str, list[str]] = defaultdict(list)
    first_seen: dict[str, int] = {}
    area_count = 0
    for line, record in enumerate(records[1:], start=2):
        if not any(cell.strip() for cell in record):
            continue
        where = f"line {line}"
        if len(record) != len(HEADER):
            raise ServiceAreaTableError(f"{where}: expected {len(HEADER)} columns, found {len(record)}")
        area, zone, pincode_cell, regular_cell, wave, _notes = (cell.strip() for cell in record)
        if not area or not zone:
            raise ServiceAreaTableError(f"{where}: area and proposed_zone are required")
        if regular_cell not in REGULAR_STATUSES:
            raise ServiceAreaTableError(f"{where}: unknown regular_status '{regular_cell}'")
        if wave not in INSTANT_LAUNCH:
            raise ServiceAreaTableError(f"{where}: unknown instant_wave '{wave}'")
        area_count += 1
        for pincode in _pincodes(pincode_cell, where):
            first_seen.setdefault(pincode, len(first_seen))
            zones[pincode][zone] += 1
            regular[pincode].add(REGULAR_STATUSES[regular_cell])
            waves[pincode].add(wave)
            areas[pincode].append(area)
    if not first_seen:
        raise ServiceAreaTableError("the area list holds no areas")

    rows = []
    for pincode in sorted(first_seen):
        ranked = zones[pincode].most_common()
        if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
            raise ServiceAreaTableError(f"pincode {pincode}: its areas tie between zones "
                                        f"{ranked[0][0]} and {ranked[1][0]}; one zone per pincode is required")
        if len(regular[pincode]) != 1:
            raise ServiceAreaTableError(f"pincode {pincode}: its areas have different Regular statuses")
        if len(waves[pincode]) != 1:
            raise ServiceAreaTableError(f"pincode {pincode}: its areas have different Instant waves")
        instant = INSTANT_LAUNCH[next(iter(waves[pincode]))]
        blocked = pincode in INSTANT_PROMOTION_BLOCKED
        if blocked and instant is not AreaStatus.NOT_SERVED:
            raise ServiceAreaTableError(f"pincode {pincode} is blocked from Instant promotion but would launch as "
                                        f"{instant.value}")
        rows.append(PincodeRow(pincode=pincode, zone=ranked[0][0], regular_status=next(iter(regular[pincode])),
                               instant_status=instant, instant_promotion_blocked=blocked,
                               areas=tuple(areas[pincode])))
    missing = sorted(INSTANT_PROMOTION_BLOCKED - {r.pincode for r in rows})
    if missing:
        raise ServiceAreaTableError(f"blocked pincode(s) not in the area list: {', '.join(missing)}")
    return ServiceAreaTable(sha256=actual, area_count=area_count, rows=tuple(rows))


def seed_service_area_table(db: Session, table: ServiceAreaTable, *, actor: str, now: datetime,
                            city_id: str = CITY_ID) -> int:
    """Initial, audited load. Refuses when the table already has rows.
    Returns the number of pincodes inserted. The caller commits."""
    actor = (actor or "").strip()
    if not actor:
        raise ApiError(ErrorCode.VALIDATION, "The actor is required.", details={"reason": "actor_required"})
    if db.scalar(select(func.count()).select_from(ServiceAreaPincode)):
        raise ApiError(ErrorCode.CONFLICT, "The service-area table already holds pincodes; it is seeded once.",
                       details={"reason": "already_seeded"})
    for row in table.rows:
        db.add(ServiceAreaPincode(pincode=row.pincode, city_id=city_id, zone=row.zone,
                                  regular_status=row.regular_status.value, instant_status=row.instant_status.value,
                                  instant_promotion_blocked=row.instant_promotion_blocked,
                                  area_names=list(dict.fromkeys(row.areas))))
    db.flush()
    note = f"initial load from the area list, SHA-256 {table.sha256}"
    for row in table.rows:
        for product, status in ((Product.REGULAR, row.regular_status), (Product.INSTANT, row.instant_status)):
            db.add(ServiceAreaAuditEvent(event_type=AuditEvent.SEEDED.value, pincode=row.pincode,
                                         product=product.value, from_status=None, to_status=status.value,
                                         change_id=None, actor_id=actor, reason=note, created_at=now))
    db.flush()
    return len(table.rows)
