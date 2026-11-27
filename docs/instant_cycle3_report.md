# ECOHOMELY Instant: Cycle 3 report

Status: **implemented and verified locally, awaiting Owner closure.** The live end-to-end run passed 37/37. The full backend PostgreSQL suite passed: 3,188 tests, 0 failed. The PG coverage check, the migration drift check and the three client suites all pass. Nothing was committed, pushed or deployed. No staging or production migration was run. Every Cycle 3 flag defaults to **off**. The contract is in `docs/instant_cycle3_contract.md`.

## 1. Features completed

| Area | Delivered | Flag (default off) |
|---|---|---|
| Customer OTP | Start and completion codes are issued by the customer and verified by the worker. Codes are 6 digits from `secrets`, stored only as an HMAC-SHA256 with a pepper, and expire after 10 min. Each code allows 5 wrong attempts before it locks; each purpose allows 5 issues, with a 30 s cooldown. Issuing again supersedes the old code. The start code gates `confirm-scope` and the completion code gates evidence submission (409 `otp_required`). | `INSTANT_OTP_ENABLED` |
| Push notifications | Device tokens are stored and looked up by sha256, and a token is never returned by the API. The notification outbox is filled from `record_job_event`, the single choke point for job events. Customer and worker feeds have read marks. A delivery command runs under a lease. The **mock provider records `simulated`, never `sent`.** An FCM provider exists but is unverified (C3-B1). | `INSTANT_NOTIFICATIONS_ENABLED`, `NOTIFICATION_PROVIDER=mock` |
| Extra work | The worker proposes a priced item (amount + 18 % GST, max ₹5,000) between `arrived` and `checklist_completed`, one pending item at a time, with an Idempotency-Key. The customer approves or declines. Every change is written to an append-only audit. **`charge_status` is always `not_collected`: nothing is charged** (C3-B2). | `INSTANT_EXTRA_WORK_ENABLED` |
| Automated dispatch | A command run under a lease expires overdue offers, reopens their jobs and offers ready jobs through the existing `DispatchService` and its eligibility rules. Offers expire after 10 min by default. The limit is 5 offered attempts per job, and only `offered` attempts count toward it. Every attempt is written to an append-only `dispatch_attempts` table. Ops can read the attempts, and manual reassignment uses the existing routes. | `INSTANT_AUTO_DISPATCH_ENABLED` |
| Worker onboarding / KYC | An applicant signs in with the existing worker identity provider, applies, and submits documents: aadhaar, bank and photo, **last 4 characters + a declaration only**. Ops start the review, verify or reject each document (a rejection needs a reason) and approve or reject the application. Approval refuses while documents are unverified (`kyc_incomplete`) and refuses a reused phone or identity. It creates an active worker. | `INSTANT_WORKER_ONBOARDING_ENABLED` |
| Ops alerts | Computed on read: dispatch with no candidate, attempts exhausted, ready-for-dispatch stale, awaiting validation, payment overdue, extra work pending, application waiting, notification delivery failed. | `INSTANT_OPERATIONS_ALERTS_ENABLED` |
| Customer app | OTP card, extra-work approve/decline, notification bell and feed, device registration abstraction (no token source yet) | `ECOHOMELY_INSTANT_CYCLE3_ENABLED` |
| Worker app | OTP entry (and retry after `otp_required`), extra-work proposals and withdrawals, notification feed, applicant onboarding (dev applicant token), offer countdown and expiry refresh | `ECOHOMELY_INSTANT_CYCLE3_ENABLED` |
| Admin | Worker applications queue/detail (KYC review, approve/reject, "dispatch setup still needed"), dispatch attempts with expiry/reassign links, extra-work (read-only), alerts | `VITE_INSTANT_CYCLE3_ENABLED` |

Regular Services and Bathroom Cleaning (still disabled) are unchanged. Payment and cancellation behaviour is unchanged.

## 2. Files changed

**Backend:**
- New packages: `app/otp/`, `app/notifications/`, `app/extra_work/`, `app/autodispatch/`, `app/onboarding/`, `app/alerts/`.
- New files outside those packages:
  - `alembic/versions/0025_instant_cycle3.py`
  - `docs/instant_cycle3_contract.md` and this report
  - `tests/test_instant_cycle3.py`, `tests/test_migration_0025_cycle3.py`
  - 42 `*cycle3_*` contract fixtures
