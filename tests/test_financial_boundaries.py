"""Phase 2.8A: the backend's established financial boundaries, as decided —
not new rules. See `docs/phase2_8a_worker_earnings_ledger_proposal.md`.

- R10 / D7 / D8: worker compensation belongs to a backend ledger governed by
  a configurable, approved policy. None is approved, so the backend has NO
  earnings, payout, payment, price or ledger data or API. The Worker App
  shows earnings as unavailable.
- R9: a follow-up re-clean is never charged to the customer. No price
  exists, so creating a follow-up copies none (the test promised by the
  Phase 2.4B rules, §8).

Each test fails loudly if such data or an API appears without going
through the owner decisions listed in the proposal.

Instant Cycle 2 (Owner-approved: Migration Batch A, payments, refunds,
frozen booking prices, cancellation with a ZERO fee): exactly the money
fields and routes listed below are approved. Anything else — in particular
worker earnings, payouts, commissions or a ledger (R10/D8, still
undecided) — still fails here. R9 is now checked on the follow-up builder
itself: a re-clean copies no price-bearing field and never gets a payment."""

import ast
import inspect
import re

from sqlalchemy.sql.schema import Column

import app.db.models  # noqa: F401 - registers every table
from app.db.base import Base
from app.jobs.models import Job
from app.main import create_app
from tests.conftest import StubDatabase, make_settings
from tests.production_auth import create_production_app

# Words that would mean money: a price, charge, payment, payout, commission,
# deduction, refund, tax or earnings figure.
FINANCIAL = re.compile(
    r"price|amount|charge|fee\b|fees|gst|tax|payment|payout|commission|deduction|refund|earning|ledger|"
    r"wage|salary|invoice|currency|rupee|paise|minor_units|balance",
    re.IGNORECASE,
)
REASON = ("Financial data needs the owner decisions in docs/phase2_8a_worker_earnings_ledger_proposal.md "
          "(R10/D8: a backend ledger with an approved policy; R9: re-cleans are never charged).")


# Instant Cycle 2 (Owner-approved, docs/instant_cycle2_batch_a_contract.md): customer
# payments for a booking's frozen price, refunds and the (zero) cancellation fee.
APPROVED_TABLES = {"payments", "payment_attempts", "payment_webhook_events", "refunds",
                   # Project-head decision (19 Nov 2026, guard-list item 1): FIN-PAY-006 Regular online payment
                   # orders and their provider events (0052).
                   "regular_payment_orders", "regular_payment_events"}
# Project-head decision (19 Nov 2026, guard-list item 1): the coupon money columns of contract 17.2 (0061). Referrals
# (17.3, 0062) hold no money column: a reward is a coupon row. `value` is a percent or, for `fixed`, paise.
APPROVED_MARKETING_MONEY_COLUMNS = {
    "jobs.discount_minor", "coupon_redemptions.discount_minor", "marketing_coupons.value",
    "marketing_coupons.total_budget_minor", "marketing_coupons.spent_minor", "marketing_coupons.min_order_minor",
}
# Project-head decision (20 Nov 2026, Stage 4 guard item): exactly these money columns of earlier milestones, nothing
# broader: ToLet and subscription orders (S1-T4 0045, S1-T3 0044: amount, currency, provider payment id),
# reconciliation (S1-T5 0046: provider and ledger amounts of a gap, a run's ledger row count) and the Regular read
# model (ANL-RM-001 0048: amount, payment and price status fields, invoice_linked). `reconciliation_gaps.payment_ref`
# (the provider payment id a gap refers to, no amount) added by owner answer the same day.
APPROVED_EARLIER_MONEY_COLUMNS = {
    "tolet_orders.amount_minor", "tolet_orders.currency", "tolet_orders.provider_payment_id",
    "subscription_orders.amount_minor", "subscription_orders.currency", "subscription_orders.provider_payment_id",
    "reconciliation_gaps.provider_amount_minor", "reconciliation_gaps.ledger_amount_minor",
    "reconciliation_gaps.payment_ref", "reconciliation_runs.ledger_rows",
    "regular_rm_bookings.amount_minor", "regular_rm_bookings.payment_status", "regular_rm_bookings.payment_source",
    "regular_rm_bookings.customer_payment_confirmed", "regular_rm_bookings.price_source",
    "regular_rm_bookings.invoice_linked",
}
MARKETING_MONEY = re.compile(r"discount|budget|spent|reward|cashback|voucher", re.IGNORECASE)
# Columns the word check matches that hold NO amount (T harness fix, 20 Nov 2026: who / when the budget was decided and
# the percent-or-fixed enum). Exact names; the test checks they exist and are not numeric.
MARKETING_NON_MONEY_COLUMNS = {"marketing_coupons.budget_decided_at", "marketing_coupons.budget_decided_by",
                               "marketing_coupons.discount_type"}
