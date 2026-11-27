# ECOHOMELY Instant: Cycle 4 report

Status: **implemented and verified locally, awaiting Owner closure.**

Evidence, all from 2026-11-12:
- The live end-to-end run passed **48/48**.
- The cross-app live sequence passed **6/6 stages**: Worker → Customer → Admin → Worker → Admin → Worker, against one live server.
- The full backend PostgreSQL suite passed **3,204, with 0 failed** (13 skipped).
- The PG coverage, migration drift, offline-migration, constraints and config-profile gates all pass.
- All three client suites pass.

Every Cycle 4 flag defaults to **off**. Real push and out-of-hours escalation stay inactive until the credentials and decisions in §6 exist. Nothing was committed, pushed or deployed. No staging or production migration was run, and Regular Services are unchanged. The contract is `docs/instant_cycle4_contract.md`.

## 1. What was delivered, by workstream

| # | Workstream | Delivered | Flags (default off) |
|---|---|---|---|
| 1 | Firebase notifications | **Backend:**<br>• deep-link `route` in the push data and the Ops view<br>• per-device delivery tracking (`notification_deliveries`: `sent` / `simulated` / `failed` / `token_invalid`)<br>• retry at 1, 2, 4 and 8 min, up to 5 attempts<br>• Ops delivery view (list and detail, never a token)<br>• invalid tokens are deactivated<br><br>**Customer and Worker apps:**<br>• the `firebase_messaging` adapter (FCM builds only) and a simulated provider for development<br>• device registration after sign-in<br>• re-registration on token refresh<br>• the device is unregistered *before* sign-out, while the session is still valid<br>• deep links: `/bookings/{id}`, `/offers/{id}`, `/offers`, `/jobs/{id}`; anything unknown opens the notification list<br>• foreground messages refresh the feed (worker: also the offers)<br><br>The mock provider records `simulated`, **never `sent`**. | `INSTANT_NOTIFICATIONS_ENABLED`, `NOTIFICATION_PROVIDER=mock\|fcm`, `ECOHOMELY_INSTANT_CYCLE4_ENABLED`, `ECOHOMELY_PUSH_PROVIDER=simulated\|firebase` |
| 2 | Worker Firebase authentication | The worker app keeps the Firebase session when the backend answers `worker_not_linked` or `worker_inactive`:<br>• it shows **Apply** (Cycle 3 onboarding, where the Firebase ID token is the applicant token) or **"approved, awaiting activation"**<br>• it polls `GET /worker/applications/me/status` and re-checks sign-in once the worker is active<br>• a worker deactivated mid-session is moved to the awaiting screen<br><br>Identity rules:<br>• approval links the Firebase UID to the new worker<br>• one UID maps to one worker, and `phone_in_use` / `identity_in_use` are still refused<br>• existing workers are linked only by Ops, through the unchanged route<br><br>Existing dev and Firebase sign-in are preserved. | `INSTANT_WORKER_ACTIVATION_ENABLED` (backend), `ECOHOMELY_INSTANT_CYCLE4_ENABLED` + Firebase build (worker app) |
| 3 | Admin workforce operations | Approval creates the worker **inactive** (`created_inactive`).<br><br>Activation page:<br>• dispatch readiness (`missing`: territory, skill, qualification, capacity, schedule); informational only, see §6<br>• open jobs<br>• the append-only status history<br><br>Activation rules:<br>• activate or deactivate with a reason; a reason is **required** to deactivate<br>• deactivation is refused while the worker holds open jobs (409 `worker_has_open_jobs`)<br><br>Onboarding history (application, documents, events and activation) is in one view, linked from the application detail. Territory and service eligibility use the existing Cycle 1–3 worker set-up routes. | `INSTANT_WORKER_ACTIVATION_ENABLED`, `VITE_INSTANT_CYCLE4_ENABLED` |
| 4 | Automated operations | One scheduler process, `python -m app.scheduler run [--once] [--tasks …]`, runs four tasks: `offer_expiry`, `auto_dispatch`, `deliver` and `alert_escalation`.<br><br>Each task:<br>• holds its own lease (a second instance gets `skipped_locked`)<br>• writes heartbeats<br>• backs off on failure: `min(interval×2^failures, 900 s)`<br>• fails independently of the other tasks<br><br>The process survives a database outage: a failing tick backs off 10 s, 20 s, 40 s … up to 900 s. It stops cleanly on SIGINT or SIGTERM.<br><br>Monitoring:<br>• Ops route `GET /operations/scheduler` and an admin page<br>• `scheduler_stale` and `scheduler_failing` high alerts | `INSTANT_SCHEDULER_ENABLED`, `SCHEDULER_*_INTERVAL_SECONDS` |
| 5 | Security R5 | The image was rescanned: 201 findings, **0 fixable**. All 11 HIGH advisories are documented one by one in `docs/cycle4_r5_image_review.md`.<br><br>No allowlist or exception was added. No image change was made, because nothing qualifies for the approved upgrade pattern. Removal proposals are listed for the Owner (§6). | — |
| 6 | Extra-work payment preparation | Architecture only, in `docs/cycle4_extra_work_payment_architecture.md`: options A–D, with A recommended. `charge_status` is still always `not_collected`: **nothing can be collected** (re-checked in the E2E run). | — |
| 7 | Operational alerts | Alert board with stable keys, acknowledgement (201, then 200 with the first acknowledgement kept; 404 `alert_not_active`) and severity counts.<br><br>Escalation, preparation only:<br>• unacknowledged high alerts older than N minutes are escalated **once**<br>• delivery goes through an `AlertNotifier`; only a mock exists, recording `simulated` and the recipient **count** only<br>• production refuses the escalation flag<br><br>The out-of-hours design is in `docs/cycle4_operational_alerts_escalation.md`. | `INSTANT_ALERT_ACKS_ENABLED`, `INSTANT_ALERT_ESCALATION_ENABLED` (+ `_AFTER_MINUTES`, `_ONCALL_RECIPIENTS`, no defaults) |

