# ECOHOMELY Instant: Cycle 4 contract (backend first)

The Owner authorised Cycle 4 ("move toward real operational readiness"). This contract extends Cycles 1–3 without changing any recorded request or response. Everything new is behind a flag that defaults to **off**. Production integrations stay disabled until they are configured. Where a business policy is missing, it is listed under *Owner decisions* (§9) rather than invented.

## 0. Dependency review

| Workstream | Builds on | Gap closed in Cycle 4 |
|---|---|---|
| 1 Firebase notifications | Cycle 3 outbox, `FcmPushProvider` (firebase-admin 6.9.0 already pinned), device registration | deep-link `route`, delivery tracking per device, retry with backoff, Ops delivery view, client FCM SDK (`firebase_messaging`) |
| 2 Worker authentication | Firebase phone sign-in (`WorkerIdentityProvider`), Ops identity link/unlink, Cycle 3 onboarding (approval links the UID) | app keeps the Firebase session on `worker_not_linked` and uses it for onboarding; approval creates an **inactive** worker; machine-readable `worker_inactive` |
| 3 Admin workforce | existing worker setup (territory, skills, qualifications, capacity, schedule), Cycle 3 KYC review | activation/deactivation with reason + audit, dispatch readiness, onboarding history in one place |
| 4 Automated operations | Cycle 3 CLIs (`autodispatch.ops`, `notifications.ops`) with leases | one scheduler process: dispatch, offer expiry, delivery, (escalation); backoff; heartbeats; monitoring + alerts; safe restart |
| 5 Security R5 | R5 image + documented advisories | rescan; only the approved pinned-upgrade pattern; individual documentation (`docs/cycle4_r5_image_review.md`) |
| 6 Extra-work payment | Cycle 3 extra work (`charge_status = not_collected`), Cycle 2 payments | architecture only (`docs/cycle4_extra_work_payment_architecture.md`); **no collection** |
| 7 Operational alerts | Cycle 3 computed alerts | acknowledgement, escalation records, out-of-hours notifier interface (mock) |

Reused unchanged: error envelope, `OperationsActor`, `CurrentWorker`/`CurrentWorkerRecord`, `CurrentApplicant`, `DbSession`, `Now`, leases (`maintenance_locks`), `record_job_event`, the `/dev/operations` → `/operations` re-mount, append-only triggers (0023 function).

## 1. Flags and settings (all default off / empty)

| Setting | Default | Meaning |
|---|---|---|
| `INSTANT_NOTIFICATIONS_ENABLED` (Cycle 3) | false | also enables everything in §2 |
| `NOTIFICATION_PROVIDER` (Cycle 3) | `mock` | `fcm` needs `FCM_CREDENTIALS_FILE`; production refuses notifications without `fcm` (Cycle 3 rule, unchanged) |
| `INSTANT_WORKER_ACTIVATION_ENABLED` | false | §3 |
| `INSTANT_SCHEDULER_ENABLED` | false | §4; intervals `SCHEDULER_DISPATCH_INTERVAL_SECONDS=60`, `SCHEDULER_OFFER_EXPIRY_INTERVAL_SECONDS=60`, `SCHEDULER_DELIVER_INTERVAL_SECONDS=30`, `SCHEDULER_ESCALATION_INTERVAL_SECONDS=60` (technical defaults, 10–3600) |
| `INSTANT_ALERT_ACKS_ENABLED` | false | §5 alert board and acknowledgement |
| `INSTANT_ALERT_ESCALATION_ENABLED` | false | §5 escalation; requires `INSTANT_ALERT_ESCALATION_AFTER_MINUTES` (no default: Owner decision) and `INSTANT_ALERT_ONCALL_RECIPIENTS` (no default). **Production refuses it**: there is no real out-of-hours channel yet. |

Client flags: the apps keep `ECOHOMELY_INSTANT_CYCLE3_ENABLED` and add `ECOHOMELY_INSTANT_CYCLE4_ENABLED` (requires Cycle 3); admin adds `VITE_INSTANT_CYCLE4_ENABLED`. Real push in the apps additionally needs the Firebase project's messaging set-up (§9).

