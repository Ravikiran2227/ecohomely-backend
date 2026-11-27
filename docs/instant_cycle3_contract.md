# ECOHOMELY Instant — Cycle 3 contract (operational features)

Status: **implemented locally, awaiting Owner review** (2026-11-11). Nothing committed,
pushed, deployed or migrated outside disposable local databases. Alembic head
**`0025_instant_cycle3`** (revises `0024_instant_batch_a`). Migration 0025 is
**additive only**: new tables, no change to any existing table or constraint, so
every Cycle 1/2 and Regular Services response is byte-identical while the flags
are off.

Conventions as v1/Cycle 2: money = integer minor units + ISO 4217; UTC ISO 8601;
error envelope `{"error": {"code", "message", "details"}}`; `Idempotency-Key`
header pattern as for customer bookings. Operations routes exist twice like every
Operations route: `/api/v1/dev/operations/...` (dev principals, never production)
and `/api/v1/operations/...` (Entra staff with the `operations` grant).

## 0. Dependency review (summary)

| Feature | Depends on | Shared files (single owner: backend) |
|---|---|---|
| OTP | jobs/transitions (gate on `confirm-scope`, `evidence`), customers ownership | `app/jobs/router.py` (2 gate calls) |
| Devices + notifications | job events (`record_job_event` = the single choke point of every status change), offers | `app/jobs/events.py` (1 hook), `app/db/session.py` (session flag) |
| Extra work | jobs (window = scope-change window), pricing GST | none |
| Auto dispatch + offer expiry | `DispatchService.offer_job` / `reconcile` (unchanged), maintenance lease | none |
| Onboarding / KYC | worker identity (Firebase verification), `workers` | none |
| Ops alerts | read-only over all of the above | none |

Client work depends only on this document and the exported fixtures (`*.cycle3_*`).
Regular Services (four-service bodies, Module 54 intake, scope changes, incidents)
are not changed.

## 1. Flags (all default `false`)

| Setting | Effect while on | Refused when |
|---|---|---|
| `INSTANT_OTP_ENABLED` | customer OTP routes; worker OTP verify; **gates** `confirm-scope` (start OTP) and evidence submission (end OTP) | production with the public dev pepper (`INSTANT_OTP_PEPPER` unset) |
| `INSTANT_OTP_PEPPER` (SecretStr) | HMAC key for code hashes | ≥ 32 chars when set |
| `INSTANT_OTP_TTL_MINUTES` (10, 1–60) · `INSTANT_OTP_MAX_ATTEMPTS` (5, 1–10) · `INSTANT_OTP_MAX_ISSUES` (5, 1–20) · `INSTANT_OTP_ISSUE_COOLDOWN_SECONDS` (30, 0–600) | limits | |
| `INSTANT_NOTIFICATIONS_ENABLED` | device-token routes, in-app notification feeds, notification outbox writes on job events and offers | — |
| `NOTIFICATION_PROVIDER` (`mock`) | `mock` (never delivers; marks `simulated`) or `fcm` | `fcm` without `FCM_CREDENTIALS_FILE`; `mock` + notifications in production |
| `INSTANT_EXTRA_WORK_ENABLED` | worker proposals, customer decisions, Ops visibility | — |
| `INSTANT_EXTRA_WORK_MAX_MINOR` (500 000 = ₹5 000, ex-GST) | per-item cap | |
| `INSTANT_AUTO_DISPATCH_ENABLED` | `python -m app.autodispatch.ops run` does work; Ops dispatch-attempt reads | — |
| `INSTANT_OFFER_TTL_MINUTES` (10, 1–240) · `INSTANT_AUTO_DISPATCH_MAX_ATTEMPTS` (5, 1–50) | offer validity; attempts before a job is left to Ops (alert) | |
| `INSTANT_WORKER_ONBOARDING_ENABLED` | applicant routes, Ops application/KYC review | — |
| `INSTANT_KYC_REQUIRED_DOCUMENTS` (`aadhaar,bank,photo`) | documents that must be `verified` before approval | unknown type |
| `INSTANT_OPERATIONS_ALERTS_ENABLED` | `GET /operations/alerts` | — |

## 2. OTP (start / completion of service)

Rules (Owner brief "Secure OTP generation, expiry and attempt limits"):
- 6 digits from `secrets.randbelow`; stored only as HMAC-SHA256(pepper, `job_id|purpose|code`);
  compared in constant time. The code is returned **once**, to the owning customer, at issue.
- `start`: issuable while the job is `accepted`/`en_route`/`arrived`; verifiable while `arrived`.
  `completion`: issuable and verifiable while `in_progress`/`checklist_completed`.
- One `active` code per job + purpose. Issuing again supersedes it (cooldown
  `INSTANT_OTP_ISSUE_COOLDOWN_SECONDS`, at most `INSTANT_OTP_MAX_ISSUES` issues per purpose).
- A code expires after `INSTANT_OTP_TTL_MINUTES`; after `INSTANT_OTP_MAX_ATTEMPTS` wrong
  entries it is `locked` (the customer must issue a new one). Worst case per purpose:
  issues × attempts = 25 guesses in 10⁶.
