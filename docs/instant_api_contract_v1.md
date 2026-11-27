# ECOHOMELY Instant — API contract v1 (Cycle 1, as implemented)

Status: implemented in the backend on the current schema (Alembic head
`0023_append_only_audit`). **No migration was added.** Every new behaviour
except the worker offer `job_summary` is behind a flag that defaults to off;
with the flags off, every existing response is unchanged.

Consumers: Customer App (catalog price, quote), Worker App (offer job
summary), Management App (Operations offer reads gain a `job_summary: null`;
auto territory reduces manual territory steps).

Conventions: money is **always** integer minor units (paise) plus an ISO
4217 currency (`"INR"`), never a float. Timestamps are ISO 8601 UTC
(`+00:00`). Errors use the existing envelope
`{"error": {"code", "message", "details"}}`; request-validation details are
`[{"loc", "msg", "type"}]`.

## Flags and settings

| Setting | Default | Effect |
|---|---|---|
| `INSTANT_PRICING_ENABLED` | `false` | Catalog `price` and `GET /customer/quote`. Off: no `price` key, quote route 404. **Refused with `APP_ENV=production` while any price-book entry is `provisional`** (settings validator and `create_app`). |
| `INSTANT_GST_RATE_BPS` | `1800` | GST rate in basis points (0–10000). |
| `PAYMENT_PROVIDER` | `mock` | `mock` or `razorpay`. `razorpay` refuses to start without all three `RAZORPAY_*`. An explicitly set `mock` is refused with `APP_ENV=production`; the provider builder never builds the mock for production. |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET` | unset | Names only. Never commit values. Secrets are `SecretStr` (never echoed). |
| `INSTANT_AUTO_TERRITORY` | `false` | Derive a new customer job's territory from its pin. Requires `SERVICE_AREA_ENFORCEMENT_ENABLED=true` (refused otherwise). |

## 1. Worker offer job summary

`OfferResponse` (`app/offers/schemas.py`) gains `job_summary: OfferJobSummary | null`.

Populated by every worker offer route: `GET /api/v1/worker/offers`,
`GET /api/v1/worker/offers/{id}`, and (superset of the brief, so a client
replacing its cached offer never loses it) `POST .../{id}/accept` and
`POST .../{id}/reject`. It is `null` in all other offer representations
(Operations offer reads `OperationsOfferResponse`, the dispatch context's
pending offers, dispatch and schedule results), which inherit the field.
Ownership is unchanged (403 for another worker's offer; the 403 body has no
summary). `GET /worker/jobs/{id}` access is not widened.

`OfferJobSummary`:

| Field | Type | Source / rule |
|---|---|---|
| `service_id` | string | canonical service id (`service_id_for(job.service_category)`, e.g. `"cleaning"`, `"bathroom cleaning"`) |
| `service_name` | string | `job.service_category` (e.g. `"Cleaning"`) |
| `package_name` | string \| null | the job title / package snapshot |
| `area` | string \| null | locality only (`job.area`). **Never** street address, house number, customer name, phone, instructions or coordinates |
| `scheduled_at` | datetime \| null | UTC |
| `estimated_duration_minutes` | int | |
| `distance_km` | number \| null | **always null in Cycle 1**: no worker base location exists in the schema (see Cycle 2 §7) |
| `payout` | `Money` \| null | **always null in Cycle 1** |

`Money` = `{ "amount_minor": int, "currency": string }`.

Example (`tests/contract/fixtures/worker.offer.response.json`):

```json
{
  "id": "offer-…", "job_id": "job-…", "worker_id": "w-e2e",
  "offered_at": "2030-01-01T12:00:00+00:00", "expires_at": "2030-01-01T12:30:00+00:00",
  "status": "pending", "priority": "normal", "response_at": null, "rejection_reason": null,
  "job_summary": {
    "service_id": "cleaning", "service_name": "Cleaning", "package_name": "Deep Home Cleaning",
    "area": "Indiranagar", "scheduled_at": "2030-01-03T04:30:00+00:00",
    "estimated_duration_minutes": 120, "distance_km": null, "payout": null
  }
}
```

Contract fixtures regenerated (shape changes only): `worker.offers`,
`worker.offer`, `worker.offer_accept`, `worker.offer_reject`, `ops.offers`,
`ops.offer`, `ops.offer_reject`, `ops.offer_expire`, `ops.dispatch`
(`.response`). Client copies must be refreshed with
`python -m tests.contract.export --clients <dir>`.

## 2. Catalog price and quote (`INSTANT_PRICING_ENABLED`)

Price book: `app/pricing/price_book.py`, keyed by `(package_id, version)`.
**All current values are PROVISIONAL placeholders** (bathroom-basic 49 900,
bathroom-full-deep 99 900, bathroom-heavy-duty 149 900 paise, ex-GST, no
additional-unit price) to be replaced by the Owner's price book with
`status="final"`.

### `CatalogPackage.price` (`GET /api/v1/customer/catalog`)

Present only when the flag is on and a price exists for that package version
(packages themselves appear only while a package service is launched,
`BATHROOM_CLEANING_CUSTOMER_ENABLED`). Off: the key is absent.

| Field | Type |
|---|---|
| `currency` | `"INR"` |
| `base_minor` | int — first unit, ex-GST |
| `additional_unit_minor` | int \| null — each further unit |
| `gst_rate_bps` | int — `INSTANT_GST_RATE_BPS` |
| `status` | `"provisional"` \| `"final"` |

### `GET /api/v1/customer/quote?package_id=<id>&quantity=<n>`

Customer-authenticated exactly like the catalog (401 without a customer,
403 for another principal). Mounted only when the flag is on (404 otherwise,
identical to any unknown path). Read-only.

Validation mirrors package booking (422, `loc: ["query", …]`): `quantity`
integer ≥ 1 and `package_id` 1–100 chars (schema); `package_unknown` (no
such package, or its service is not launched); `package_inactive`;
`quantity_out_of_range` (> the version's `maximum_quantity`);
`duration_out_of_range` (BookingPolicy); `price_unavailable` (no price-book
entry for the current version).

Computation: `subtotal = base + (quantity − 1) × additional_unit`;
`gst = round_half_up(subtotal × bps / 10000)` (integer arithmetic);
`total = subtotal + gst`.

```json
{ "package_id": "bathroom-full-deep", "package_version": 1, "quantity": 1,
  "subtotal_minor": 99900, "gst_minor": 17982, "total_minor": 117882,
  "currency": "INR", "price_status": "provisional" }