## 2. Notifications (workstream 1)

**2.1 Deep links.** Every notification carries an app-internal `route` (never a URL or domain):

| Category | Recipient | `route` |
|---|---|---|
| booking updates, `extra_work_proposed`, `booking_cancelled` | customer | `/bookings/{job_id}` |
| `offer_new` | worker | `/offers/{offer_id}` |
| `offer_expired` | worker | `/offers` |
| `job_cancelled`, `extra_work_decided`, other job updates | worker | `/jobs/{job_id}` |
| none of the above | — | `null` |

- Feed items (`GET /customer/notifications`, `GET /worker/notifications`) are **unchanged** (no `route` field, so every recorded Cycle 3 fixture keeps its shape). Apps derive the same route from `category`, `job_id` and `offer_id` with the table above; the push `data` and the Ops view carry it explicitly.
- The push `data` gains `route`. FCM `android.priority` is `high` for `offer_new`, otherwise `normal`.
- Apps must treat an unknown or invalid route as "open the notification list".

**2.2 Token refresh.**
- `PUT /customer/devices` and `PUT /worker/devices` (Cycle 3) are the refresh call. The app sends the new token on every FCM token refresh and after every sign-in.
- Re-sending a known token updates `last_seen_at` and reactivates it.
- A token FCM reports as unregistered or invalid is deactivated (Cycle 3) and recorded as `token_invalid` (2.3).
- On sign-out the app calls `DELETE /…/devices/{id}`.

**2.3 Delivery tracking.**
- New append-only table `notification_deliveries`, with one row per device per attempt:
  - `outcome`: `sent`, `simulated`, `failed` or `token_invalid`
  - `error_code`, `provider_message_id`
- The notification itself keeps `delivery_status`, which is unchanged.

**2.4 Retry.**
- A failed notification gets `next_attempt_at = now + 2^(attempt-1) minutes` (1, 2, 4, 8).
- It stays `failed` after 5 attempts (Cycle 3 `MAX_ATTEMPTS`). The `notification_failed` alert already covers that.
- `due()` selects `pending` notifications, plus `failed` ones that have attempts left and whose `next_attempt_at` is null or has passed.

**2.5 Ops delivery view** (Ops role; flag `INSTANT_NOTIFICATIONS_ENABLED`):
- `GET /dev/operations/notifications?status=&recipient_type=&category=&limit=&offset=` returns `{items:[{id, recipient_type, recipient_id, category, title, job_id, offer_id, route, delivery_status, delivery_attempts, next_attempt_at, last_error, created_at, delivered_at, read_at}], total, limit, offset, has_more}`.
- `GET /dev/operations/notifications/{id}` returns the item plus `deliveries:[{attempt, device_id, platform, outcome, error_code, created_at}]`. Tokens never appear.
- Both are re-mounted under `/operations/...`.

## 3. Worker authentication and activation (workstreams 2 and 3)

**3.1 Firebase onboarding (app side).**
- When `/worker/me` (or any worker call) answers 403 `worker_not_linked`, the Cycle 4 worker app keeps the Firebase session and offers "Apply".
- The same Firebase ID token is the applicant token: `CurrentApplicant` already verifies it with `WorkerIdentityProvider`, and the phone comes from the verified token only.
- No backend change is needed. The dev applicant token stays dev-only.

**3.2 Linking and duplicates.**
- Approval links the applicant's Firebase UID to the new worker (Cycle 3).
- Existing workers are linked only by Ops (`PUT /operations/workers/{id}/identity`, unchanged).
- Approval still refuses `phone_in_use` and `identity_in_use`, and one UID can only ever map to one worker (unique `(auth_provider, auth_subject)`).