- With the flag on: `POST /worker/jobs/{id}/confirm-scope` → 409 `otp_required`
  (`details.purpose = "start"`) until the start code is verified; `POST /worker/jobs/{id}/evidence`
  → 409 `otp_required` (`"completion"`) until the completion code is verified. Off: unchanged.

### Customer
`GET /api/v1/customer/jobs/{id}/otp` →
```json
{"booking_id": "job-…", "items": [
  {"purpose": "start", "required": true, "issuable": true, "verified": false, "verified_at": null,
   "active_expires_at": null, "attempts_remaining": null, "issues_remaining": 5},
  {"purpose": "completion", "required": true, "issuable": false, "verified": false, ...}]}
```
`POST /api/v1/customer/jobs/{id}/otp` `{"purpose": "start"|"completion"}` → 201
`{"purpose", "code": "483920", "expires_at", "issues_remaining"}`.
409 `details.reason`: `otp_not_issuable` (job status), `otp_already_verified`,
`otp_issue_cooldown` (`retry_after_seconds`), `otp_issue_limit`. 404/403 as bookings.

### Worker
`POST /api/v1/worker/jobs/{id}/otp/verify` `{"purpose", "code": "^[0-9]{6}$"}` → 200
`{"purpose", "verified": true, "verified_at"}` (idempotent once verified: same body).
422 `otp_invalid` (`attempts_remaining`) · 409 `otp_not_issued` / `otp_expired` / `otp_locked` /
`otp_not_verifiable` (job status). 404/403 as worker jobs. The code is never logged or echoed.

## 3. Device tokens and notifications

`PUT /api/v1/customer/devices` and `PUT /api/v1/worker/devices`
`{"token": "<FCM registration token, 1–4096>", "platform": "android"|"ios"|"web"}` → 200
`{"id": "dev-…", "platform", "active": true, "registered_at", "last_seen_at"}` — never the token.
Re-registering the same token (keyed on its SHA-256) moves it to the caller (a phone has one
signed-in user). `DELETE …/devices/{id}` → 204 (own devices only; 404 otherwise).

Outbox `notifications` (one row per recipient + event). Written in the same transaction as the
job event that causes it, so a rolled-back change never notifies.

| Trigger (job event) | Recipient | `category` |
|---|---|---|
| `offered` | the offered worker | `offer_new` |
| `dispatch_reopened` with `reason: offer_expired` | that worker | `offer_expired` |
| `accepted`, `journey_started`, `arrived`, `started`, `evidence_submitted`, `quality_passed`, `payment_captured` | the booking's customer | `booking_update` |
| `cancelled` | customer + assigned worker | `booking_cancelled` / `job_cancelled` |
| `no_show` | customer | `booking_update` |
| extra work proposed / decided | customer / worker | `extra_work_proposed` / `extra_work_decided` |

Texts are generic (service name + status); never an address, phone or OTP.

Feeds: `GET /api/v1/customer/notifications?limit=&offset=` and `GET /api/v1/worker/notifications`
→ `{"items": [{"id", "category", "title", "body", "job_id", "offer_id", "created_at", "read_at",
"delivery": "pending"|"simulated"|"sent"|"failed"|"no_device"}], "unread": n, ...page}`;
`POST …/notifications/{id}/read` → the item.

Delivery: `python -m app.notifications.ops deliver [--batch N]` (lease
`notifications-deliver`; exit 0/1/2 off/3 locked). `mock` marks `simulated` — **no push is sent
and none is claimed**. `fcm` sends through Firebase Admin Messaging with the service-account file;
`sent` means *accepted by FCM*, never "delivered to the phone". Unregistered tokens are deactivated.

## 4. Extra work (priced proposal + customer approval)

Separate from Phase 2.8D scope changes (unchanged: Ops-decided, no money).
- Worker proposes on their own job while `arrived`/`scope_confirmed`/`in_progress`/
  `checklist_completed`: `POST /api/v1/worker/jobs/{id}/extra-work` (Idempotency-Key)
  `{"title" 1–120, "description" 1–2000, "amount_minor" 1–INSTANT_EXTRA_WORK_MAX_MINOR}` → 201.
  GST = round-half-up(amount × `INSTANT_GST_RATE_BPS`/10 000); total = amount + GST; currency INR.
  At most one `proposed` item per job (409 `extra_work_pending`).
- `POST /worker/extra-work/{item}/withdraw` (while `proposed`). `GET /worker/jobs/{id}/extra-work`.
- Customer: `GET /api/v1/customer/jobs/{id}/extra-work`; `POST
  /customer/jobs/{id}/extra-work/{item}/decision` `{"decision": "approved"|"declined",
  "reason"?}` → item. Compare-and-set on `proposed`: 409 `extra_work_already_decided`;
  409 `job_not_accepting_extra_work` once the job left the window.
