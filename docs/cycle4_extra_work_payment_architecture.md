# Instant Cycle 4, workstream 6: extra-work payment architecture (preparation only)

**Status: architecture proposal. Nothing in Cycle 4 collects, captures or refunds extra-work money.**
`extra_work_items.charge_status` is still `not_collected` for every item. The only allowed value is
`not_collected` (a CHECK constraint since migration 0025). Collection cannot begin until the Owner approves
the policy in §4 and a later cycle adds code, a migration and tests for it.

## 1. What exists today (Cycles 2–3)

| Piece | Fact (from the code) |
|---|---|
| Booking payment | `payments`: **one provider order per job** (`job_id` UNIQUE), amount = the job's frozen `total_minor`, never changed. Providers: `mock`, `razorpay`. Refunds are against a captured payment; their sum never exceeds the payment (row lock). Webhook events are deduplicated by event id. |
| Extra work | `extra_work_items`: a worker proposes `amount_minor` (> 0). GST is computed from `gst_rate_bps` (half-up), and `total_minor = amount_minor + gst_minor` (CHECK). Only one item can be pending at a time. The customer approves or declines; the worker can withdraw. Events are append-only. `charge_status = not_collected` always. |
| What an approval does | It records consent to a price. It does **not** change the job total, the booking payment, the worker's earnings, or the invoice. |

## 2. Constraints any design must respect

1. The booking payment amount is frozen and is one order per job. Extra work therefore **cannot** be added to the
   existing order; it needs its own provider order (or a new payment kind), not an edit.
2. The approved amount is an immutable snapshot (`total_minor` at approval). A later collection must charge
   exactly that amount, never a recomputed one.
3. Idempotency: every collection request needs an idempotency key and must be safe to replay. The same pattern as
   `payments` and its webhook dedupe applies.
4. No card or UPI data on our servers: the provider's hosted checkout only (as for bookings).
5. Flags off by default; production refuses the mock provider (as for bookings).

## 3. Options (for the Owner)

| Option | How the money moves | Pros | Cons / open questions |
|---|---|---|---|
| **A. Separate order per approved item** (recommended for engineering) | On approval, or at completion, create a provider order for `total_minor`. The customer pays in-app by the same checkout as the booking. A new `extra_work_payments` table (one per item, `item_id` UNIQUE) mirrors `payments` (attempts, refunds, webhooks). | No change to the booking payment; per-item refunds; a clear audit trail. | Another checkout step for the customer. What if they do not pay (block completion? collect later? write off)? |
| B. One combined "balance due" order at completion | Sum all approved items into one order when the job completes. | One checkout. | Partial refunds across items get more complex; completion depends on payment. |
| C. Pay the worker directly in cash, recorded only | No provider order; the worker marks it collected and Ops reconcile. | Simplest; no checkout. | Cash handling, disputes, GST invoicing and worker trust; needs a reconciliation policy. |
| D. Pre-authorise on approval, capture at completion | Card or UPI mandate hold. | Guarantees funds. | Provider/method support varies (UPI holds are limited); expiry handling. |

Engineering recommendation: **A**, because it reuses the proven `payments` code paths (order → checkout →
signature/webhook → capture → refund) without touching the frozen booking order.

## 4. Owner decisions required before any collection

1. Which option (A–D), and **when** to collect: at approval, at completion, or after completion.
2. Non-payment: does an unpaid approved item block job completion, the customer's next booking, or nothing?
   Who writes it off?
3. Refunds and disputes: who can refund an extra-work charge (Ops only?), and in what window? Is there partial refund?
4. Worker earnings: what share of extra work goes to the worker, and when it becomes payable (this is outside
   the Cycle 1–3 earnings mock policy).
5. GST: the rate source (today `gst_rate_bps` is per item from settings), invoice numbering, and whether extra
   work appears on the booking invoice or on its own.
6. Caps: the maximum extra-work amount per item and per job, and whether a large amount needs Ops approval before the
   customer sees it.
7. Cancellation after an approval but before the work: is anything owed?

## 5. Engineering outline once approved (option A; not built)

- Migration: `extra_work_payments` (id, item_id UNIQUE FK, job_id, provider, provider_order_id UNIQUE, amount_minor =
  the item's `total_minor`, currency, status, provider_payment_id, captured_at, expires_at), plus
  `extra_work_payment_attempts` (append-only). Widen `charge_status` with
  `pending | collected | refunded | written_off` under an Owner-approved transition table.
- API: `POST /customer/jobs/{id}/extra-work/{item}/payment` (idempotent; it creates or returns the order),
  `POST .../payment/confirm` (checkout signature), the webhook routed by the order receipt prefix, and Ops
  refund with a reason.
- A flag `INSTANT_EXTRA_WORK_PAYMENTS_ENABLED` (default off). Production refuses `mock`. Contract fixtures and
  the customer checkout reuse the booking checkout widget.
- Tests: the amount always equals the approval snapshot; double approval or double pay is idempotent; a refund is capped
  at capture; a webhook replay is ignored; flag off → 404.

Until then, the apps show approved extra work as "approved — payment arrangements to be confirmed" (Cycle 3 copy)
and Operations see `charge_status = not_collected`.
