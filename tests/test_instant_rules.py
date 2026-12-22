"""Admin-set Instant money rules: pure unit tests."""

import pytest

from app.instant_rules.rules import InstantRules, booking_discount_minor, cancellation_refund_minor


def test_first_three_bookings_are_discounted():
    rules = InstantRules()
    assert [booking_discount_minor(rules, n, 100_000) for n in range(4)] == [30_000, 20_000, 10_000, 0]
    assert booking_discount_minor(rules, 0, 49_999) == 14_999


def test_refund_keeps_the_admin_percentage():
    assert cancellation_refund_minor(InstantRules(), "accepted", 64_900) == 64_900
    assert cancellation_refund_minor(InstantRules(cancellation_deduction_bps=1000), "en_route", 64_900) == 58_410


@pytest.mark.parametrize("status", ["in_progress", "checklist_completed", "completed", "something_new"])
def test_no_cancellation_once_cleaning_started(status):
    with pytest.raises(ValueError):
        cancellation_refund_minor(InstantRules(), status, 100)


@pytest.mark.parametrize("values", [{"cancellation_deduction_bps": 500}, {"cancellation_deduction_bps": 3100},
                                    {"booking_discounts_bps": (6000,)}])
def test_admin_values_are_bounded(values):
    with pytest.raises(ValueError):
        InstantRules(**values)