- Edited files, all of which already had uncommitted changes before Cycle 3, which are kept:
  - `app/core/config.py`
  - `app/main.py`
  - `app/api/production_routes.py`
  - `app/db/session.py`
  - `app/db/models.py`
  - `app/jobs/events.py`
  - `app/jobs/router.py`
  - `tests/contract/scenario.py`
  - `tests/contract/test_api_contract_fixtures.py`
  - Inventory and guard tests, updated to list exactly the Cycle 3 additions:
    - `tests/test_database.py`: the 9 new tables, and the head is now `0025`.
    - `tests/test_financial_boundaries.py`: the 6 `extra_work_items` price columns are allowed, citing the Owner-approved brief. Worker money is still forbidden.
    - `tests/test_http_integration.py`: the Cycle 3 scenario now runs over HTTP.
    - `tests/test_readiness.py`: the shipped head is now `0025`.
    - `tests/test_schema_migration.py`: the 9 new tables.

**Customer** (`lib/features/cycle3/`):
- New: 10 source files, 2 test files, 14 fixtures.
- Edited:
  - `lib/app/app.dart`
  - `lib/core/backend/customer_api_client.dart`
  - `booking_detail_screen.dart`
  - `home_screen.dart`
  - `test/contract/api_contract_test.dart`

**Worker** (`lib/features/instant/`):
- New: 12 source files, 2 test files, 20 fixtures.
- Edited:
  - `app.dart`
  - `backend_config.dart`
  - `login_screen.dart`
  - `job_action_failure.dart`
  - `remote_jobs_repository.dart`
  - `job_execution_controller.dart`
  - `job_primary_action.dart`
  - `submit_evidence_button.dart`
  - `job_details_screen.dart`
  - `job_offer_controller.dart`
  - `job_offer_tile.dart`
  - `job_offers_screen.dart`
  - `test/contract/api_contract_test.dart`

**Admin:**
- New:
  - `app/cycle3/`: 3 files
  - 6 route files: worker applications (2), dispatch attempts, extra work (2), alerts
  - 3 test files
  - 14 fixtures
- Edited: `app/navigation.ts`, `app/routes.ts`

No `pubspec.yaml`, `pubspec.lock` or `package.json` was changed, and no package was added.

## 3. Backend migration: `0025_instant_cycle3`

- **Additive only:** nine new tables, and no existing table is altered:
  - `job_otps`
  - `device_tokens`
  - `notifications`
  - `extra_work_items`
  - `extra_work_events`
  - `dispatch_attempts`
  - `worker_applications`
  - `worker_kyc_documents`
  - `worker_application_events`
- **Constraints:** one active code per job and purpose, one proposed extra-work item per job, total = amount + GST, last-4-only KYC numbers, one open application per sign-in, and an approved application must carry its worker.
- **Append-only triggers** on `extra_work_events`, `dispatch_attempts` and `worker_application_events`, using the 0023 function.
- **Downgrade** refuses while any Cycle 3 table has rows, and always refuses offline.
- **Verified on the disposable PG16 only (127.0.0.1:55432):**
  - Drift check (`check_migration_drift.py`, on its own throwaway database, run again after the full suite): upgrade head → 0 differences, downgrade to base → 0 tables, re-upgrade → 0 differences. **NO DRIFT.**
  - `test_migration_0025_cycle3.py`: 10/10 passed (SQLite and PostgreSQL).
  - The live end-to-end run migrated a freshly created database to head (§7).

## 4. Customer results

- `flutter analyze`: no issues.
- `flutter test --no-pub`: **971 passed, 6 skipped**, 0 failed (Cycle 2 baseline 935/6).

## 5. Worker results

- `flutter analyze`: no issues.
- `flutter test --no-pub`: **1260 passed, 3 skipped**, 0 failed (baseline 1205/3).
- The first test attempt without `--no-pub` stopped at package resolution (offline). It ran no tests and changed nothing; both pubspec hashes are identical to the snapshot.

