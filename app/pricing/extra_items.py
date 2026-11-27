"""T-M3 (rule C2, handover v1.21 10E; contract E-80): the SERVER-PRICED list of extra-work items.

The partner picks an item and a quantity; the server sets every price from this list. The partner never sends an amount and
there is no free-form item in the MVP: work that is not on the list is not available. All amounts are **TEST DATA** (paise,
before GST) until the owner supplies the real list; they are provisional (`price_status: provisional`) and appear
nowhere in a screen as a constant: the apps read them from `GET /worker/jobs/{id}/extra-work` (`catalogue[]`).

Changing the list (a price, an item) is a versioned owner decision: bump `ITEM_LIST_VERSION`."""

from dataclasses import dataclass

ITEM_LIST_VERSION = "extra-items-test-v1"
PRICE_STATUS = "provisional"
MAX_QUANTITY = 20
MAX_LINES_PER_PROPOSAL = 5


@dataclass(frozen=True)
class ExtraItem:
    id: str
    name: str
    unit: str
    amount_minor: int  # per unit, before GST (TEST DATA)


EXTRA_WORK_ITEMS: dict[str, ExtraItem] = {item.id: item for item in (
    ExtraItem("extra-mirror-polish", "Mirror and glass polishing", "per piece", 12_000),
    ExtraItem("extra-tile-grout", "Tile grout deep clean", "per square metre", 8_000),
    ExtraItem("extra-exhaust-fan", "Exhaust fan cleaning", "per fan", 15_000),
    ExtraItem("extra-limescale", "Heavy limescale removal", "per fixture", 10_000),
    ExtraItem("extra-balcony-door", "Balcony door track cleaning", "per door", 9_000),
)}


def catalogue() -> list[dict[str, object]]:
    """The list as the apps read it (E-80 GET `catalogue[]`)."""
    return [{"catalogue_item_id": i.id, "name": i.name, "unit": i.unit, "amount_minor": i.amount_minor,
             "price_status": PRICE_STATUS} for i in EXTRA_WORK_ITEMS.values()]