MARKETING_TABLES = {"marketing_coupons", "coupon_redemptions", "coupon_attempts", "customer_referral_codes",
                    "customer_referrals"}
APPROVED_JOB_COLUMNS = {
    "price_book_version", "price_status", "subtotal_minor", "gst_rate_bps", "gst_minor", "total_minor",
    "price_currency", "cancellation_fee_minor",
    "advance_minor", "balance_minor",  # T-M1b (handover 10G): the 50/50 split frozen with the price
    "discount_minor",  # contract 17.2 (0061), project-head decision 19 Nov 2026 (guard-list item 1)
}
APPROVED_ROUTES = {
    "/api/v1/customer/jobs/{job_id}/payment", "/api/v1/customer/jobs/{job_id}/payment/verify",
    "/api/v1/dev/operations/payments", "/api/v1/dev/operations/payments/{payment_id}",
    "/api/v1/dev/operations/payments/{payment_id}/refunds", "/api/v1/dev/operations/jobs/{job_id}/payment",
    "/api/v1/operations/payments", "/api/v1/operations/payments/{payment_id}",
    "/api/v1/operations/payments/{payment_id}/refunds", "/api/v1/operations/jobs/{job_id}/payment",
}
# Instant Cycle 3 (Owner-approved brief, docs/instant_cycle3_contract.md): the price
# of extra work a worker proposes and the CUSTOMER approves. It is recorded, never
# collected (`charge_status` is always `not_collected`; collection is blocker C3-B2).
APPROVED_EXTRA_WORK_COLUMNS = {"amount_minor", "gst_rate_bps", "gst_minor", "total_minor", "currency",
                               "charge_status",
                               "unit_amount_minor",  # T-M3 (rule C2): the SERVER-priced unit amount of a catalogue line
                               "payment_id"}  # T-M3 (E-81): the `extra` payment order the approved item sits in
# Cycle 2: (customer) prices and payments only — never worker money.
WORKER_MONEY = re.compile(r"payout|commission|deduction|earning|ledger|wage|salary|invoice", re.IGNORECASE)
# T2-M4 (MVP_SPRINT_PACK.md sections 1 and 3, owner-approved 18 Nov 2026; contract S15): the worker earnings ledger
# and weekly payouts at a versioned PROVISIONAL test fee table (production refuses payouts while it is provisional).
# Exactly these tables; their routes exist only with INSTANT_PAYOUTS_ENABLED (checked in tests/test_t2_m4_payouts.py).
APPROVED_WORKER_MONEY_TABLES = {"earning_entries", "payout_holds", "payout_week_closures", "payout_batches",
                                "payout_lines",
                                "payout_hold_proposals",  # T2 (10I, 0041): two-person hold proposal; holds no amount
                                "payout_line_entries",  # T2 (REVIEW_S1 H1, 0043): entry -> line links; holds no amount
                                "refund_requests"}  # T-M3 (contract E-95): a two-person REQUEST to refund; it pays nothing itself

# Owner, 28 Dec 2026: customer tips go to the ECOHOMELY account and on to the partner in full; partners ask to withdraw
# and staff approve and send the money. Routes exist only with INSTANT_WALLET_ENABLED (tests/test_wallet.py).
APPROVED_WALLET_TABLES = {"job_tips", "partner_bank_accounts", "partner_withdrawals"}


def _columns() -> list[tuple[str, Column]]:  # type: ignore[type-arg]
    return [(table.name, column) for table in Base.metadata.tables.values() for column in table.columns]


