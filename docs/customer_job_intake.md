# Customer Job Intake (Module 54, Phase A — backend)

**The front door into the existing dispatch flow: a customer requests a
service job, Operations validates it, and it enters the existing Dispatch
Queue. Intake never selects a worker, creates an offer or dispatches.**

```text
customer request ──► REQUESTED ──(operations validate)──► VALIDATED ──► READY_FOR_DISPATCH ──► M52 queue → M48 → M49
                     `requested`                         `validated`   `dispatch_ready`
```

Code: `app/customers/` (model, service, schemas, customer router),
`app/intake/operations_router.py` (validation command), migration
`0012_customer_job_intake`. Tests: `tests/test_customer_job_intake.py`,
plus the 0012 cases in `tests/test_schema_migration.py`.

## Customer identity

- `customers` (`id`, `name`, `active`, timestamps): a customer **account**.
  No phone, email or credentials — production authentication is future
  scope. Seeded: `cust-1001` (active), `cust-1002` (inactive).
- `jobs.customer_id` (nullable, FK `RESTRICT`): the owning customer, taken
  from the authenticated principal, **never** from a request body. Legacy and
  dev-seeded jobs keep `NULL` (no customer owns them).
- `customer_name` is copied from `customers.name` at creation, so the Worker
  and Operations job payloads are unchanged.
- **Dev principal** `dev-customer-account:<customer_id>` (dev auth only):
  401 without a token or for an unknown customer, 403 for an inactive one.
  The existing per-job `dev-customer:<job_id>` principal is unchanged and is
  still the only one accepted by the customer-confirmation route; the two are
  not unified in this module.

## API

All routes are under `/api/v1`, mounted only with dev auth, and use the
existing error envelope.

### `POST /dev/customer/jobs` — create

Customer account only. Required header `Idempotency-Key`: 8–128 characters
from `A–Z a–z 0–9 . _ : -` (otherwise 422).

| Field | Rule |
|---|---|
| `service_id` | a catalog id (`app/eligibility/catalog.py`; trimmed, case-insensitive); stored as the catalog name in `service_category`, exactly what dispatch eligibility matches |
| `package_name` | trimmed, 1–200 (free text: there is no package catalog) |
| `scheduled_at` | explicit offset required; stored in UTC |
| `estimated_duration_minutes` | integer (strict), 30–480 |
| `address` / `area` | trimmed, 1–300 / 1–100 |
| `latitude` / `longitude` | valid ranges; not both 0 |
| `instructions` | optional, ≤ 1000; blank becomes null |

**Unknown fields are rejected (422)** — including `worker_id`,
`assigned_worker_id`, `status`, `territory_id`, `priority`, `customer_id`,
`customer_name` and any offer or dispatch field.

**Server-owned:** `id` (`job-<uuid hex>`), `customer_id`, `customer_name`,
`priority: normal`, `status: requested`, `territory_id: null`,
`assigned_worker_id: null`, `created_at` / `updated_at` (server clock).

Creation checks (422, nothing written; `details` in the request-validation
shape with `type`): the service is in the catalog (`service_unknown`); the
time is at least the lead time ahead (`schedule_too_soon`) and within the
horizon (`schedule_too_far`); the IST window `[scheduled_at, + duration)`
ends on the same local date (`window_crosses_local_date` — Module 37 never
covers such a window, so the job could never be dispatched). No worker,
eligibility, availability, capacity, schedule or offer data is read.

Policy values live in one place, `BookingPolicy` in
`app/customers/service.py`: lead 60 min, horizon 30 days, duration 30–480.

Responses: **201** new job; **200** idempotent replay (§ below); **409** key
reused for a different request; **422** invalid; **401/403** auth.

### `GET /dev/customer/jobs?limit=&offset=` — own jobs

Customer account only. Own jobs, newest first (`created_at`, then `id`,
descending); default 20, max 50. Page: `items`, `limit`, `offset`, `total`,
`has_more`. Read-only.

### `GET /dev/customer/jobs/{job_id}` — own job

Customer account only. 404 unknown; **403** another customer's job or a job
no customer owns (the existing worker-ownership convention).

**Customer job representation:** `id`, `status`, `service_category`,
`package_name`, `instructions`, `address`, `area`, `latitude`, `longitude`,
`scheduled_at`, `estimated_duration_minutes`, `created_at`, `updated_at`.
Never the customer id, worker, territory, priority, offers or dispatch data.

### `POST /dev/operations/jobs/{job_id}/validate` — validate and release

Operations only; no body. In **one transaction**, on current rows:

1. re-read and lock the job (`SELECT … FOR UPDATE`; SQLite has no row locks);
2. 409 `This job is not awaiting validation.` with `current_status` unless it
   is still REQUESTED and unassigned;