- **No charge is made in Cycle 3.** Every item carries `charge_status: "not_collected"`.
  Approval is the only path that could ever lead to a charge (rule: never charge without
  customer approval); how an approved amount is collected (second online order, or settled
  offline) is an **Owner decision** (blocker C3-B2).
- Item: `{"id", "job_id", "status": "proposed"|"approved"|"declined"|"withdrawn", "title",
  "description", "amount_minor", "gst_rate_bps", "gst_minor", "total_minor", "currency",
  "charge_status", "proposed_at", "decided_at", "decision_reason"}`. Ops additionally see
  `worker_id` and the append-only `events`.
- Ops: `GET /operations/extra-work?status=&job_id=&limit=&offset=`, `GET /operations/extra-work/{id}`.

## 5. Automated dispatch and offer expiry

`python -m app.autodispatch.ops run [--batch N] [--max-minutes M]` (lease `auto-dispatch`;
scheduled every minute at go-live — nothing is scheduled). Each run, oldest job first, each job
its own transaction:
1. `reconcile`: due `pending` offers → `expired`; the job returns to `ready_for_dispatch`
   (existing Module 29 path: event `dispatch_reopened`, worker notified `offer_expired`).
2. a `ready_for_dispatch` job with fewer than `INSTANT_AUTO_DISPATCH_MAX_ATTEMPTS` attempts is
   offered to the **top-ranked** candidate (`DispatchService.offer_job`, unchanged rules:
   eligibility, availability, capacity lock, territory, schedule, previously-offered excluded),
   valid `INSTANT_OFFER_TTL_MINUTES`.
3. every outcome is an append-only `dispatch_attempts` row: `offered` | `no_candidate` | `skipped`
   (`attempt_limit`, `not_dispatchable`) | `failed`, with `run_id`, worker/offer ids and reason.
Payment gate (Cycle 2) still applies through `compare_and_set`.

Ops (flag on): `GET /operations/dispatch-attempts?job_id=&outcome=&limit=&offset=`.
Manual reassignment = the existing routes: expire/withdraw an offer
(`POST /operations/offers/{id}/expire`), release a pre-assignment, then
`POST /operations/dispatch/jobs/{id}/offer {"worker_id"}`.

## 6. Worker onboarding and KYC

Applicant identity: a verified worker sign-in (Firebase Phone, worker project) that is **not
linked** to a worker. Dev: bearer `dev-applicant:<uid>:<+91XXXXXXXXXX>` (dev auth only).
- `POST /api/v1/worker/applications` `{"name", "service_categories": [service ids, 1–5],
  "preferred_area"?}` → 201 (one open application per UID; 409 `application_exists`). The phone
  comes from the verified token, never the body.
- `GET /api/v1/worker/applications/me` → application + documents (404 none).
- `PUT /api/v1/worker/applications/me/documents/{doc_type}` (`aadhaar|pan|bank|photo`)
  `{"number_last4"?: "^[0-9A-Za-z]{4}$", "declaration": true}` → document `submitted`.
  **Only the last 4 characters are accepted — never a full Aadhaar/PAN/account number; no images
  are stored this cycle** (blocker C3-B4).
- Statuses: application `submitted` → `under_review` → `approved` | `rejected`;
  document `submitted` → `verified` | `rejected` (resubmission returns it to `submitted`).
- Ops: `GET /operations/worker-applications?status=`, `GET …/{id}`,
  `POST …/{id}/start-review`, `POST …/{id}/documents/{doc_type}/decision`
  `{"decision": "verified"|"rejected", "reason"?}`, `POST …/{id}/decision`
  `{"decision": "approved"|"rejected", "reason"?, "workforce_type"?, "service_category"?}`.
  Approval needs every `INSTANT_KYC_REQUIRED_DOCUMENTS` document `verified` (409
  `kyc_incomplete`) and **creates the `workers` row linked to the applicant's UID** (an explicit
  Operations action, as the identity rule requires). The worker is not dispatchable until Ops
  set skills, qualifications, availability, capacity, territory and schedule (existing routes).
- Append-only `worker_application_events`.

## 7. Operations alerts (read-only, computed)

`GET /api/v1/operations/alerts` → `{"generated_at", "items": [{"kind", "severity":
"high"|"medium"|"low", "job_id"?, "reference_id"?, "since", "message"}]}`. Kinds:
`dispatch_no_candidate`, `dispatch_attempts_exhausted`, `offer_expired_unreassigned`,
`ready_for_dispatch_stale` (> 30 min), `payment_pending_overdue`, `extra_work_pending`
(> 15 min), `worker_application_waiting` (> 24 h), `notification_failed`. Nothing is sent: the
Management App polls it (blocker C3-B3: who is alerted out of hours).

## 8. Schema (0025, additive)

`job_otps`, `device_tokens`, `notifications`, `extra_work_items`, `extra_work_events`
(append-only), `dispatch_attempts` (append-only), `worker_applications`,
`worker_kyc_documents`, `worker_application_events` (append-only). Downgrade is refused while
any of these tables holds a row, and always offline.
