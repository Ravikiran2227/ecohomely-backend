"""The Instant price book (contract v1, Cycle 1) — code-defined, keyed by
package id AND version (`app/packages/catalog.py`), so a price belongs to the
exact package definition it was set for. Money is integer minor units
(paise) plus an ISO 4217 currency, never a float.

!!! PROVISIONAL PLACEHOLDERS !!!
Basic (Rs 499) and Full Deep (Rs 699) per bathroom are the Owner's prices
(2026-12-22). Heavy-duty is a development placeholder, and the book stays
"provisional" until the GST rate is confirmed. A placeholder is NOT an approved
price. They exist only so the Customer App can build and test the price
display and quote flow. Replace them with the Owner's price book (as
`status="final"`) before any customer sees a price. `Settings` refuses
`INSTANT_PRICING_ENABLED=true` with any provisional price when
APP_ENV=production.

GST: the rate comes from `INSTANT_GST_RATE_BPS` (basis points, default 1800
= 18%); amounts here are exclusive of GST. GST is rounded half-up to the
paisa: round(subtotal * bps / 10000)."""

from dataclasses import dataclass
from typing import Literal

PriceStatus = Literal["provisional", "final"]
CURRENCY = "INR"
# Cycle 2: the identity of this price book, frozen on every priced job
# (`jobs.price_book_version`). Change it whenever any entry changes.
PRICE_BOOK_VERSION = "instant-v2"


@dataclass(frozen=True)
class PackagePriceEntry:
    package_id: str
    version: int
    currency: str
    # The first unit, exclusive of GST.
    base_minor: int
    # Each further unit. None: no additional-unit price (quantity 1 only).
    additional_unit_minor: int | None
    status: PriceStatus


# PROVISIONAL PLACEHOLDERS — not Owner-approved prices (see the module docstring).
PRICE_BOOK: tuple[PackagePriceEntry, ...] = (
    PackagePriceEntry("bathroom-basic", 1, CURRENCY, 49_900, 49_900, "provisional"),
    PackagePriceEntry("bathroom-full-deep", 1, CURRENCY, 69_900, 69_900, "provisional"),
    PackagePriceEntry("bathroom-heavy-duty", 1, CURRENCY, 149_900, None, "provisional"),
)


@dataclass(frozen=True)
class Quote:
    package_id: str
    package_version: int
    quantity: int
    subtotal_minor: int
    gst_minor: int
    total_minor: int
    currency: str
    price_status: PriceStatus
    # Cycle 2: the GST rate applied (frozen on the job); not in the quote response.
    gst_rate_bps: int = 0
    # T-M1b (contract E-37, split rule `50_50_v1`): the advance paid at booking and the balance paid after the scope
    # is confirmed. advance + balance == total always; the odd paisa goes to the advance.
    advance_minor: int = 0
    balance_minor: int = 0


def _all(entries: tuple[PackagePriceEntry, ...] | None) -> tuple[PackagePriceEntry, ...]:
    # Read at call time (not bound as a default), so tests can swap the book.
    return PRICE_BOOK if entries is None else entries


def price_for(package_id: str, version: int,
              entries: tuple[PackagePriceEntry, ...] | None = None) -> PackagePriceEntry | None:
    return next((e for e in _all(entries) if e.package_id == package_id and e.version == version), None)


def has_provisional_prices(entries: tuple[PackagePriceEntry, ...] | None = None) -> bool:
    return any(e.status != "final" for e in _all(entries))


def gst_minor(subtotal_minor: int, gst_rate_bps: int) -> int:
    """Round-half-up of subtotal x bps / 10000, in integers only."""
    return (subtotal_minor * gst_rate_bps * 2 + 10_000) // 20_000


def subtotal_minor(entry: PackagePriceEntry, quantity: int) -> int:
    """First unit plus the additional-unit price for each further unit. The
    caller has checked 1 <= quantity <= the package's maximum."""
    if quantity == 1:
        return entry.base_minor
    if entry.additional_unit_minor is None:
        raise ValueError(f"{entry.package_id} v{entry.version} has no additional-unit price.")
    return entry.base_minor + (quantity - 1) * entry.additional_unit_minor


SPLIT_RULE = "50_50_v1"


def split_minor(total_minor: int) -> tuple[int, int]:
    """(advance, balance) of `total_minor`: advance = ceil(total / 2), balance = total - advance."""
    advance = (total_minor + 1) // 2
    return advance, total_minor - advance


def quote(entry: PackagePriceEntry, quantity: int, gst_rate_bps: int) -> Quote:
    subtotal = subtotal_minor(entry, quantity)
    gst = gst_minor(subtotal, gst_rate_bps)
    advance, balance = split_minor(subtotal + gst)
    return Quote(advance_minor=advance, balance_minor=balance, package_id=entry.package_id, package_version=entry.version, quantity=quantity,
                 subtotal_minor=subtotal, gst_minor=gst, total_minor=subtotal + gst, currency=entry.currency,
                 price_status=entry.status, gst_rate_bps=gst_rate_bps)