3. every check below; any failure is 409 `This job cannot be validated.`
   with **all** of `validation_failures`:

   | Reason | Check |
   |---|---|
   | `customer_inactive` | the owning customer exists and is active |
   | `service_unknown` | the service is still in the catalog |
   | `schedule_in_past` | the time is still at least the lead time ahead |
   | `territory_missing` | a territory is set (Operations sets it with the existing `PUT /dev/operations/jobs/{id}/territory`) |
   | `territory_inactive` | that territory is active |

4. REQUESTED → VALIDATED, then VALIDATED → READY_FOR_DISPATCH, each the
   existing guarded `compare_and_set` (a concurrent change is 409 `This job
   was changed by another request.`).

Returns the existing Operations job representation. A failure at any point
rolls the whole request back: the job stays REQUESTED with no new event.
There is no INVALID status. Worker eligibility, availability, capacity,
schedules and dispatch candidates are **not** checked — they belong to
dispatch.

## Idempotency

`jobs.idempotency_key` and `jobs.request_fingerprint` (SHA-256 of the
normalised request: trimmed strings, canonical service id, UTC time), with
the partial unique index `uq_jobs_customer_id_idempotency_key` on
(`customer_id`, `idempotency_key`) where the key is not null.

| Situation | Result |
|---|---|
| first request | 201, one job, one `requested` event |
| same customer, key and request (retry, double tap, timeout retry) | 200, the original job; nothing written — answered before any other check, so it also works after the booking window moved on |
| same customer and key, different request | 409 `This idempotency key was used for a different request.`, nothing written |
| different customers, same key | independent requests |
| concurrent duplicates | the database index lets one insert win; the loser's savepoint rolls back on the unique violation and it returns the winner's job (or 409 if the bodies differ) |

## Event semantics

Existing append-only `job_events`; exactly one event per successful step;
failures write none.

| Event | From → to | Actor | Metadata |
|---|---|---|---|
| `requested` | null → requested | customer, `actor_id` = customer id | — |
| `validated` | requested → validated | system | `requested_by`, `territory_id` |
| `dispatch_ready` | validated → ready_for_dispatch | system | `requested_by` |

`dispatch_ready` is a job's **first** entry into the queue;
`dispatch_reopened` stays reserved for a dispatched / assigned job returning
to it (Modules 29 / 43 / 51 / 53) and is never written by intake. A customer
job therefore has three events before dispatch.

Shared-code changes (default-preserving): `compare_and_set` takes an optional
`event_type` (absent: the target's type, as before);
`EVENT_TYPE_BY_TARGET` gains VALIDATED → `validated`; `ALLOWED_FROM` gains
REQUESTED → VALIDATED and VALIDATED → READY_FOR_DISPATCH (backend-only moves).

## Authorization

| Caller | Create / list / read | Validate |
|---|---|---|
| customer account (own jobs) | ✔ | 403 |
| customer account (another's job) | 403 | 403 |
| inactive / unknown customer account | 403 / 401 | 403 / 401 |
| worker | 403 | 403 |
| operations | 403 | ✔ |
| quality reviewer | 403 | 403 |
| per-job `dev-customer:<job_id>` | 403 | 403 |
| no token | 401 | 401 |

Existing Operations job APIs show customer jobs like any other job.

## Handoff to dispatch (M52 / M48 / M49 unchanged)

After validation the job is READY_FOR_DISPATCH, unassigned, with no pending
offer and a territory — exactly the existing dispatch guard
(`is_dispatchable`). Tested end to end: it appears first in the M52 queue
query (`GET /dev/operations/jobs?status=ready_for_dispatch`), M48 reports it
dispatchable with the territory applied, and the M49 dispatch offers it to
the eligible, covering worker. No dispatch code was changed.

## Migration `0012_customer_job_intake`

Creates `customers`; adds `jobs.customer_id` (FK), `idempotency_key`,
`request_fingerprint`, `ix_jobs_customer_id_created_at` and the partial
unique index; widens the job-event types. Downgrade refuses while customers,
customer-owned jobs or intake events exist, unless run with
`-x discard_customer_job_intake=true` (deletes the intake events, drops the
customer data, keeps the jobs). Offline it requires the flag.

## Non-goals

Payments, pricing, coupons; worker selection, offers, dispatch; worker
availability, capacity, schedules, eligibility, training; quality changes;
production customer authentication or sign-up; notifications; cancellation,
rescheduling, recurring bookings; CRM, chat, WhatsApp / AI booking,
analytics; a package catalog; geocoding or territory geometry; the Customer
App and the Management validation UI (Phase B).

## Limitations

- **Development authentication only.**
- A REQUESTED job whose time passes before validation stays REQUESTED
  (no cancellation yet).
- Coordinates and duration come from the client (no geocoding, no package
  catalog), bounded by the rules above.
- Concurrency is tested on SQLite with competing transactions committed
  between the checks and the write; the unique index and the guarded updates
  are what PostgreSQL relies on. No PostgreSQL concurrency test was added.