Migration `0026_instant_cycle4` is additive:
- five new tables (four append-only)
- one nullable column
- downgrade is refused once data exists

## 2. Defects found and fixed during verification

1. **Scheduler process died on a database outage.** An exception in a tick ended `run_forever`. It now logs the exception type and backs off, with a regression test. The E2E run proves it survives a 25 s `docker pause` of PostgreSQL, with heartbeats back 6 s after the database returned.
2. **A never-finished task's `scheduler_stale` alert changed key on every read.** Acknowledgement could never stick, and escalation would have repeated. The key now ends `:never`, with a regression test. Three recorded fixtures were patched in place in the backend and admin.
3. **`python -m app.scheduler` ran its CLI on import.** It had no `__main__` guard, so a package walk started it; the pyasn1 hardening guard caught this. It is now guarded, and the CLI still works.
4. **The over-HTTP contract replay skipped the Cycle 4 scenario.** `tests/test_http_integration.py` now runs it on SQLite and PostgreSQL.
5. **The customer manifest declared `POST_NOTIFICATIONS`, which Owner decision D1 has not approved.** The release verifier rejected it. The line was added by the unrecorded Cycle 4 drafting session and has been removed from both apps. See §5 for how the plugin's permissions are now handled.
6. **The worker app broke its own architecture guard.** It imported `package:http` in `app.dart` and `firebase_messaging` outside sign-in.
   - `http` now goes through a `BackendHttpClient` type alias in the API client.
   - `firebase_messaging` is allowed in exactly one file, `worker_push.dart`. The guard was extended the same way Phase 2.1 allowed Firebase Auth.
7. **Contract error-fixture coverage** in both apps did not list the four new `error.cycle4_*` envelopes. They are now covered.
8. **Admin:**
   - `cycle4/flag.ts` used the `~` alias, which the route-config loader cannot resolve, so typecheck failed. It now uses a relative import.
   - A test used an invalid role literal.

## 3. Verification evidence

