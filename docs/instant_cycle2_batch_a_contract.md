# ECOHOMELY Instant — Cycle 2, Migration Batch A (as implemented)

Status: **implemented locally, awaiting Owner review** (2026-11-11). Nothing
committed, pushed, deployed or migrated outside disposable local databases.
Alembic head **`0024_instant_batch_a`** (revises `0023_append_only_audit`).

Scope (Owner approval "Cycle 2"): `instant_api_contract_v1.md` Cycle 2 §1 job
status v2, §2 payments, §3 cancellation, §8 frozen price. **Not** in this
batch: OTP (§4), device tokens (§5), onboarding/KYC (§6), worker base location
(§7), extra work (§9), auto-territory event (§10), worker payout (§8 — no
Owner payout rule; no payouts).

Conventions as v1: money = integer minor units + ISO 4217 currency; UTC ISO
8601 timestamps; error envelope `{"error": {"code", "message", "details"}}`.
New response keys are **omitted** (not `null`) when they have no value, so
every pre-existing response is byte-identical while the flags are off and for
jobs without a price / payment / cancellation.

## Flags (all default `false`)

| Setting | Effect | Refused when |
|---|---|---|
| `INSTANT_PAYMENTS_ENABLED` | Priced package bookings start `payment_pending` with a provider order; customer payment routes, `/webhooks/{provider}`, Ops payment/refund routes. | without `INSTANT_PRICING_ENABLED`; with `APP_ENV=production` unless `PAYMENT_PROVIDER=razorpay` (and pricing is refused there while prices are provisional). |
| `INSTANT_CANCELLATION_ENABLED` | Customer cancellation preview/cancel, Ops cancel and no-show; new customer bookings freeze the cancellation policy. | — |
| `INSTANT_PRICING_ENABLED` (v1) | now also **freezes** the price on a new package booking. | as v1 |
| `INSTANT_PAYMENT_EXPIRY_MINUTES` (default **15**, 1–1440) | An unpaid order expires this long after creation (`payments.expires_at`, frozen per order). | outside 1–1440 |

**Owner decisions (2026-11-11), implemented:**
- Cancellation fee **zero** for the MVP; every cancellation under policy v1 is refunded in
  full. No fee can be switched on by configuration (`FEE_ACTIVE = False`, a code change).
- **No automatic no-show** charge or refund (Ops may refund manually).
- **Unpaid booking expiry**, configurable, initially 15 minutes (below).
- **Confirmed capture before dispatch** (below).

## Job status v2

New statuses: `payment_pending`, `cancelled`, `no_show` (`JobStatus`; clients must parse them).

