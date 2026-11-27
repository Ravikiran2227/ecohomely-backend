"""T2-M4: the partner fee table (contract S15, FIN-EAR-001). NEW / RECONSTRUCTED.

!!! PROVISIONAL TEST VALUES !!!
Fee amounts are OWNER INPUT. The values below are the sprint pack's test values (MVP_SPRINT_PACK.md section 1: Rs 250
per Instant job, Rs 150 per Regular job), marked `provisional`. `APP_ENV=production` refuses
`INSTANT_PAYOUTS_ENABLED=true` while any entry is provisional (`app/core/config.py`), like provisional prices.

One fixed fee per completed job and booking model (sprint pack section 3: "fixed fee per job"); 05 holds Instant jobs
only, so the Regular entry is listed for completeness and never used here. A follow-up re-clean earns no fee
(OPEN-T2-9). Change `FEE_TABLE_VERSION` whenever an entry changes: every ledger entry stores the version it used."""

from dataclasses import dataclass
from typing import Literal

FeeStatus = Literal["provisional", "final"]

FEE_TABLE_VERSION = "fee-test-v1"
CURRENCY = "INR"


@dataclass(frozen=True)
class FeeEntry:
    model: str  # booking model: instant / regular
    fee_minor: int  # paise
    status: FeeStatus


# PROVISIONAL TEST VALUES - not owner-approved fees (see the module docstring).
FEE_TABLE: tuple[FeeEntry, ...] = (
    FeeEntry("instant", 25_000, "provisional"),
    FeeEntry("regular", 15_000, "provisional"),
)


def fee_for(model: str, entries: tuple[FeeEntry, ...] | None = None) -> FeeEntry | None:
    return next((e for e in (FEE_TABLE if entries is None else entries) if e.model == model), None)


def has_provisional_fees(entries: tuple[FeeEntry, ...] | None = None) -> bool:
    return any(e.status == "provisional" for e in (FEE_TABLE if entries is None else entries))
