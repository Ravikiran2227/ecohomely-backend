# Customer App booking API (Module 55B)

**The Customer App's own namespace, `/api/v1/customer/...`, additive to
Module 54. It reuses Module 54 unchanged — principal, request/response
contract, `Idempotency-Key`, `BookingPolicy` and window rules. The Module 54
`/api/v1/dev/customer/...` routes are untouched.**

Code: `app/customers/customer_router.py`, mounted in `app/main.py`.
Tests: `tests/test_customer_booking_api.py`.

## Authentication

The authenticated **customer-account** principal (`get_current_customer`),
today the dev token `dev-customer-account:<customer_id>`. 401 without a token
or for an unknown customer; 403 for an inactive customer and every other
principal (worker, operations, quality, per-job `dev-customer:`). Mounted only
with dev auth until production customer identity (M55E) replaces the
principal — not these routes.

## `GET /api/v1/customer/catalog`

```json
{
  "services": [{"id": "cleaning", "name": "Cleaning"}, …],
  "booking_policy": {
    "min_lead_minutes": 60,
    "max_horizon_minutes": 43200,
    "min_duration_minutes": 30,
    "max_duration_minutes": 480,
    "service_timezone": {"name": "IST", "utc_offset_minutes": 330},
    "same_local_date": true
  }
}
```

Every value comes from the existing `SERVICES` catalog, `BOOKING_POLICY` and
`SCHEDULE_TIMEZONE` — nothing is duplicated. No package catalog exists yet;
packages remain the customer's `package_name` (1–200 characters), validated by
the Module 54 contract. No operational data is exposed.

## `POST /api/v1/customer/jobs`

Module 54's `CustomerJobRequest` (unknown fields are 422, so no owner,
status, priority, territory, worker, dispatch or price can be sent) with the
`Idempotency-Key` header (8–128 `[A-Za-z0-9._:-]`).

| Response | Meaning |
| --- | --- |
| 201 | New job: REQUESTED, owned by the principal, no territory, no worker, priority normal, one `requested` event |
| 200 | Replay: same key and body → the original job, nothing written |
| 409 | Same key, different body |
| 422 | Invalid body/key or a booking-policy violation (`service_unknown`, `schedule_too_soon`, `schedule_too_far`, `window_crosses_local_date`) |
| 401 / 403 | Unauthenticated / not an active customer account |

M6: only while `SERVICE_AREA_ENFORCEMENT_ENABLED=true` (default false), a
NEW booking whose pin is outside every enabled pincode is also a 422,
`area_not_serviceable` at `loc: ["body", "location"]`, checked after every
rule above; request fields are unchanged (docs/service_area_pincodes.md).

Idempotency is shared with the Module 54 dev route (one job per customer +
key). Nothing validates, assigns a territory, offers or dispatches: the job
waits as REQUESTED for Operations (Module 54 Phase B).

## Module 55C — customer-safe booking reads

Code: `app/customers/projection.py` (all interpretation), `app/customers/booking_schemas.py`
(response models), routes in `app/customers/customer_router.py`.
Tests: `tests/test_customer_booking_projection.py`.

The backend interprets the job; the Customer App only presents it. Ownership is
Module 54's (`customer_jobs`, `owned_job`): only the principal's jobs are listed;
another customer's (or no customer's) job is 403, an unknown one 404. Same
principal rules as above (401 / 403).

| Endpoint | Returns |
| --- | --- |
| `GET /api/v1/customer/jobs?limit=&offset=` | `{items: [summary], limit, offset, total, has_more}`, newest first (limit 1–50, default 20) |
| `GET /api/v1/customer/jobs/{id}` | summary + `instructions` |
| `GET /api/v1/customer/jobs/{id}/timeline` | `{items: [{code, label, description, occurred_at}]}`, oldest first |

Summary: `id`, `reference` (display, `EH-XXXXXXXX`), `service_category`,
`package_name`, `scheduled_at`, `estimated_duration_minutes`, `address`, `area`,
`stage {code, label, description}`, `professional {first_name, service_category} | null`,
`created_at`. No raw status, coordinates, owner, worker id/phone/workforce type,
territory, offer, event id, actor or event metadata.

### Stage (every `JobStatus`)