```

## 3. Payment provider layer (`app/payments/provider.py`)

No endpoints, no persistence, not wired into job creation.

```
PaymentProvider:
  create_order(amount_minor, currency, receipt, notes) -> ProviderOrder(id, amount_minor, currency, receipt, status)
  verify_payment_signature(order_id, payment_id, signature) -> bool
  verify_webhook_signature(raw_body: bytes, signature: str) -> bool
  create_refund(payment_id, amount_minor) -> ProviderRefund(id, payment_id, amount_minor, status)
```

- `MockPaymentProvider`: deterministic ids (`order_mock_…`, `rfnd_mock_…`)
  derived from inputs; offline. Signatures use the Razorpay constructions
  with fixed PUBLIC dev keys; `mock_payment_signature(order_id, payment_id)`
  and `mock_webhook_signature(raw_body)` produce valid ones for tests/dev.
- `RazorpayPaymentProvider(key_id, key_secret, webhook_secret, transport=…)`:
  payment signature = hex HMAC-SHA256(key_secret, `"{order_id}|{payment_id}"`);
  webhook = hex HMAC-SHA256(webhook_secret, raw body); constant-time compare.
  Orders: `POST https://api.razorpay.com/v1/orders` (basic auth
  key_id:key_secret, `amount` in paise); refunds:
  `POST /v1/payments/{id}/refund`. All HTTP goes through an injectable
  `transport` (default: httpx, never used by tests). Errors never include
  secrets.
- `build_payment_provider(settings)` returns the configured provider.

## 4. Auto territory (`INSTANT_AUTO_TERRITORY`)