## 6. Admin results

- `npm run typecheck`: exit 0.
- `vitest run`: **734 passed, 6 skipped**, 0 failed, 197 suites (baseline 708/6).

## 7. Integration test results

**Live end to end: 37/37 checks passed.**

**Set-up:**
- A real uvicorn server ran on a new throwaway database `ecohomely_e2e_c3live_*` on the disposable PG. The database was dropped afterwards.
- Every Cycle 3 flag was on, with the mock push provider.
- The auto-dispatch and delivery commands ran as separate processes.
- The driver is in the session scratchpad (`c3e2e/run_e2e.py`).

**What it covered:**
- Migration, seeding and readiness.
- Bathroom Cleaning not offered. A device token is never echoed back.
- **Dispatch:** the command offers the customer's booking, the worker sees the offer and gets `offer_new`, and the attempt is recorded.
- **Start code:**
  - `confirm-scope` is refused (409 `otp_required`) until the code is verified.
  - The code state never contains the code.
  - A wrong code returns 422 with 4 attempts left.
  - After verification the customer sees "verified".
- **Extra work:** ₹400 + ₹72 GST is proposed, the customer is notified, the customer approves, the item stays `not_collected`, the audit shows proposed → approved, and the booking has no added payment.
- **Completion code:** evidence submission is refused until it is verified. The customer confirmation is then accepted.
- **Delivery command:** exit 0, `real_push: false`, no `sent`. The customer feed shows each booking update as `simulated`, and read marks decrement the unread count.
- **Offer expiry** (TTL 1 min, waited 65 s):
  - The command expires the offer, reopens the job and records no other candidate.
  - The worker sees the offer as expired and gets `offer_expired`.
  - Ops get a `dispatch_no_candidate` alert.
  - A manual re-offer to the same worker is refused by the existing `previously_offered` rule.
- **KYC:**
  - A full document number is refused (422).
  - Approval is refused while documents are unverified.
  - After verification, approval creates an active worker. That worker has no territory, skills or capacity yet (C3-B6).
  - The applicant sees "approved" with the phone's last 4 digits only.
- **Isolation:** another worker cannot verify the OTP (403), and a worker cannot read Ops alerts.

**Bug found by the live run, fixed:**
- **Symptom:** the standalone delivery command failed on every notification (`NoReferencedTableError`, `notifications.job_id → jobs`).
- **Cause:** the separate process never registered the job models. In-process tests always load every model, so they never hit it.
- **Fix:** both Cycle 3 commands now `import app.db.models`. The delivery report now also lists exception type names (never messages) in `error_types`, and the exception is logged.
- **Regression test:** `test_cycle3_cli_runs_as_a_standalone_process` runs the real commands in a fresh interpreter on the disposable PG. It **fails without the fix and passes with it.**

