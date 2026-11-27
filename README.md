# ECOHOMELY Backend (FastAPI)

The foundation API that will replace the Worker App's mock repositories:

Flutter Worker App → repository interfaces → remote repositories → **FastAPI → PostgreSQL**

The contract it will implement is in
`../worker/ecohomely_worker/docs/worker_api_contract.md`.

## Install

Requires Python 3.12 or newer.

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows  (source .venv/bin/activate elsewhere)
pip install -r requirements-dev.txt
```

## Environment

```bash
copy .env.example .env          # cp on macOS/Linux; never commit .env
```

| Variable | Purpose |
|---|---|
| `APP_ENV` | `development` \| `test` \| `production` |
| `DATABASE_URL` | Required. Format: `postgresql+psycopg://user:pass@host:5432/db` |
| `API_HOST` / `API_PORT` | Bind address (default `127.0.0.1:8000`) |
| `LOG_LEVEL` | `DEBUG` … `CRITICAL` |
| `ENABLE_DEV_AUTH` | Dev-only test login (see below). Refused in production |

If any value is invalid, the app fails at startup with a validation error.

## Run the API

```bash
python -m app                                   # uses API_HOST/API_PORT
# or
uvicorn app.main:create_app --factory --reload
```

- `GET /health` (liveness) returns `{"status": "ok", "database": "ok" | "unavailable"}`.
  It returns 200 whenever the API is running.
- `GET /ready` (readiness, Phase 2.9A) returns 200 `{"status": "ready", "checks": {...}}`
  only when the database answers and is migrated to the head shipped with
  the code (and, with `APP_ENV=production`, worker/staff identity and real
  evidence storage are configured); otherwise 503 `not_ready` with the failed
  check names. Point readiness probes here, liveness probes at `/health`.
- The API starts even if PostgreSQL is down. `/health` then reports
  `database: "unavailable"`, `/ready` answers 503, and routes that need the
  database return a 503 `unavailable` error.
- With `APP_ENV=production` the API refuses to start unless
  `WORKER_AUTH_PROVIDER=firebase`, `STAFF_AUTH_PROVIDER=entra`,
  `EVIDENCE_STORAGE_PROVIDER=azure_blob` and `EVIDENCE_STORAGE_REQUIRED=true`
  are configured (Phase 2.9A; see `docs/phase2_9a_production_safety_hardening.md`).
- Interactive docs are at `/docs`.

## Migrations (Alembic)

```bash
alembic upgrade head                 # apply
alembic revision --autogenerate -m "describe change"
alembic upgrade head --sql           # print SQL without a database
```

Downgrading below `0008_dispatch_reassignment` cannot keep
`dispatch_reopened` job events: the older schema doesn't allow the type and
no older type means the same thing. The downgrade refuses while any exist.
To go ahead, back up `job_events` and pass the explicit, destructive flag
(other events are kept):

```bash
alembic -x discard_dispatch_reopened_events=true downgrade 0007_training_assessment
```

The URL is read from `DATABASE_URL`. The baseline revision `0001_baseline` is
empty, because domain tables start in later modules.

## Tests

```bash
pytest
```

The tests need no PostgreSQL server. They use SQLite or a stub database and
an unreachable PostgreSQL URL.

## Authentication (current scope)

Routes depend on `get_current_worker`, which returns an
`AuthenticatedWorker(worker_id, workforce_type)` with a workforce type of
`employee` or `vendor_worker`.

- **Production authentication (OTP / identity provider) is not implemented.**
  It will be added later as another `AuthProvider`. With no provider
  configured, authenticated routes return 503 `unavailable`.
- **Dev/test only:** set `ENABLE_DEV_AUTH=true` (never allowed with
  `APP_ENV=production`). Then send
  `Authorization: Bearer dev:<worker_id>:<employee|vendor_worker>`.
  This token is unsigned, so anyone can claim any identity.
- Helpers:
  - `require_workforce_type(...)` returns 403 `forbidden` for other
    workforce types.
  - `ensure_worker_owns(worker, owner_id)` returns 403 `forbidden` when a
    resource belongs to another worker.