| Check | Result |
|---|---|
| Backend full suite, PostgreSQL :55432 (23 serial chunks, about 74 min; `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`) | **3,204 passed, 0 failed, 13 skipped.** The skips are 10 opt-in live Azure tests and 3 platform-only tests. Chunks 05b and 09b failed first (defects 4 and 3) and passed when rerun in full after the fixes. `test_instant_cycle4.py` and the 0026 migration tests were rerun after the last backend change: 29/29. |
| `check_pg_coverage.py --min-tests 2700` (merged JUnit) | RESULT: OK. No PostgreSQL test was skipped. |
| `check_migration_drift.py` (new throwaway DB) | NO DRIFT at head `0026_instant_cycle4`, including after a downgrade to base and a fresh upgrade. |
| `check_migrations_offline.py`, `check_constraints.py`, `check_config_profiles.py` | OK. The 72 pins are consistent. The config-profile run passes as a whole; its expected refusals are among its cases. |
| Customer app | `flutter analyze`: no issues. Tests: **989 passed, 7 skipped**, including 14 Cycle 4 tests. |
| Worker app | `flutter analyze`: no issues. Tests: **1,287 passed, 6 skipped**, including 17 Cycle 4 tests. One run hit a timing-sensitive failure in the pre-existing `evidence_upload_ui_test.dart`, which Cycle 4 does not touch. That file passed 3/3 in isolation, and the full suite then passed in full. |
| Admin | Typecheck: 0 errors. vitest: **746 passed, 9 skipped**. The 12 Cycle 4 tests were rerun after the role-literal fix: 12/12. |
| Live E2E: a real uvicorn server and separate scheduler processes on a new database, with every Cycle 3 and 4 flag on, the mock push provider and the mock notifier | **48/48**:<br>• device refresh and idempotency, with no token in any response<br>• scheduler dispatch and offers<br>• deep links for every category<br>• `simulated` (never `sent`) and per-device tracking<br>• `no_device` after sign-out<br>• deactivation refused with open jobs<br>• onboarding → inactive → 403 `worker_inactive` → activate → sign-in, with no duplicate identity and readiness reported<br>• 422 `reason_required`, onboarding history, append-only audit<br>• a no-candidate alert, offer expiry by the scheduler after the TTL<br>• escalation exactly once (2 recipients, `mock`, `simulated`)<br>• acknowledgement 201 / 200 / 404, stable stale keys, monitoring<br>• lease `skipped_locked`<br>• the long-running scheduler through a 25 s database outage, then a hard kill and a restart by a new instance<br>• role isolation; extra work still `not_collected`<br><br>The database was dropped at the end. |
| Cross-app live sequence: one server, each app's own code over HTTP | **W1** worker applies with last-4 KYC; worker device registered, refreshed and unregistered.<br>**C1** customer push coordinator: register, refresh (new device row), feed deep links, unregister before sign-out.<br>**A1** admin reviews, verifies and approves; the worker is created inactive; scheduler, delivery view (no token) and acknowledgement checked.<br>**W2** the applicant sees "awaiting activation"; worker sign-in is refused with `worker_inactive` through the app's refusal hook.<br>**A2** admin activates, and the activation is audited.<br>**W3** the worker signs in.<br><br>**All passed.** |
| Preservation (before/after snapshot of all four repositories) | HEADs unchanged, 0 stashes, no commits. **Every file that was dirty before is still dirty.** The only changes are the files listed in this report. |

The live drivers are kept outside the repositories as session scratch files: `run_e2e.py` and `run_xapp.py`. The apps' opt-in live tests are in the repositories:
- `test/live_backend/cycle4_live_test.dart` (worker and customer)
- `tests/live-backend-cycle4.test.ts` (admin)

These are skipped unless `ECOHOMELY_LIVE_BACKEND_URL` and `ECOHOMELY_C4_STAGE` are set.

## 4. Files changed in Cycle 4

**Backend:**
- New:
  - packages `app/scheduler/`, `app/activation/`
  - `app/alerts/{models,escalation}.py`, `app/notifications/delivery.py`
  - `alembic/versions/0026_instant_cycle4.py`
  - `tests/test_instant_cycle4.py`, `tests/test_migration_0026_cycle4.py`
  - 22 `*cycle4_*` fixtures
  - the contract, the three workstream docs (5, 6, 7) and this report
- Edited (most already had uncommitted earlier work, which is kept):
  - config, `main.py`, production routes, models registry, the notification and alert routers
  - `onboarding/router.py`, `workers/dependencies.py`
  - `tests/contract/scenario.py`, `tests/test_http_integration.py`

**Customer app:**
- New: `lib/features/cycle4/`, its tests and the live test.
- Edited:
  - `app.dart` (push coordinator wiring)
  - both auth controllers (`BeforeSignOut`)
  - `device_registrar.dart` (`unregister`)
  - the mock repository
  - `AndroidManifest.xml` (line removed, §2.5)
  - `tool/release_verifier/expectations.dart` and its test (§5)
  - the contract test

**Worker app:**
- New: `lib/features/instant/cycle4/`, its tests and the live test.
- Edited:
  - `app.dart`
  - auth state, status, controller, gate and failure files; the Firebase auth repository
  - `device_registration.dart`
  - the applicant onboarding screen
  - `worker_api_client.dart` (type alias)
  - the boundary and contract tests

**Admin:**
- New:
  - `app/cycle4/`
  - routes `notifications`, `notification-detail`, `worker-activation`, `scheduler`, `alert-board`
  - `tests/cycle4.test.tsx`, `tests/live-backend-cycle4.test.ts`
- Edited: route config, navigation, `worker-application-detail.tsx`, 3 fixtures.

## 5. Known limitations and residual risks (not defects; each needs an Owner action or an external credential)