| Move | Who | Event |
|---|---|---|
| (create) → `payment_pending` | customer (priced package, payments on) | `payment_pending` |
| `payment_pending` → `requested` | capture CONFIRMED (provider record on checkout, webhook, or the expiry run's reconciliation) | `payment_captured` |
| `payment_pending` → `cancelled` | the system: order unpaid past `expires_at` (reason `payment_expired`) | `cancelled` |
| `payment_pending`/`requested`/`validated`/`ready_for_dispatch`/`offered`/`assigned`/`accepted` → `cancelled` | customer or Operations | `cancelled` |
| `en_route`/`arrived` → `no_show` | Operations | `no_show` |

`cancelled`, `no_show`, `completed` are terminal (`TERMINAL_STATUSES`). A
pending offer of a cancelled job becomes offer status `cancelled` (existing
value). An accepted job keeps its worker and shows `cancelled` in the worker's
list; every worker action on it is 409. Capacity counts only open statuses, so
cancelled work frees capacity. Account-deletion eligibility treats terminal
statuses as finished.

Customer stages (projection): `awaiting_payment`, `cancelled`, `missed` (no-show; the
professional stays visible). Timeline milestones: `booking_created` (awaiting payment),
`payment_received`, `cancelled`, `missed`.

## Schema (0024)

`jobs` + `price_book_version`, `price_status`, `subtotal_minor`, `gst_rate_bps`,
`gst_minor`, `total_minor`, `price_currency` (all-or-none; total = subtotal + gst),
`cancellation_policy_version`, `cancel_free_until`, `cancelled_at`,
`cancellation_reason`, `cancelled_by_type`, `cancellation_fee_minor`, `no_show_at`.
Existing rows keep NULLs (no back-fill).

`payments` (one per job; `created` → `captured` → `partially_refunded`/`refunded`, or
`cancelled` when the booking is cancelled before payment; `expires_at` NOT NULL),
`payment_attempts` (append-only via DB triggers; source `client|webhook|reconciliation`;
outcome `captured|duplicate|failed|signature_invalid|amount_mismatch|payment_mismatch|
late_capture|capture_pending`; no raw provider payload stored),
`refunds` (`pending|processed|failed`; sum ≤ payment, service-enforced under a row
lock), `payment_webhook_events` (unique provider event id).

Downgrade is refused while any Batch A data exists, and always offline.

## Customer API

### `POST /api/v1/customer/jobs` (package body, payments on) → 201
Adds `price` (frozen) and `payment` (checkout data). Fixture
`customer.create_job_payment.response`:
```json
"status": "payment_pending",
"price": {"currency": "INR", "subtotal_minor": 99900, "gst_rate_bps": 1800, "gst_minor": 17982,
          "total_minor": 117882, "status": "provisional"},
"payment": {"payment_id": "pay-…", "provider": "mock", "provider_order_id": "order_mock_…",
            "key_id": "mock_key_id", "amount_minor": 117882, "currency": "INR", "status": "created",
            "expires_at": "2030-01-10T03:15:00+00:00"}
```
422 `price_unavailable` if the package has no price; 503 `unavailable` if the provider
fails (nothing written). Four-service bodies are unchanged (no price, no payment).
With pricing on but payments off: `price` only, status `requested`.

### Booking reads (`GET /customer/jobs`, `/customer/jobs/{id}`)
Summary/detail gain `price` and `payment` `{status, amount_minor, refunded_minor,
currency}`; detail gains `cancellation` `{cancelled_at, reason, cancelled_by, fee_minor}`.

### `GET /customer/jobs/{id}/payment` (payments on)
`{booking_id, payment|null, checkout|null}` — `checkout` (as in create) only while `created`
and before `expires_at`.

### `POST /customer/jobs/{id}/payment/verify` (payments on)
Body `{provider_order_id, provider_payment_id, signature}` (Razorpay checkout handler
fields `razorpay_order_id`, `razorpay_payment_id`, `razorpay_signature`). 200
`{outcome: captured|duplicate|late_capture|payment_mismatch|amount_mismatch|capture_pending|failed, booking}`.
409 no payment · 422 `order_mismatch` / `signature_invalid` (attempt recorded) · 503 provider
unreachable (nothing recorded; retry).

**Confirmed capture (Owner decision).** A valid signature is not enough: the backend asks the
provider for its own record of the payment (`GET /v1/payments/{id}` on Razorpay). `captured`
(amount and currency must equal the order) → the booking moves on; `failed` → `failed` (pay
again); anything else (`authorized`, `created`) → `capture_pending`: the booking stays
`awaiting_payment` until the signed `payment.captured` / `order.paid` webhook arrives. A replay
after capture is answered from the database (`duplicate`) without a provider call. Mock
provider: payment ids starting `pay_authorized` / `pay_failed` are reported authorized / failed.
**Mock checkout (dev only):** signature = hex HMAC-SHA256(`ecohomely-mock-payment-key-secret`,
`"{order_id}|{payment_id}"`) — a PUBLIC dev key, refused in production.

### `GET /customer/jobs/{id}/cancellation` (cancellation on)
```json
{"booking_id": "…", "cancellable": true, "blocked_reason": null, "policy_version": 1,
 "free_until": "…", "late": false, "fee_active": false, "fee_minor": 0,
 "paid_minor": 107882, "refund_minor": 107882, "currency": "INR"}
```
`blocked_reason`: `already_cancelled` | `service_started` | `finished`.

A booking cancelled by expiry shows `cancellation` `{reason: "payment_expired", cancelled_by:
"system", fee_minor: 0}` (fixtures `customer.job_payment_expired`, `customer.payment_expired`).

### `POST /customer/jobs/{id}/cancel` (cancellation on)
Body `{"reason": "change_of_plans"|"booked_by_mistake"|"schedule_conflict"|"found_alternative"|"other"}`.
200 the booking detail (idempotent for an already-cancelled booking). 409
`details.reason` `service_started`/`finished`. 503 provider unavailable for the refund.
Refund = paid − fee (0) − already refunded, automatically.

## Worker API

`JobResponse` gains `payment_status` (omitted when the job has no online payment):
`created | captured | partially_refunded | refunded | cancelled`. Never an amount.
Offers of cancelled jobs: `status: "cancelled"`. Jobs: `status: "cancelled" | "no_show"`.
Fixtures: `worker.offer_cancelled`, `worker.job_cancelled`, `worker.job_no_show`,
`error.job_cancelled_conflict`.

## Operations API (Entra staff in production; `/dev/operations` locally)

- `GET /operations/jobs[/{id}]`: + `price`, `cancellation`, `no_show_at`, `payment_status` (omitted when absent); `?status=` accepts the new statuses.
- `POST /operations/jobs/{id}/cancel` `{"reason": customer_request|no_professional_available|outside_service_area|payment_issue|duplicate_booking|other}` → job (full refund of a captured payment). 409 when started/finished.
- `POST /operations/jobs/{id}/no-show` → job (`en_route`/`arrived` only; **no automatic refund**).
- `GET /operations/payments?job_id=&status=&limit=&offset=`, `GET /operations/payments/{id}`, `GET /operations/jobs/{id}/payment` → payment with `refundable_minor`, `refunds[]`, `attempts[]`.
- `POST /operations/payments/{id}/refunds` (`Idempotency-Key` required) `{amount_minor > 0, reason: service_issue|duplicate_payment|goodwill|other}` → 201 refund. 409 not captured / over-refund / key reused; 422 `reason_reserved` for `cancellation`/`late_capture`.

## Unpaid booking expiry (Owner decision)

`python -m app.payments.ops expire-unpaid [--batch N] [--max-minutes M]` — by hand or as a
scheduled job (nothing is scheduled; **go-live: schedule it, e.g. every minute**). Under a
`maintenance_locks` lease (no overlap; exit 3 when held). For each order still `created` past
`expires_at` whose booking is `payment_pending`, oldest first, each in its own transaction:
the provider is asked for the order's payments (`GET /v1/orders/{id}/payments`); a captured
one is confirmed (source `reconciliation`) — a customer who paid in time keeps the booking;
otherwise the booking is cancelled by the system (`payment_expired`, fee 0, order `cancelled`).
Provider unreachable → left for the next run (exit 1). A confirmation that arrives after
`expires_at` but before the run is honoured; one after the run is a `late_capture` (refunded in
full). JSON report; exit 0 ok · 1 problems · 2 payments off · 3 locked.

## Dispatch gate (Owner decision)

`compare_and_set` refuses every move to `validated`, `ready_for_dispatch`, `offered`,
`assigned` or `accepted` for a job whose payment has no confirmed capture
(`payments.captured_at`): 409 `{"reason": "payment_not_captured", "payment_status": …}`. A
`payment_pending` job can't reach those statuses anyway; this is the single choke point that
keeps it so for every path (validation, dispatch, pre-assignment, acceptance).

## Provider webhook

`POST /api/v1/webhooks/{provider}` — only the configured provider's name (`razorpay` /
`mock`); no bearer token. Signature `X-Razorpay-Signature` = HMAC-SHA256(webhook secret,
raw body), checked first (401, nothing recorded). Idempotency on `X-Razorpay-Event-Id`
(or the body hash). Handled: `payment.captured`, `order.paid` (capture; amount and
currency must equal the order), `payment.failed` (recorded), `refund.processed` /
`refund.failed` (a failed refund returns its amount to the refundable balance). Anything
else → `ignored`. 200 `{"status": "processed"|"ignored"|"duplicate"}`.