def test_no_table_or_column_holds_money() -> None:
    """Only the Owner-approved Cycle 2 money exists: the four payment tables
    and the job's frozen price / cancellation fee. Nothing else."""
    tables = {name for name in Base.metadata.tables if FINANCIAL.search(name) and name not in APPROVED_WALLET_TABLES}
    assert tables == APPROVED_TABLES | APPROVED_WORKER_MONEY_TABLES, REASON
    columns = [f"{table}.{column.name}" for table, column in _columns()
               if table not in APPROVED_TABLES | APPROVED_WORKER_MONEY_TABLES | APPROVED_WALLET_TABLES and FINANCIAL.search(column.name)]
    assert set(columns) <= ({f"jobs.{name}" for name in APPROVED_JOB_COLUMNS}
                            | {f"extra_work_items.{name}" for name in APPROVED_EXTRA_WORK_COLUMNS}
                            | APPROVED_EARLIER_MONEY_COLUMNS), REASON
    assert [f"{t}.{c.name}" for t, c in _columns() if t not in APPROVED_WORKER_MONEY_TABLES | APPROVED_WALLET_TABLES
            and f"{t}.{c.name}" not in APPROVED_EARLIER_MONEY_COLUMNS
            and (WORKER_MONEY.search(c.name) or WORKER_MONEY.search(t))] == [], REASON
    # Every approved earlier column must still exist (a stale entry would silently widen the guard).
    assert APPROVED_EARLIER_MONEY_COLUMNS <= {f"{t}.{c.name}" for t, c in _columns()}, REASON
    # Marketing money: exactly the approved coupon columns; no discount / budget / reward column anywhere else, and
    # nothing else in the marketing tables that names money (`value` is listed explicitly above).
    marketing = {f"{t}.{c.name}" for t, c in _columns()
                 if MARKETING_MONEY.search(c.name) or (t in MARKETING_TABLES and c.name.endswith("_minor"))}
    assert (marketing - MARKETING_NON_MONEY_COLUMNS) | {"marketing_coupons.value"} == APPROVED_MARKETING_MONEY_COLUMNS, REASON
    non_money = {f"{t}.{c.name}": c for t, c in _columns() if f"{t}.{c.name}" in MARKETING_NON_MONEY_COLUMNS}
    assert set(non_money) == MARKETING_NON_MONEY_COLUMNS, REASON
    assert [name for name, c in non_money.items() if c.type.python_type.__name__ in ("int", "float", "Decimal")] == [], REASON


def _follow_up_job_call() -> ast.Call:
    from app.reclean import service

    tree = ast.parse(inspect.getsource(service.create_re_clean))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "Job"]
    assert len(calls) == 1, "create_re_clean builds exactly one Job (the follow-up)"
    return calls[0]


def test_a_follow_up_re_clean_has_nothing_chargeable_to_copy() -> None:
    """R9: a follow-up re-clean is never charged. It is built field by field
    from the original job (`app/reclean/service.py`): it copies none of the
    job's price-bearing fields (so it has no frozen price), starts REQUESTED
    (never PAYMENT_PENDING) and the re-clean code never creates a payment."""
    from app.reclean import service

    call = _follow_up_job_call()
    copied = [keyword.arg for keyword in call.keywords if keyword.arg is not None]
    priced = [column.name for column in Job.__table__.columns if FINANCIAL.search(column.name)]
    assert set(priced) <= APPROVED_JOB_COLUMNS, REASON  # every price-bearing field is a known one
    assert APPROVED_JOB_COLUMNS <= set(Job.__table__.columns.keys())
    chargeable = APPROVED_JOB_COLUMNS | set(priced)
    assert [name for name in copied if name in chargeable or FINANCIAL.search(name)] == [], REASON
    status = next(keyword.value for keyword in call.keywords if keyword.arg == "status")
    assert ast.unparse(status) == "JobStatus.REQUESTED.value", REASON
    source = inspect.getsource(service)
    assert "app.payments" not in source and "record_payment" not in source and "create_order" not in source, REASON


def test_no_route_serves_earnings_payments_or_prices() -> None:
    development = create_app(make_settings(enable_dev_auth=True), database=StubDatabase())
    production = create_production_app(StubDatabase())
    paths = sorted(set(development.openapi()["paths"]) | set(production.openapi()["paths"]))
    assert len(paths) > 50 and "/api/v1/quality/jobs" in paths  # the real route table: dev and production
    assert {p for p in paths if FINANCIAL.search(p)} <= APPROVED_ROUTES, REASON
    assert [p for p in paths if WORKER_MONEY.search(p)] == [], REASON