**3.3 Admin-controlled activation** (flag `INSTANT_WORKER_ACTIVATION_ENABLED`).
- With the flag on, approval creates the worker **inactive** and records `created_inactive`.
- An inactive worker who signs in gets the existing 403 "This worker account is inactive." with `details.reason = "worker_inactive"`. The reason field is new and is always present.
- `GET /dev/operations/workers/{id}/activation` returns `{worker_id, active, dispatch_ready, missing:[...], open_job_ids:[...], events:[{event_type, reason, actor_id, created_at}]}`.
  - `missing` is drawn from `territory`, `skill`, `qualification`, `capacity`, `schedule`. It is informational: activation is not blocked by it, because readiness criteria are an Owner policy (§9).
- `POST /dev/operations/workers/{id}/activation` takes `{active: bool, reason?: string}`.
  - A reason is **required to deactivate**.
  - Deactivation is refused with 409 `worker_has_open_jobs` (`details.job_ids`) while the worker holds any job between `assigned` and `evidence_submitted`. Ops must reassign first.
  - Pending offers are left to expire, because an inactive worker cannot accept them.
  - Repeating the current state returns 200 and records no new event.
- New append-only table `worker_status_events` holds `created_inactive`, `activated` and `deactivated`, each with `actor_id`, `reason` and `created_at`.
- The applicant's `GET /worker/applications/me` is **unchanged**. A new `GET /worker/applications/me/status` (same applicant token) returns `{application_id, application_status, worker_id, worker_active}` (all nullable except the status fields when an application exists), so the app can show "approved, waiting for activation". An inactive worker's calls answer 403 with `details.reason = "worker_inactive"`.
- **Onboarding history in one place:** `GET /dev/operations/workers/{id}/onboarding` returns `{application (Cycle 3 detail incl. documents and events) | null, activation (as above)}`.

## 4. Automated operations (workstream 4)

`python -m app.scheduler run [--once] [--tasks offer_expiry,auto_dispatch,deliver,alert_escalation]` (flag `INSTANT_SCHEDULER_ENABLED`; exit 2 when disabled).

| Task | Runs when | Does | Lease |
|---|---|---|---|
| `offer_expiry` | always (with scheduler) | expires overdue offers and reopens their jobs (Cycle 3 `reconcile_one`); notifications follow the session flag | `offer-expiry` |
| `auto_dispatch` | `INSTANT_AUTO_DISPATCH_ENABLED` | Cycle 3 `run_auto_dispatch` | `auto-dispatch` |
| `deliver` | `INSTANT_NOTIFICATIONS_ENABLED` | Cycle 3 `run_deliver` (now with tracking and retry) | `notifications-deliver` |
| `alert_escalation` | `INSTANT_ALERT_ESCALATION_ENABLED` | §5.3 | `alert-escalation` |

- **Retry and failure:**
  - A task that errors, or reports problems, is retried after `min(interval × 2^failures, 900 s)`.
  - `consecutive_failures` and `last_error_type` (the type name only) are recorded.
  - One task's failure never stops the others.
- **Safe restart:**
  - Each task holds a lease, so a second scheduler instance skips the locked task (`skipped_locked`) instead of running it twice.
  - A crash leaves at most one lease, which expires after its TTL.
  - Every task is idempotent: it rereads the state and uses compare-and-set.
  - SIGINT/SIGTERM stops the process after the current task finishes.
- **Heartbeats:** new table `scheduler_heartbeats`, one row per task, upserted. It holds `instance_id`, `last_started_at`, `last_finished_at`, `last_status` (`ok`, `problems`, `error` or `skipped_locked`), `consecutive_failures`, `last_error_type`, `next_run_at` and `updated_at`.
- **Monitoring:**
  - `GET /dev/operations/scheduler` returns `{enabled, generated_at, tasks:[{task, enabled, interval_seconds, last_started_at, last_finished_at, last_status, consecutive_failures, last_error_type, next_run_at, stale}]}`.
  - `stale` means the task never finished, or it finished more than `3 × interval + 60 s` ago.
  - When the scheduler flag is on, alerts gain `scheduler_stale` (high) and `scheduler_failing` (high, at 3 or more consecutive failures).

