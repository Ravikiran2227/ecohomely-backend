"""The predefined app placement slots for dynamic content (handover v1.32 10P item 4; NEW / RECONSTRUCTED, CR-T85).
Code-defined: a new slot is a code change together with the app screen that shows it (a Session A / developer item).
`max_items`: how many published items the public read returns for the slot."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Slot:
    code: str
    app: str  # customer | partner
    label: str
    max_items: int
    types: tuple[str, ...]


SLOTS: dict[str, Slot] = {s.code: s for s in (
    Slot("customer_home_hero", "customer", "Customer app home, top banner", 3, ("banner", "offer")),
    Slot("customer_home_strip", "customer", "Customer app home, strip under services", 5,
         ("banner", "offer", "announcement")),
    Slot("customer_booking_done", "customer", "Customer app, after a booking", 1, ("banner", "announcement")),
    Slot("partner_home_banner", "partner", "Partner app home, top banner", 3, ("banner", "announcement")),
)}