Applies to `POST /api/v1/customer/jobs` (both the Module 54 and the package
form; the dev `/dev/customer/jobs` route is unchanged). After every existing
check (including the M6 service-area check), the backend collects the
territory codes of all **enabled** service-area pincodes whose boundary
contains the pin and loads the **active** territories with those codes. If
exactly one matches, `jobs.territory_id` is set at creation; otherwise it
stays null and Operations assigns it as before
(`PUT /operations/jobs/{id}/territory`, which still works until the job is
offered).

Audit: the Ops territory path records no job event (it is not a status
change), and adding an event type would need a migration (the
`job_events.type_valid` check constraint). The automatic assignment is
therefore recorded in the job's own `requested` event metadata:
`{"territory_id": "<id>", "territory_source": "service_area"}` — the
append-only audit trail. Off, or no match: the event is exactly as before
(no metadata). The customer payload never includes the territory.

Why the service area is required: territories have no geometry; the M6
pincode config (pincode → territory code, with boundaries) is the only
pin → territory data.

---

## Cycle 2 — proposed schema changes (NOT applied, require Owner migration approval)

> **2026-11-11:** §1, §2, §3 and §8 (without the payout column) are IMPLEMENTED as
> Migration Batch A (`0024_instant_batch_a`), behind `INSTANT_PAYMENTS_ENABLED` /
> `INSTANT_CANCELLATION_ENABLED` (off). As-built contract and deviations from this design:
> `docs/instant_cycle2_batch_a_contract.md`. §4–§7, §9, §10 remain proposals.

Design only. No migration files exist. Each item needs Owner approval of a
migration, then the backend, then the named apps.

### 1. Job status v2
- **Columns**: extend `jobs.status_valid` check with `payment_pending`,
  `cancelled`, `no_show`; add `cancelled_at timestamptz null`,
  `cancellation_reason varchar(50) null`, `cancelled_by_type varchar(32)
  null` (`customer`/`operations`/`system`). Extend `job_events.type_valid`
  with `payment_pending`, `payment_captured`, `cancelled`, `no_show`,
  `otp_verified`, `territory_auto_assigned`, `extra_work_*`; extend
  `from_status_valid` / `to_status_valid`.
- **Transitions**: `null → payment_pending → requested` (on capture);
  `payment_pending → cancelled` (payment timeout/abandon);
  `requested|validated|ready_for_dispatch|offered|accepted → cancelled`;
  `en_route|arrived → no_show` (customer absent, Ops-confirmed);
  `arrived → scope_confirmed` gated by start OTP; completion gated by end OTP.
- **Endpoints**: `POST /customer/jobs/{id}/cancel`, `POST /operations/jobs/{id}/cancel`,
  `POST /operations/jobs/{id}/no-show`.
- **Consumers**: all three apps (new status strings must be parsed).

### 2. Payments
- `payments(id pk, job_id fk jobs RESTRICT, provider varchar(16), provider_order_id varchar(64) unique,
  amount_minor bigint check > 0, currency char(3), status varchar(16) check in
  (created, authorized, captured, failed, refunded, partially_refunded),
  receipt varchar(64) unique, created_at, updated_at)`; one non-failed payment per job (partial unique index).
- `payment_attempts(id pk, payment_id fk, provider_payment_id varchar(64) unique null,
  signature_verified bool, status varchar(16), error_code varchar(64) null, raw_event jsonb null, created_at)`;
  append-only.
- `refunds(id pk, payment_id fk, provider_refund_id varchar(64) unique null, amount_minor bigint check > 0,
  reason varchar(50), status varchar(16), requested_by_type, requested_by_id, created_at, updated_at)`;
  check: sum of refunds ≤ captured amount (service-enforced, locked row).
- `payment_webhook_events(id pk, provider_event_id varchar(64) unique, event_type, received_at, processed_at null)`
  for idempotent webhook processing.
- **Endpoints**: `POST /customer/jobs` returns `payment` (order id, amount, key id) when pricing is on;
  `POST /customer/jobs/{id}/payment/verify`; `POST /webhooks/razorpay` (raw body, signature header);
  `POST /operations/payments/{id}/refunds`.
- **Consumers**: Customer (checkout), Admin (payments/refunds view).