**Backend tests:**
- Cycle 3 tests: 20/20 passed (18 + 2 new command regressions).
- Contract fixtures with `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`: 11 passed. 204 recorded, 162 existing, no shape drift, and no existing fixture rewritten.
- Targeted regression of 19 existing suites on PG: 541 passed.
- **Full backend PostgreSQL suite: complete. 3,188 tests: 3,175 passed, 13 skipped, 0 failed.**
  - **How it ran:**
    - Serially, on the disposable PG `127.0.0.1:55432` only, with the CI flags (`ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`).
    - 112 files in 12 batches of 10 files, in sorted file order, one JUnit XML per batch.
    - Batches 1–5 ran on 2026-11-11 before the memory stop, and their reports are preserved unchanged.
    - Batches 6–11 were resumed under the Owner's approval as **foreground halves** of about 5 files each (each under the 10-minute tool limit). Batch 12 ran whole.
    - Nothing else memory-heavy of mine ran alongside.
  - **Combined JUnit report:** 18 batch reports plus 2 rerun reports. The merged ids were checked against `pytest --collect-only` (3,188 collected): every collected test appears **exactly once**, with 0 missing, 0 duplicates and 0 not collected.
  - **Failures during the run: 7, all fixed.**
    - Each was an inventory or guard test that pins the exact table set, the migration head or the allowed money columns, and did not yet list Cycle 3's additions. No Cycle 3 behaviour failed.
    - The failures:
      - `test_database.py`: table set and single head (batch 3, 2 tests).
      - `test_financial_boundaries.py`: money columns (batch 5, 1 test).
      - `test_http_integration.py`: contract scenario over HTTP, SQLite and PG (batch 5, 2 tests).
      - `test_readiness.py`: shipped head (batch 9b, 1 test).
      - `test_schema_migration.py`: table set (batch 10a, 1 test).
    - Each was updated to name exactly the Cycle 3 additions (§2). A sweep then found no other pin on the head or the table set.
    - The 5 files were re-run whole into `rerun_a.xml` (41 passed) and `rerun_b.xml` (43 passed).
    - In the merge, those 5 files' 84 test cases come from the reruns. The original batch reports, failures included, are kept unchanged on disk.
  - **The 13 skips, none for lack of PostgreSQL:**
    - 10 opt-in live Azure tests (`ECOHOMELY_AZURE_IT=1`).
    - 2 SQLite runs of tests that need PostgreSQL row locks.
    - 1 OS PEM trust-store test that does not apply on Windows.
  - **Memory (batches 6–12 and the reruns):** each pytest process reported its own peak working set through the Windows API, which measures the test interpreter rather than the venv launcher. Free system memory was sampled every 2 s.

    | Chunk | Result | Time | Peak pytest working set (MB) | System free memory (GB, min–max) |
    |---|---|---|---|---|
    | 6a | 132 passed | 340 s | not captured (see below) | 0.6–7.5 |
    | 6b | 158 passed | 311 s | 206 | 4.7–6.7 |
    | 7a | 127 passed | 131 s | 171 | 4.9–5.7 |
    | 7b | 103 passed | 224 s | 179 | 3.8–5.3 |
    | 8a | 220 passed | 478 s | 195 | 0.3–6.2 |
    | 8b | 95 passed | 139 s | 156 | 5.1–7.3 |
    | 9a | 212 passed | 371 s | 230 | 6.5–7.4 |
    | 9b | 72 passed, 1 skipped, 1 failed (`test_readiness`, fixed) | 244 s | 193 | 6.4–7.0 |
    | 10a | 232 passed, 1 failed (`test_schema_migration`, fixed) | 493 s | 217 | 5.2–7.0 |
    | 10b | 95 passed | 54 s | 158 | 5.4–6.6 |
    | 11a | 147 passed | 298 s | 194 | 4.4–6.6 |
    | 11b | 239 passed, 1 skipped | 491 s | 213 | 1.0–7.9 |
    | 12 | 59 passed | 125 s | 154 | 7.0–7.6 |
    | rerun a | 41 passed | 194 s | 186 | 5.9–7.3 |
    | rerun b | 43 passed | 200 s | 140 | 5.3–6.5 |

    - The pytest process peaked at **230 MB**.
    - The low points in free memory (0.3–1.0 GB) came from other applications on the machine, which were not touched.
    - For 6a, the memory read-out failed after pytest had finished (a missing `argtypes` declaration in the measuring code). Its JUnit report is valid (132 tests, 0 failures, 0 errors, 0 skips) and was kept rather than re-run.
    - Batches 1–5 have no valid memory figure. The earlier runner measured the launcher stub, so no figure is claimed for them.
- **PostgreSQL coverage check** (`check_pg_coverage.py --min-tests 2700` on the merged report): `tests: 3188 passed: 3175 skipped: 13 failed/errored: 0`, **RESULT: OK**.
- **Migration and configuration checks:**
  - `check_migration_drift.py` ran on a new `ecohomely_e2e_drift_*` database, which was dropped afterwards (PG 16.15):
    - Upgrade to `0025_instant_cycle3`: 0 differences.
    - Downgrade to base: 0 tables left.
    - Re-upgrade: 0 differences.
    - **RESULT: NO DRIFT.**
  - `check_migrations_offline.py`: 25 revisions in one linear history, head `0025_instant_cycle3`, 1,248 lines of offline SQL. **OK.**
  - `check_constraints.py`: **CONSISTENT** (72 pins).
  - `check_config_profiles.py`: **OK**. Its staging profile with the development Firebase project is REFUSED, which is the expected guard.
  - `test_migration_0025_cycle3.py`: 10/10 in batch 7b.
  - No leftover `ecohomely_e2e_*` databases.