| Status | Stage code | Label |
| --- | --- | --- |
| requested | `request_received` | Request received |
| validated, ready_for_dispatch, offered, assigned | `finding_professional` | Finding your professional |
| accepted | `professional_confirmed` | Professional confirmed |
| en_route | `on_the_way` | On the way |
| arrived | `arrived` | Arrived |
| scope_confirmed, in_progress, checklist_completed | `in_progress` | Service in progress |
| evidence_submitted (PENDING customer confirmation) | `awaiting_confirmation` | Awaiting your confirmation |
| customer_confirmation (customer HAS confirmed), quality_review | `quality_check` | Final quality check |
| completed | `completed` | Completed |
| quality_passed (unreachable), re_clean_required | `processing` | Processing |

### Professional

Only from ACCEPTED onward (ACCEPTED and every later status — a job never returns to
dispatch after acceptance) and only the worker's first name and service category.
An offered or pre-assigned worker is never revealed.

### Timeline

Whitelist of job events, in the history's order (`created_at`, then event id):
`requested` → Booking request received · `validated` → Booking request reviewed ·
`dispatch_ready` → Finding your professional · `accepted` → Professional confirmed ·
`journey_started` → Professional is on the way · `arrived` → Professional arrived ·
`started` → Service started · `evidence_submitted` → Service completed
("Service evidence was submitted for your review.") · `customer_confirmed` → You confirmed the service ·
`quality_review_started` → Final quality check · `quality_passed` → Completed.

Suppressed: `offered`, `offer_rejected`, `dispatch_reopened`, `scope_confirmed`,
`checklist_completed`, `quality_failed`, `customer_declined`. A test asserts every
event type is in exactly one of the two lists.

## Module 55D — completion view and customer decision

Code: `app/customers/completion_projection.py`, routes in `app/customers/customer_router.py`,
optional `actor` on `app/jobs/completion.record_customer_decision` (default unchanged).
Tests: `tests/test_customer_confirmation.py`.