## 5. Operational alerts (workstream 7)

**5.1 Alert key.** `key = "{kind}:{job_id|reference_id|-}:{since ISO}"`. Because `since` is part of the key, a new occurrence of the same condition gets a new key.

- Exception: a `scheduler_stale` alert for a task that has **never finished** has no recorded start, so its `since` is the read time (display only) and its key ends in `:never` (for example `scheduler_stale:auto_dispatch:never`). Without this, the key would change on every read, so an acknowledgement would never stick and escalation would repeat. This was found and fixed during the Cycle 4 client work, with a regression test.

**5.2 Board and acknowledgement** (flag `INSTANT_ALERT_ACKS_ENABLED`).
- `GET /dev/operations/alert-board` returns `{generated_at, items:[<Cycle 3 alert item> + {key, acknowledged, acknowledgement:{by, at, note}|null, escalated_at|null}], counts:{high, medium, low, unacknowledged}}`.
- `POST /dev/operations/alert-board/acknowledgements` takes `{key, note?}`.
  - It returns 201, or 200 if the key was already acknowledged (the first acknowledgement stands).
  - It returns 404 `alert_not_active` if no current alert has that key.
- New append-only table `alert_acknowledgements`, with a unique `key`.
- The Cycle 3 `GET /dev/operations/alerts` is **unchanged**.

**5.3 Escalation (preparation).**
- With escalation enabled, each `alert_escalation` run takes **high** alerts that are unacknowledged, older than `INSTANT_ALERT_ESCALATION_AFTER_MINUTES` and not yet escalated.
- It sends each one through an `AlertNotifier`. Only `MockAlertNotifier` exists, and it records `simulated`.
- It records the escalation in the append-only `alert_escalations` table: `key`, `kind`, `recipients` (count only), `channel`, `outcome`.
- Each key is escalated once. The board shows `escalated_at`.
- Who is on call, through which channel, and after how long are Owner decisions (§9). The design is in `docs/cycle4_operational_alerts_escalation.md`.

## 6. Extra-work payment preparation (workstream 6)

Documentation only (`docs/cycle4_extra_work_payment_architecture.md`):
- a review of the Cycle 3 approval workflow
- collection options
- the proposed data model and provider integration (reusing the Cycle 2 payments module)
- idempotency, refunds and reconciliation

Behaviour is unchanged: `charge_status` stays `not_collected`, and no code path can collect.

## 7. Migration `0026_instant_cycle4`

- **Additive only.**
- **New tables:**
  - `notification_deliveries`, `worker_status_events`, `alert_acknowledgements` and `alert_escalations`, which are append-only
  - `scheduler_heartbeats`
- **New column:** nullable `notifications.next_attempt_at`, with index `(delivery_status, next_attempt_at)`.
- **Downgrade** is refused while any new table has rows or any `next_attempt_at` is set, and always refused offline. It is tested on the disposable PostgreSQL only.

## 8. Security

- Tokens are never returned. Notification texts stay generic.
- Routes contain ids only.
- Activation and deactivation are Ops-only and audited, and deactivation needs a reason.
- The scheduler and escalation record exception type names only.
- Production refuses escalation, which has no real channel, and keeps the Cycle 3 refusals.

## 9. Owner decisions and credentials needed for real-world activation

Maintained in the Cycle 4 report.


## 10. Recorded contract fixtures

22 new `*cycle4_*` fixtures are recorded after Cycle 3 by `tests/contract/scenario.py::run_cycle4` (no existing fixture changed shape): customer 2 (+4 shared `error.`), worker 2 (+4 `error.`), admin 14 (+4 `error.`). They cover the device token refresh, the scheduler status, the Ops notification list and detail (with a delivery row, never a token), application → inactive worker → activate → reason required → deactivate → onboarding history, `worker_has_open_jobs`, and the alert board with an acknowledgement and `alert_not_active`.
