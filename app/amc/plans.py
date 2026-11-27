"""AMC plans (contract 16.1 E-380a): code-defined, like the price book. A plan names WHAT is booked and HOW OFTEN; it
holds no amount. The per-visit price is the price book's price of the plan's package (`app/pricing/price_book.py`),
frozen on each visit job when the job is created (pay per visit, C7).

!!! PROVISIONAL PLACEHOLDERS !!!
The plans below are development placeholders, not owner-approved plans. `Settings` refuses
CUSTOMER_SUBSCRIPTIONS_ENABLED=true when APP_ENV=production while any plan, or the price of any plan's package, is
provisional (as D7 for prices). Replace them with the owner's plans (`status="final"`) before any customer sees one."""

from dataclasses import dataclass
from typing import Literal

from app.pricing import price_book

Period = Literal["monthly", "quarterly"]
PlanStatus = Literal["provisional", "final"]
# The days of one period. A plan with several visits per period spaces them evenly (period days // visits).
PERIOD_DAYS: dict[str, int] = {"monthly": 30, "quarterly": 91}
MAX_VISITS_PER_PERIOD = 4


@dataclass(frozen=True)
class AmcPlan:
    plan_code: str
    service_id: str
    package_id: str
    package_version: int
    quantity: int
    visits_per_period: int
    period: Period
    status: PlanStatus

    @property
    def interval_days(self) -> int:
        return PERIOD_DAYS[self.period] // self.visits_per_period


# PROVISIONAL PLACEHOLDERS (see the module docstring).
PLANS: tuple[AmcPlan, ...] = (
    AmcPlan("bathroom-basic-monthly", "bathroom cleaning", "bathroom-basic", 1, 1, 1, "monthly", "provisional"),
    AmcPlan("bathroom-deep-quarterly", "bathroom cleaning", "bathroom-full-deep", 1, 1, 1, "quarterly",
            "provisional"),
)


def _all(plans: tuple[AmcPlan, ...] | None) -> tuple[AmcPlan, ...]:
    return PLANS if plans is None else plans  # read at call time, so tests can swap the plans


def plan_for(plan_code: str, plans: tuple[AmcPlan, ...] | None = None) -> AmcPlan | None:
    return next((p for p in _all(plans) if p.plan_code == plan_code), None)


def all_plans(plans: tuple[AmcPlan, ...] | None = None) -> tuple[AmcPlan, ...]:
    return _all(plans)


def per_visit_quote(plan: AmcPlan, gst_rate_bps: int) -> price_book.Quote | None:
    """The price book's quote for one visit of the plan; None = the package has no price (`plan_not_priced`)."""
    entry = price_book.price_for(plan.package_id, plan.package_version)
    return None if entry is None else price_book.quote(entry, plan.quantity, gst_rate_bps)


def has_provisional_plans(plans: tuple[AmcPlan, ...] | None = None) -> bool:
    """True while any plan, or the price of any plan's package, is a placeholder (or missing)."""
    for plan in _all(plans):
        entry = price_book.price_for(plan.package_id, plan.package_version)
        if plan.status != "final" or entry is None or entry.status != "final":
            return True
    return False