### 3. Cancellations (2-hour policy)
- `jobs`: `cancellation_policy_version int null`, `cancel_free_until timestamptz null`
  (= `scheduled_at − 2h`, frozen at booking), `cancellation_fee_minor bigint null`.
- Rule: customer cancel before `cancel_free_until` → full refund; after → fee per policy version
  (Owner to define); Ops cancel → full refund.
- **Endpoints**: `GET /customer/jobs/{id}/cancellation` (preview: fee, refund), `POST …/cancel`.
- **Consumers**: Customer, Admin; Worker sees the job/offer disappear (offer expired/withdrawn).

### 4. OTP (start/end of service)
- `job_otps(id pk, job_id fk, purpose varchar(16) check in (start, end), code_hash varchar(128)
  (HMAC-SHA256 with a server pepper, never the code), expires_at, attempts int default 0 check ≤ 5,
  verified_at null, created_at)`; unique `(job_id, purpose)` where `verified_at is null`.
- **Transitions**: `arrived → scope_confirmed` requires a verified `start` OTP; `evidence_submitted →
  customer_confirmation` may require `end` OTP.
- **Endpoints**: `GET /customer/jobs/{id}/otp` (customer sees the code), `POST /worker/jobs/{id}/otp/verify`.
- **Consumers**: Customer (display), Worker (entry).

### 5. Device tokens (push)
- `device_tokens(id pk, owner_type varchar(16) check in (customer, worker, staff), owner_id varchar(64),
  platform varchar(8) check in (android, ios, web), token varchar(4096), token_hash char(64) unique,
  active bool, last_seen_at, created_at, updated_at)`.
- **Endpoints**: `PUT /customer/devices`, `PUT /worker/devices`, `DELETE …/devices/{id}`.
- **Consumers**: Customer, Worker (offer push), Admin (optional).

### 6. Worker onboarding / KYC
- `worker_applications(id pk, phone, name, status check in (submitted, under_review, approved, rejected),
  service_categories jsonb, territory_id null, reviewed_by, reviewed_at, created_at, updated_at)`;
  `worker_kyc_documents(id pk, worker_application_id fk, doc_type check in (aadhaar, pan, bank, photo),
  evidence_upload_id fk null, number_last4 varchar(4) null, status, verified_by, verified_at)` — never the full
  document number; files in the private evidence storage.
- **Endpoints**: `POST /worker/applications`, `GET/PUT /operations/worker-applications/{id}`.
- **Consumers**: Worker (sign-up), Admin (review).

### 7. Worker base location (for `distance_km`)
- `workers`: `base_latitude double null`, `base_longitude double null`, check both-or-neither.
  Set by Operations only. Enables `OfferJobSummary.distance_km` (haversine, 1 decimal).
- **Consumers**: Admin (set), Worker (reads distance).

### 8. Price frozen on the job
- `jobs`: `price_book_version varchar(32) null`, `price_status varchar(16) null`,
  `subtotal_minor bigint null`, `gst_rate_bps int null`, `gst_minor bigint null`, `total_minor bigint null`,
  `currency char(3) null`; check all-or-none and `total = subtotal + gst`. Frozen at creation from the quote;
  never recomputed. Worker payout: `payout_minor bigint null` (Owner payout rule) → `OfferJobSummary.payout`.
- **Consumers**: Customer (booking detail), Worker (payout), Admin.

### 9. Extra work (price + customer approval)
- Extend `scope_change_requests` (or a new `extra_work_items`): `amount_minor bigint`, `gst_minor bigint`,
  `currency char(3)`, `customer_decision check in (pending, approved, declined)`, `customer_decided_at`,
  `payment_id fk payments null`.
- **Transitions**: worker proposes → customer approves (and pays via a new order) → work continues; declined →
  original scope only.
- **Endpoints**: `POST /worker/jobs/{id}/extra-work`, `GET/POST /customer/jobs/{id}/extra-work/{item}/decision`.
- **Consumers**: Worker, Customer, Admin.

### 10. Auto-territory audit event (optional)
- Add `territory_auto_assigned` to `job_events.type_valid` so the assignment becomes its own event instead of
  `requested` metadata. Consumers: Admin (timeline).