## 8. Security findings

- **OTP:**
  - The code is never stored or logged in clear; only its HMAC with a pepper is stored. Production refuses to start without a pepper of at least 32 characters.
  - Attempts are counted even when verification fails, because the 422 is a response rather than a rolled-back exception.
  - Expiry, cooldown, issue limit and locking are enforced.
  - Only the job's own customer can issue a code, and only its assigned worker can verify one.
- **KYC:**
  - The database `CHECK` and the API both reject anything but last-4 numbers.
  - Applicant responses expose only the phone's last 4 digits; Ops see the full phone.
  - The applicant's `repr` masks the phone.
- **Tokens:** device tokens are looked up by sha256 and never returned. Notification texts are generic, with no personal data.
- **Configuration:**
  - Production refuses `fcm` without a credentials file, and refuses notifications without `fcm`.
  - The `dev-applicant` token works only when dev auth is active.
- **Audit and money:**
  - The audit tables are append-only at the database level.
  - Extra work can never create a charge.
- **Delivery errors:** delivery reports record exception type names only, never messages, which could carry a token.
- **Open security items:**
  - KYC images, storage and Aadhaar legal handling (C3-B4).
  - The worker app's dev applicant token is gated to dev sign-in builds, but it is still a build-time define that should be reviewed before any release build.

## 9. Remaining blockers (Owner decisions or credentials)

- **C3-B1 FCM:** no FCM credentials, and no client SDK (`firebase_messaging`) has been added to either app. Real push delivery is **not verified** and is not claimed. Only `simulated` has been exercised.
- **C3-B2 Extra-work collection:** approved extra work is recorded but never collected. The Owner must decide how it is paid: cash, an extra payment order, or added to the invoice.
- **C3-B3 Out-of-hours alerting:** alerts are pull-only (the admin page refreshes every 60 s). There is no paging or SMS.
- **C3-B4 KYC documents:** no image or storage of documents. Aadhaar handling needs legal review. The required documents default to `aadhaar,bank,photo` and need the Owner's confirmation.
- **C3-B5 Scheduling:** at go-live, `python -m app.autodispatch.ops run` and `python -m app.notifications.ops deliver` need a scheduler, for example every minute. Nothing schedules them today.
- **C3-B6 Approved workers:** an approved worker is not dispatchable until Ops configure territory, skills, qualifications, capacity and schedule. The admin page shows a "dispatch setup still needed" card.
- **C3-B7 Firebase onboarding in the worker app:**
  - The existing Firebase sign-in signs out on `worker_not_linked`, so onboarding is reachable only with the dev applicant token. Keeping that session is an auth decision.
  - The worker app has no endpoint to read OTP state, so the "verified" state is remembered on screen only.
  - The customer app does not yet unregister its device on sign-out.
- Release blockers carried over from earlier cycles are unchanged: no remotes and CI has never run, debug signing, no HTTPS rule, dev Firebase, public `/docs`.

## 10. Git preservation evidence

A snapshot was taken before any Cycle 3 edit and compared at the end, reading files only.

| Repo | HEAD | Stashes | Pre-existing dirty files changed | Paths gone from status | New paths |
|---|---|---|---|---|---|
| backend | unchanged | unchanged (0) | 14, all listed in §2 | 0 | 74 (Cycle 3 sources, tests, 2 docs + this report, 42 fixtures) |
| worker | unchanged | unchanged (0) | 11, all listed in §2 | 0 | 36 (2 of them previously clean tracked files listed in §2) |
| customer | unchanged | unchanged (0) | 5, all listed in §2 | 0 | 26 |
| admin | unchanged | unchanged (0) | 2, all listed in §2 | 0 | 26 |

Every other file that was modified or untracked before Cycle 3 is byte-identical to the snapshot (sha256). No reset, restore, stash, clean, commit, push or deployment was run. `Desktop\dashbord\dashbord` and the shared database in the backend `.env` were not touched.