- `GET /api/v1/auth/me` returns the current identity.

### Customer API identity (Module 55E-1)

`/api/v1/customer/...` authenticates through one `CustomerIdentityProvider`
(`app/customers/identity.py`), chosen by `CUSTOMER_AUTH_PROVIDER`:

| Value | Token | Where |
| --- | --- | --- |
| `dev` | `dev-customer-account:<customer_id>` (unsigned, Module 54) | development/test with `ENABLE_DEV_AUTH=true` |
| `firebase` | a Firebase ID token for `FIREBASE_PROJECT_ID`, signed by Google, from an accepted sign-in kind (below) | required in production; allowed anywhere |

Production refuses to start unless `CUSTOMER_AUTH_PROVIDER=firebase`,
`FIREBASE_PROJECT_ID` is set, `ENABLE_DEV_AUTH` is false,
`FIREBASE_AUTH_EMULATOR_HOST` is unset, `FIREBASE_ACCEPTED_SIGNIN_KINDS` is
stated explicitly (and `WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS` too when
`WORKER_AUTH_PROVIDER=firebase`) and `FIREBASE_CHECK_REVOKED=true`. Per-request verification
needs no credentials (Google's public certificates; `check_revoked=False`).
Bad tokens are 401 with `WWW-Authenticate: Bearer`; certificate-fetch
failures are 503. The customer routes are mounted whenever a provider
exists; the `/dev/...` routes stay dev-only.

**Sign-in kinds (R1 identity, `00_PROJECT_DOCUMENTATION/R1_IDENTITY_DESIGN.md` §7).**
`FIREBASE_ACCEPTED_SIGNIN_KINDS` for the Customer API and, separately (R1-FU1),
`WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS` for the Worker API (both default `phone`, same values;
production must state the worker setting too when `WORKER_AUTH_PROVIDER=firebase`):

| Kind | Accepted when | Identity |
| --- | --- | --- |
| `phone` | `firebase.sign_in_provider == "phone"`, E.164 `phone_number` | uid + `phone_number`, `method="phone"` |
| `custom` | `firebase.sign_in_provider == "custom"` and `eh_v == 1` and `eh_role` = `customer` (Customer API) / `partner` (Worker API) and E.164 `eh_phone` and numeric `eh_pv_at` at most 60 s in the future (`CLAIM_CLOCK_SKEW_SECONDS`, clock skew) | uid + `eh_phone`, `method="custom"` |

Only the `eh_*` claims set by the ECOHOMELY login functions are trusted on a
custom-token session (a `phone_number` there is ignored); the role check is
in the verifier, so a customer token never passes the Worker API and vice
versa. `auth_provider` stays `firebase`, so uid mappings and worker links are
unchanged.

**Revocation on sensitive routes (R1 identity O-5).** The payment routes
(`GET /customer/jobs/{id}/payment`, `POST .../payment/verify`), the customer
cancellation (it refunds), the customer extra-work decision (it approves
extra charges) and the applicant KYC document route (incl. the bank
document) verify with `check_revoked=True`: a revoked session or a
disabled / deleted Firebase user is 401, and a check that cannot run is 503
(fail closed). That needs Application Default Credentials with Firebase
Authentication read access (`FIREBASE_CHECK_REVOKED=true`, required in
production). Other routes see a revocation when the ID token expires (≤ 1 h)
or through the 05 kill switch (`customers.active`, worker link / status).

**Identity mapping (Module 55E-2).** A Firebase UID maps to one internal
customer through `customers.auth_provider` + `customers.auth_subject`
(unique). The app calls `POST /api/v1/customer/session` after sign-in: an
existing UID returns its account (200); a new UID creates one (201) and must
send `{"name": ...}`. The phone (`customers.phone_e164`, unique) comes only
from the verified token, is never used to look an account up and **never
links an existing account** — a new UID whose phone is already registered
gets 409 with `error.details.reason = "phone_in_use"`. Other customer routes
only resolve an existing mapping (an unmapped UID is 401). Dev customers keep
no mapping and work only with the dev principal. Details:
`docs/customer_app_booking_api.md`.

## Error format

```json
{"error": {"code": "conflict", "message": "…", "details": null}}
```

| code | HTTP status |
|---|---|
| `unauthorized` | 401 |
| `forbidden` | 403 |
| `not_found` | 404 |
| `validation` | 422 |
| `conflict` | 409 |
| `unavailable` | 503 |
| `internal` | 500 |

The codes match the Worker App's `RepositoryFailureKind`. Raise
`ApiError(ErrorCode.X, "message")` from routes.

## Structure

```
app/
  main.py            app factory, router + error registration
  __main__.py        `python -m app`
  core/              config (settings), errors, logging
  db/                base.py (Base + naming convention), session.py (engine/session/health check)
  auth/              identity, dependencies, dev-only provider, /auth/me
  api/health.py      GET /health (liveness), GET /ready (readiness)
  api/v1/router.py   /api/v1 router registry
alembic/             migration environment + versions/
tests/
```

## Worker + Job read slice (Module 21)

Tables are `workers`, `jobs` and `job_offers`, created by migrations
`0002_workers_and_jobs` and `0003_job_actions_and_offers` (completion tables:
see Module 23 below). `jobs.assigned_worker_id` is a foreign key to
`workers.id`, indexed together with `scheduled_at`. Status, priority and
workforce type are text columns with CHECK constraints. Their values are the
Worker App's enum names in snake_case, one-to-one (`app/jobs/enums.py`).

| Endpoint | Auth | Notes |
|---|---|---|
| `GET /api/v1/worker/me` | bearer | The current worker's own profile only |
| `GET /api/v1/worker/jobs` | bearer | `{"items": [...]}`: jobs assigned to the current worker |
| `GET /api/v1/worker/jobs/{job_id}` | bearer | 404 `not_found` if unknown; 403 `forbidden` if it's another worker's job |
| `POST /api/v1/worker/jobs/{job_id}/accept` | bearer | OFFERED/ASSIGNED → ACCEPTED |
| `POST …/start-journey` | bearer | ACCEPTED → EN_ROUTE |
| `POST …/arrive` | bearer | EN_ROUTE → ARRIVED. Body `{latitude, longitude, accuracy_meters?}`, must be within 150 m and accuracy ≤ 100 m (422 otherwise) |
| `POST …/confirm-scope` | bearer | ARRIVED → SCOPE_CONFIRMED |
| `POST …/start` | bearer | SCOPE_CONFIRMED → IN_PROGRESS |
| `GET /api/v1/worker/offers[?status=]` | bearer | The worker's offers, newest first |
| `GET /api/v1/worker/offers/{offer_id}` | bearer | 404 / 403 as for jobs |
| `POST /api/v1/worker/offers/{offer_id}/accept` | bearer | Accepts the offer **and** its job in one transaction |
| `POST /api/v1/worker/offers/{offer_id}/reject` | bearer | Body `{reason}`, required and non-blank |

Job transitions follow the app's lifecycle map (`app/jobs/transitions.py`).
Any other move returns 409 `conflict` and changes nothing. Writes are
compare-and-set, so a concurrent change also returns 409 rather than being
overwritten. Offer expiry is applied with the server clock whenever offers
are read or acted on; there are no background timers.

### Development seed

The seed mirrors the app's mock data. It refuses to run in production.

```bash
alembic upgrade head
python -m app.dev.seed
```

| Worker | Type | Phone | Dev token |
|---|---|---|---|
| `w-1001` | vendor | 9876543210 | `dev:w-1001:vendor_worker` |
| `w-2002` | employee | 9123456780 | `dev:w-2002:employee` |

### Point the Worker App at it

```bash
flutter run --dart-define=ECOHOMELY_DATA_SOURCE=remote \
  --dart-define=ECOHOMELY_API_BASE_URL=http://127.0.0.1:8000 \
  --dart-define=ECOHOMELY_DEV_TOKEN=dev:w-1001:vendor_worker
```

Sign in with that worker's phone number. Use `http://10.0.2.2:8000` from an
Android emulator. Sign-in (the profile), jobs (reads, accept → start, and the
completion flow) and job offers use the backend; everything else stays on
mocks.

## Job completion slice (Module 23)

Migration `0004_job_completion` adds `jobs.checklist_completed_at` /
`evidence_submitted_at` and the tables `job_checklist_items` (PK
`job_id, item_id`), `job_evidence`, `customer_confirmations` (one per job),
`quality_reviews` (one per job, FK to the issue it raised) and
`quality_issues`. All FK to `jobs` with indexes on `job_id`; CHECK
constraints enforce the enum values, that a decline has a reason, and that
a failed review has a reason and a linked issue.

| Endpoint | Principal | Notes |
|---|---|---|
| `GET /api/v1/worker/jobs/{id}/checklist` | worker | Server catalog before submission, stored record after |
| `POST …/checklist` | worker | IN_PROGRESS → CHECKLIST_COMPLETED. Body `{items: [{item_id, completed, notes?}]}`; every required catalog item must be completed (422) |
| `GET …/evidence` | worker | Stored evidence references |
| `POST …/evidence` | worker | CHECKLIST_COMPLETED → EVIDENCE_SUBMITTED. Body `{items: [{type, reference, captured_at?, note?}]}`; needs `before` and `after` (422). Opens a PENDING customer confirmation |
| `GET …/customer-confirmation` | worker | Read-only |
| `GET …/quality-review` | worker | Read-only: review + issues |
| `POST /api/v1/dev/customer/jobs/{id}/confirmation` | customer | `{decision: confirmed}` → CUSTOMER_CONFIRMATION → QUALITY_REVIEW (one transaction, PENDING review opened). `{decision: declined, reason}` → recorded, job stays EVIDENCE_SUBMITTED |
| `POST /api/v1/dev/quality/jobs/{id}/review` | quality reviewer | `{result: passed}` → COMPLETED. `{result: failed, reason, issue_type?}` → RE_CLEAN_REQUIRED with an OPEN linked quality issue |

The checklist catalog (`app/jobs/checklist_catalog.py`) is a copy of the
Worker App's `ChecklistCatalog`; keep them in sync.

**Decision principals are dev-only.** There is no production customer or
quality-reviewer identity yet. With `ENABLE_DEV_AUTH=true` (never in
production) the decision routes are mounted and accept
`Bearer dev-customer:<job_id>` (that job's customer only) or
`Bearer dev-quality:<reviewer_id>`. A worker token there is 403, so a
worker can never confirm or pass their own job. Without dev auth the
routes do not exist.

```bash
# e.g. confirm job-1001 as its customer, then pass quality review
curl -X POST localhost:8000/api/v1/dev/customer/jobs/job-1001/confirmation   -H "Authorization: Bearer dev-customer:job-1001" -H "Content-Type: application/json"   -d '{"decision": "confirmed"}'
curl -X POST localhost:8000/api/v1/dev/quality/jobs/job-1001/review   -H "Authorization: Bearer dev-quality:qa-1" -H "Content-Type: application/json"   -d '{"result": "passed"}'
```

The Worker App's dev simulators can do the same in remote mode when run
with `--dart-define=ECOHOMELY_DEV_DECISIONS=true`.

## Job event history (Module 24)

Migration `0005_job_events` adds `job_events` (integer id, FK `job_id` →
`jobs` ON DELETE RESTRICT, index `(job_id, created_at, id)`, CHECKs on
event type, actor type and statuses). Every status change goes through
`app.jobs.transitions.compare_and_set`, which appends the event in the same
transaction; non-status events (`offer_rejected`, `customer_declined`) use
`app.jobs.events.record_job_event` from the service layer. Metadata is
minimal: arrival location, completed checklist item ids, evidence
count/types, offer id, reasons, issue id.

`GET /api/v1/worker/jobs/{id}/events` returns the history (owner only),
oldest first with insertion order breaking ties.

## Dispatch foundation (Module 25)

Not the final dispatch engine: candidate discovery, a deterministic
foundation ranking, and one offer for one worker.

- **Readiness data** (migration `0006_dispatch_foundation`):
  `worker_availability` (current status), `worker_capacity` (max),
  `worker_skills`, `worker_qualifications`. These mirror the Worker App's
  models. Module 26 adds their APIs. A worker with no availability or no
  capacity record is **not** dispatchable (`availability_not_set` /
  `capacity_not_set`).
- **Kept separate:** eligibility (`app/eligibility/service.py`, the app's
  Module 12 rule), availability and capacity (`app/availability/service.py`;
  workload is derived from open assigned jobs plus live pending offers), and
  ranking (`app/dispatch/ranking.py`, replaceable). `DispatchService`
  (`app/dispatch/service.py`) composes them and records every exclusion
  reason.
- **Foundation ranking:** active → eligible → available → has capacity →
  lower workload → `worker_id`. No scores or weights.
- **Offer:** only a READY_FOR_DISPATCH, unassigned job with no pending
  offer. One transaction does READY_FOR_DISPATCH → OFFERED (guarded, with an
  `offered` job event, actor `system`) plus one PENDING `job_offers` row. The
  job is assigned when the worker accepts it (Module 22). A partial unique
  index forbids two pending offers of the same job to the same worker. There
  is no retry, reassignment, fan-out or background work.

| Endpoint (dev auth only) | Principal | Notes |
|---|---|---|
| `POST /api/v1/dev/dispatch/jobs/{id}/preview` | `dev-operations:<id>` | Body `{workforce_type?}`. Ranked candidates with exclusion reasons; changes nothing |
| `POST /api/v1/dev/dispatch/jobs/{id}/offer` | `dev-operations:<id>` | Body `{valid_for_minutes, worker_id?, workforce_type?}`. Without `worker_id`, the top dispatchable candidate |

The seed adds `job-1005` (Cleaning, ready for dispatch) and readiness rows
for both dev workers.

## Availability & capacity (Module 26)

| Endpoint | Principal | Notes |
|---|---|---|
| `GET /api/v1/worker/availability` | worker | Own record; `status: null` if never set (not dispatchable) |
| `PUT /api/v1/worker/availability` | worker | Body `{status: available\|unavailable\|on_break, reason?}`; no worker id; `updated_at` from the server clock |
| `GET /api/v1/worker/capacity` | worker | `max_capacity` (null if not configured), derived `current_workload`, `has_capacity`, `as_of` |
| `PUT /api/v1/dev/operations/workers/{id}/capacity` | `dev-operations:<id>` (dev auth only) | Body `{max_capacity: 1..20}` |

Workload is never stored or settable: it is derived on every read from open
assigned jobs plus live pending offers (the Module 25 definition).

## Service territories (Module 30)

An explicit operations-managed dispatch constraint (migration
`0009_service_territories`): `service_territories`, `worker_service_territories`
(one row per worker+territory, deactivated rather than deleted) and a
nullable `jobs.territory_id`.

- A job with a territory is offered only to workers with an **active**
  assignment to that **active** territory; others get the exclusion reason
  `territory_not_covered`. Preview shows `territory_id` and each
  candidate's `territory_covered` (null when the job has no territory).
- A job without a territory (every existing/dev job) is not filtered:
  dispatch behaves exactly as before.
- Territory is **not** the worker's current GPS location, grants **no**
  service eligibility (skills, qualifications, availability and capacity
  still apply), and does **not** affect ranking.
- Workers can only read their own assignments; they can never assign
  themselves or (de)activate one. Territory changes write no job events.

| Endpoint | Principal | Notes |
|---|---|---|
| `GET /api/v1/worker/territories` | worker | Own assignments, active or not, with each territory's state |
| `PUT /api/v1/dev/operations/territories/{id}` | `dev-operations:<id>` (dev auth only) | Body `{name?, code?, active?}`; creating needs `name` + `code` (unique, 409); `active` defaults to true |
| `PUT /api/v1/dev/operations/workers/{id}/territories/{territory_id}` | `dev-operations:<id>` (dev auth only) | Body `{active}`; creates or updates the single assignment row |
| `PUT /api/v1/dev/operations/jobs/{id}/territory` | `dev-operations:<id>` (dev auth only) | Body `{territory_id \| null}`; only while unassigned and REQUESTED / VALIDATED / READY_FOR_DISPATCH (409 otherwise) |

## Territory coverage (Module 31)

Read-only operations queries (`app/territories/coverage.py`), derived on
every call from workers, territories, assignments, skills and
qualifications — nothing is stored, cached or changed. Three separate
layers:

- **Territory coverage:** active worker + active territory + active
  assignment.
- **Service coverage:** territory coverage + eligible for the service (the
  Module 27 rule: active skill and approved qualification). A skill without
  an approved qualification, or an inactive skill, is not coverage.
- **Current dispatchability:** the existing dispatch evaluation
  (`DispatchService.evaluate_candidates`, the same code dispatch uses for a
  job) for the service in the territory, in ranking order. No job is
  involved, so job-specific exclusions (`previously_offered`) don't apply.

Coverage is structural: it is **not** availability and **not** capacity —
a territory stays covered while its workers are unavailable or at
capacity; only `currently_dispatchable` reflects that. Coverage never
changes dispatch ranking, and nothing assigns workers automatically. The
service catalog has no active/inactive flag, so every catalog service is
reported. Workers (and customer/quality principals) get 403.

| Endpoint (dev auth only, `dev-operations:<id>`) | Notes |
|---|---|
| `GET /api/v1/dev/operations/territories` | Active territories by code: `worker_count`, `service_count`, `workers`, `services`, `missing_services` |
| `GET /api/v1/dev/operations/territories/uncovered` | Active territories with no covering worker |
| `GET /api/v1/dev/operations/territories/coverage-gaps` | Active territories missing any catalog service |
| `GET /api/v1/dev/operations/territories/{id}/coverage` | One territory's summary (an inactive one reports no coverage); 404 unknown |
| `GET /api/v1/dev/operations/territories/{id}/workers` | Covering workers and the services each gives the territory |
| `GET /api/v1/dev/operations/territories/{id}/services` | Every catalog service: `structurally_covered`, `eligible_worker_count`, `workers` |
| `GET /api/v1/dev/operations/territories/{id}/services/{service_id}/coverage` | `structurally_covered` + `eligible_worker_count`, and separately `currently_dispatchable` + `dispatchable_worker_count` + `dispatchable_workers` |

## Workforce-segmented coverage (Module 32)

Workforce type (`employee`, `vendor_worker`, read from the worker record —
never from the territory assignment) is a reporting dimension of the
Module 31 coverage queries. Employees and vendor workers are both
first-class: no workforce preference, ratio or target is applied anywhere,
and dispatch ranking and worker selection are unchanged.

- Every coverage route takes an optional `?workforce_type=employee|vendor_worker`
  (anything else is 422). Without it, the existing top-level fields are
  unchanged (whole workforce) and the new `workforce` object holds both
  segments separately; with it, the top-level fields and `workforce` hold
  only that segment.
- Territory summaries add `workforce.{type}` (`worker_count`,
  `service_count`, `workers`, `services`, `missing_services`) and
  `workforce_coverage` per catalog service.
- `workforce_coverage` is a factual label — `both`, `employee_only`,
  `vendor_only` or `neither` — of structural service coverage. One-sided
  coverage is not reported as a failure.
- Service coverage (`/services`) adds `workforce.{type}`
  (`eligible_worker_count`, `workers`). The service coverage route adds, per
  type, structural coverage and, separately, current dispatchability
  (computed by dispatch's own requested-workforce filter, in ranking order).
- `uncovered` and `coverage-gaps` with a filter report what is uncovered or
  missing for that workforce type.
- Structural coverage stays separate from current dispatchability; still
  read-only, no events, operations-only (workers get 403).

## Current scope

The current scope is the foundation (configuration, database, migrations,
health check, auth boundary, error format) plus read-only worker profile
and job endpoints, the worker's job actions (accept → in progress), job
offers, and the completion flow (checklist → evidence → customer
confirmation → quality review → completed / re-clean required). Re-clean
scheduling, file storage, production customer/quality identity and
earnings are not implemented.