- **Real FCM delivery is unverified.** No Firebase messaging credentials exist here. The backend `FcmPushProvider` (from Cycle 3, C3-B1) and the apps' `FirebasePushMessaging` / `FirebaseWorkerPush` adapters are covered only through their interfaces and simulated counterparts. iOS also needs an APNs key.
- **Android permissions from the push library.** The `firebase_messaging` plugin's own manifest declares `INTERNET`, `ACCESS_NETWORK_STATE`, `WAKE_LOCK` and `POST_NOTIFICATIONS`. These merge into **every** release build, whatever the flag.
  - `WAKE_LOCK` and `POST_NOTIFICATIONS` are now listed in the customer release verifier's `pendingPermissions`, so a release check reports **CANNOT VERIFY**, never PASS, until the Owner extends D1. The approved list itself is unchanged.
  - Further permissions from the Firebase Messaging Android library (for example the C2DM receive permission) could not be read: the AAR is not in the local Gradle cache. They must be checked in a real release build's merged manifest.
  - The worker app has no release-permission verifier at all.
- **Crash lease.** After a hard crash, a task's lease blocks that task for up to its TTL: about **15 min** (a 5 min budget plus a 10 min margin) for every task. The E2E restart check cleared the lease by hand, and a supervisor would otherwise have to wait. A shorter TTL or a heartbeat-renewed lease is an engineering option for the Owner (§6).
- **A task that has never run is not escalated by age.** Its `scheduler_stale:…:never` alert stays on the board as high, but it has no start time for the escalation delay to measure from.
- **Hung database (residual risk from Phase 2.9F).** A pooled connection that is waiting when the server freezes waits until the server answers again. In the tests the scheduler resumed as soon as the database returned.
- **R5.** The Trivy rescan was not repeated after 2026-11-11. The findings remain open, fail `security_scan.py` and have no exceptions, as instructed.
- **Production refuses escalation**, and production notifications need `NOTIFICATION_PROVIDER=fcm` (Cycle 3 rule).
- **Cycle 3 conditions still apply.** C3-B1 (FCM) and C3-B2 (extra work not collected) are open.
- Earlier standing blockers remain (memory: release readiness): no remotes or CI, debug signing, a dev Firebase project and public `/docs`.

## 6. Owner decisions and external credentials needed for real-world activation

**External credentials (none are present; every interface has a mock or simulated provider):**
1. **FCM:** a service account for the backend (`FCM_CREDENTIALS_FILE`, with `NOTIFICATION_PROVIDER=fcm`) and Cloud Messaging enabled on the production and staging Firebase projects.
2. **Firebase app configuration:**
   - per-environment app registrations
   - `google-services.json` / `GoogleService-Info.plist` for the production and staging projects; the apps currently point at the dev project
3. **iOS:** an APNs authentication key uploaded to Firebase, and the push capability and entitlement in the iOS projects.
4. **Out-of-hours channel:** credentials for whichever channel the Owner chooses: SMS, WhatsApp, voice or email provider. Only `MockAlertNotifier` exists.
5. **Extra-work collection:** live payment-provider credentials, once the payment policy is approved. The Cycle 2 provider path is reused.

**Owner decisions:**
1. **D1 Android permissions:** approve or reject `POST_NOTIFICATIONS` and `WAKE_LOCK`, and any other permission the release merged manifest shows from Firebase Messaging. Also decide whether the worker app gets the same release-permission verifier.
2. **Push policy:**
   - which categories send a push and which stay feed-only (Cycle 4 did not change the Cycle 3 outbox rules)
   - whether quiet hours apply
   - the user-facing wording (texts are generic today)
3. **Activation readiness:** should missing set-up (territory, skill, qualification, capacity or schedule) *block* activation? Today it is informational. Also decide who may activate or deactivate (today any Operations actor).
4. **KYC:** document storage and Aadhaar handling beyond the current "last 4 + declaration". Any full-number or image storage needs a legal and privacy decision first.
5. **Escalation** (`docs/cycle4_operational_alerts_escalation.md` §4):
   - recipients and channel
   - the delay N (no default)
   - level 2 and medium-alert digests
   - business hours, timezone and holidays
   - whether an acknowledgement note is mandatory
   - the alert thresholds carried over from Cycle 3
   - whether a never-run scheduler task should page
6. **Scheduler deployment:**
   - where it runs (a separate process or container, under a supervisor), and whether one instance or several (both are safe)
   - the production intervals
   - whether the about 15 min crash-lease TTL is acceptable or should be shortened
7. **Extra-work payment** (`docs/cycle4_extra_work_payment_architecture.md` §4):
   - option A–D and when to collect
   - non-payment
   - refunds and disputes
   - the worker's share
   - GST and invoicing
   - caps
   - cancellation after approval

   Until then, nothing is collected.
8. **R5** (`docs/cycle4_r5_image_review.md` §6):
   - remove `mount`
   - (optionally) remove `libncursesw6`
   - strip setuid bits
   - the re-scan cadence
   - options D (time-limited exceptions) and E (distroless)
9. **Cycle 4 closure,** plus the earlier release blockers.