## Contract fixtures

35 new fixtures (158 total; 4 added for the Owner decisions: `customer.payment_verify_capture_pending`
request/response, `customer.job_payment_expired`, `customer.payment_expired`); the 123 existing ones are shape-identical (only random ids
change between exports). Exported to all three clients with
`python -m tests.contract.export --clients C:/Users/sathi/OneDrive/Desktop`
(also delivering the Cycle 1 offer `job_summary` fixtures the Worker/Admin copies lacked).

## Known limits / Owner decisions

- **Cancellation fee**: zero for the MVP, full refund (Owner decision); `late` still reported.
- **No-show**: no automatic charge or refund (Owner decision); Ops may refund manually.
- **Payment abandonment**: expires after 15 min (configurable) via the `expire-unpaid` run,
  which must be **scheduled** at go-live; until it runs an unpaid booking stays pending.
- **Razorpay capture**: dispatch needs a confirmed capture (Owner decision). With automatic
  capture on the account, payments capture within moments; with manual capture they stay
  `capture_pending` (no capture call is implemented — Owner decision if ever needed).
- **Priced bookings stop at `requested`**: Ops validation accepts only the four services
  (`service_unknown` for Bathroom Cleaning) — the existing Owner gate on Bathroom Cleaning.
- **Prices are PROVISIONAL placeholders**; production refuses pricing (and so payments)
  until the Owner's final price book exists. No GST rate was invented (default 1800 bps from v1).
- Provider calls run inside the request transaction: a Razorpay success followed by a failed
  DB commit leaves an unrecorded order/refund (orders are harmless unpaid; an unknown refund
  webhook is `ignored`). Reconciliation tooling is future work.

## Deviations from the v1 Cycle 2 design (and why)

| Design (v1 doc) | As built | Why |
|---|---|---|
| `jobs.currency` | `jobs.price_currency` | unambiguous next to other money columns |
| `payout_minor` on jobs | omitted | no Owner payout rule; no payouts in this cycle |
| one non-failed payment per job (partial index) | one payment per job (unique) | a Razorpay order accepts retries; failed tries are `payment_attempts`, not new payments |
| payment statuses incl. `authorized`, `failed` | `created/captured/partially_refunded/refunded/cancelled` + `refunded_minor` | auto-capture assumed (see limits); `cancelled` = abandoned order; balance kept on the locked row |
| `payment_attempts.raw_event jsonb` | not stored | provider payloads can carry payer contact data |
| `POST /webhooks/razorpay` | `POST /webhooks/{provider}` (only the configured one) | the mock provider is testable through the same path |
| — | `payments.expires_at`, attempt source `reconciliation`, outcome `capture_pending` | Owner decisions (expiry, confirmed capture); 0024 amended before any non-disposable use |
| cancel from `requested…accepted` | also `assigned` | a pre-assigned job awaiting acceptance is pre-visit too |
| — | `no_show_at`, `cancellation_fee_minor` recorded | audit of the terminal moves |