Same principal and ownership as Module 55C (404 unknown, 403 another customer's).

### `GET /api/v1/customer/jobs/{id}/completion`

```json
{
  "evidence": {
    "submitted_at": "…",
    "counts": {"before": 1, "after": 1, "other": 0},
    "checklist": [{"title": "Dust all surfaces", "completed": true}, …]
  },
  "confirmation": {
    "status": "pending | declined | confirmed",
    "can_decide": true,
    "requested_at": "…", "decided_at": null,
    "reason": null
  }
}
```

Both sections are null until the worker submits evidence. `can_decide` is the exact
precondition of `record_customer_decision` (job EVIDENCE_SUBMITTED and its confirmation
not yet confirmed) — the app shows Confirm / Report an issue only when it is true.
`reason` is the customer's own reason for their last decline. Never exposed: evidence
ids, references (`mock://…`), per-item capture times, worker id, worker evidence notes,
checklist item ids / instructions / worker notes, confirmation id, customer name.
There is no media.

### `POST /api/v1/customer/jobs/{id}/confirmation`

Body: the existing `CustomerDecision` — `{"decision": "confirmed"}` or
`{"decision": "declined", "reason": "…"}` (unknown fields 422; a decline without a
reason 422). Transitions are Module 23's, unchanged:

| Decision | Result |
| --- | --- |
| `confirmed` | EVIDENCE_SUBMITTED → CUSTOMER_CONFIRMATION → QUALITY_REVIEW; events `customer_confirmed` (actor: the customer account) and `quality_review_started`; a PENDING quality review opens |
| `declined` | recorded with the reason; event `customer_declined`; the job stays EVIDENCE_SUBMITTED and the customer may decide again (no re-clean is triggered) |

409 when the job is not awaiting a decision, it was already confirmed, or a concurrent
request changed it first (the existing compare-and-set guards). Response:
`{"booking": <CustomerBookingDetail>, "completion": <completion view>}`.

The legacy per-job route `POST /api/v1/dev/customer/jobs/{id}/confirmation`
(`dev-customer:<job_id>`) is unchanged and still records the anonymous customer actor.

## Module 55E-2 — customer identity mapping and session bootstrap

Code: `app/customers/session_service.py` (mapping), `app/customers/session_schemas.py`,
the route in `app/customers/customer_router.py`, `customers` columns in
`app/customers/models.py`, migration `0013_customer_identity_mapping`.
Tests: `tests/test_customer_session_bootstrap.py`, `tests/test_customer_session_postgres.py` (opt-in).

### Identity model

| Column | Meaning | Constraint |
| --- | --- | --- |
| `id` | internal customer id (unchanged; the jobs' foreign key) | PK |
| `auth_provider` | `firebase` (the only provider) | NULL or `firebase`; set exactly when `auth_subject` is |
| `auth_subject` | the Firebase UID — the **authoritative** identity | unique with `auth_provider` where set |
| `phone_e164` | the verified phone at account creation — an attribute, not the identity | unique where set |

Module 54 dev customers keep all three NULL.

### `POST /api/v1/customer/session`

Bearer: the Module 55E-1 identity (Firebase ID token in production). Body (optional):
`{"name": "…"}` — 1–200 characters after trimming; every other field is 422
(`customer_id`, `auth_subject`, `auth_provider`, `phone`, `phone_e164`, `role`, `active`, …).

| Case | Response |
| --- | --- |
| UID already mapped | 200 — that customer; no write; name and stored phone kept, even if the token's phone changed |
| New UID, phone unused, `name` given | 201 — a new active customer (`cust-<hex>`, `firebase`, UID, verified phone) |
| New UID, no `name` | 422, `details[0].type = "name_required"` |
| New UID, phone already held by any customer | 409 `conflict`, `details = {"reason": "phone_in_use"}` — nothing linked or written |
| Mapped customer inactive | 403 "This customer account is inactive." (not reactivated) |
| No / invalid token | 401 (Module 55E-1) |
| Dev mode (`dev-customer-account:`) | the dev account (200) — never creates |

Response: `{"customer": {"id", "name", "phone_e164"}}` — no UID, provider, token or claims.

**No automatic phone linking:** a phone number is never used to find or claim an account,
including a pre-existing customer with that phone (numbers are recycled).

Concurrency: the unique indexes are the final boundary. Two first sessions for one UID →
one 201, the other 200 with the same customer; two new UIDs with one phone → one 201,
the other 409 `phone_in_use`.

Other `/api/v1/customer/*` routes resolve an existing mapping only: an unmapped UID is
401 "No customer account matches this identity." until its session is created.

## M8 — account-deletion eligibility (read only)

### `GET /api/v1/customer/account/deletion`

Whether the authenticated customer could ask for their account to be deleted. READ ONLY:
nothing is deleted, anonymised, deactivated or changed (`app/customers/account_deletion.py`).

```json
{"available": false, "eligible": false, "active_bookings": 1,
 "blocked_by": ["not_available", "active_bookings"]}
```

- `available` — the backend accepts deletion requests at all. **Always `false`**: the
  Owner has not approved the data-retention policy, so no deletion command exists.
- `active_bookings` — the customer's own bookings whose status is not `completed`
  (every other `JobStatus` counts; there is no cancelled status).
- `eligible` — `available` and no active booking.
- `blocked_by` — every reason it is not eligible, in this order: `not_available`,
  `active_bookings`.
- 401 / 403 as for every customer route. Only GET (other methods 405).

### Future command — NOT IMPLEMENTED (needs Owner approval)

`POST /api/v1/customer/account/deletion` is reserved for the deletion request. It is not
implemented and must not be until the Owner approves the exact data-retention policy
(what is erased, anonymised or kept, and for how long). Proposed contract for review:

- The backend is the source of truth: it re-checks `eligible` in the same transaction
  (row lock on the customer) and answers 409 `active_bookings` if any booking is not
  completed.
- Fresh OTP verification is mandatory: the Firebase ID token must have a recent
  `auth_time` (proposed: within 5 minutes), produced by re-verifying the customer's own
  phone in the app (`reauthenticateWithCredential`); otherwise 401 `recent_login_required`.
  Dev-mode principals are refused.
- Customer records and booking history are kept, as today (customers are deactivated,
  never deleted, while jobs reference them); evidence keeps its 180-day retention.
  Anonymisation of personal fields, the Firebase user deletion and any schema change
  (separately approved migration) follow the approved retention policy only.
- Idempotent per customer; the response says what happens next, using approved wording.
