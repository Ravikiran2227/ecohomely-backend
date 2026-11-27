# Instant Cycle 5: decision implementation (D1, D7, D9)

Date: 2026-11-12.

Scope: only the three Owner-approved decisions:
- **D1:** Android release permissions.
- **D7:** scheduler hosting configuration.
- **D9:** Docker image `mount` removal and setuid/setgid strip.

Nothing else was changed. Specifically:
- no deployment, cloud resource, Firebase project or credential
- no production migration and no live payment
- no commit, push, reset, restore or stash
- no Regular Services change
- no business-policy change

The audit this builds on is `docs/instant_cycle5_report.md`.

> **CYCLE 5 IMPLEMENTATION: CLOSED** · **STAGING READINESS: NOT APPROVED** · **PRODUCTION LAUNCH: NOT APPROVED** (formal closure: §9)

**Status: implemented and verified locally.**
- The two D7 review clarifications were addressed on 2026-11-12 (§4.1).
- The D1/D7/D9 implementation was accepted, and a final full verification passed: **3251 tests, 3238 passed, 0 failed** on PostgreSQL, with every gate OK (§8).

Stopped for final Owner and ChatGPT review.

## 1. Summary

| Decision | Implemented | Verified by |
|---|---|---|
| **D1** Android permissions | The library permissions identified in the Cycle 5 report are approved for both apps: `WAKE_LOCK`, `POST_NOTIFICATIONS`, `c2dm.permission.RECEIVE` and `READ_GSERVICES` (plus the already approved `ACCESS_NETWORK_STATE`).<br>• The customer release verifier now allows them; its pending list is empty, but the mechanism is kept.<br>• A new worker release permission verifier and tests were added.<br>• No permission was added to either app's own manifest.<br>• The notification prompt stays contextual. | The customer verifier tests, the new merged-release-manifest test, the new worker verifier on the real release APK (PASS), both full Flutter suites and analyze. |
| **D7** Scheduler on Azure Container Apps | ARM templates were prepared but not deployed:<br>• **one** scheduler app, min 1 / max 1 replica, **no ingress**, `python -m app.scheduler run`, no `SCHEDULER_*` overrides, lease code unchanged (15 min)<br>• separate scheduled jobs for `cleanup-raw`, `integrity-check` and `expire-unpaid`<br>• a README with commands that were not executed<br><br>Clarifications (§4.1):<br>• the deployed scheduler always starts with its flag on (no restart loop)<br>• a normal `expire-unpaid` overlap is distinguishable from a genuine failure | `tests/test_deploy_scheduler_config.py` (24 tests), `tests/test_expire_unpaid_concurrency.py` (10 tests), the full backend PG suite (original run) and the relevant regression chunks after the clarifications. |
| **D9** Docker | The `mount` package is purged and setuid/setgid is stripped from the other 9 identified binaries. Build-time guards fail the build if `mount` or any setuid/setgid file remains. `libncursesw6` and `libsqlite3-0` are kept. No exceptions were added. | Docker build, the smoke test (with new D9 checks, plus a negative control on the old image) and a fresh Trivy scan: HIGH **47 → 43**, total **205 → 199**, nothing new. |

## 2. Exact files changed

Every change is uncommitted. None of these files is tracked by git: the backend and customer files were already untracked, and the worker files are new.

**Backend** (`ecohomely_backend`):

| File | Change | Decision |
|---|---|---|
| `Dockerfile` | One new `RUN` step after `useradd`, before `USER 10001`:<br>• `apt-get purge -y mount`<br>• `chmod u-s,g-s` on `su newgrp passwd gpasswd chfn chsh unix_chkpwd expiry chage`<br>• guards: `mount` is not installed, `/usr/bin/{mount,umount}` are absent, `find / -xdev -perm /6000 -type f` is empty, and `libncursesw6` and `libsqlite3-0` are present | D9 |
| `scripts/ci/docker_smoke.sh` | Two new checks: no setuid/setgid file anywhere on the root filesystem; `mount` removed while `libncursesw6` and `libsqlite3-0` are kept. | D9 |
| `deploy/azure/scheduler/scheduler.containerapp.json` | New: the scheduler Container App ARM template. | D7 |
| `deploy/azure/scheduler/scheduler.parameters.example.json` | New: example parameters, with placeholders only and no secret values. | D7 |
| `deploy/azure/maintenance/maintenance.jobs.json` | New: three scheduled Container Apps jobs. | D7 |
| `deploy/azure/README_scheduler.md` | New: the design, the mapping to the D7 requirements, and the `what-if`/`create` commands, which were not run. | D7 |
| `tests/test_deploy_scheduler_config.py` | New: 18 static tests of the templates against the code. After the clarifications there are 24, including an ARM env-expression evaluator. | D7 |
| `app/payments/ops.py` | *Clarification:* `lock_state()`, the `lock_state` and `lease_acquired_at` report fields, and the opt-in `--in-progress-skip-ok` flag. The default behaviour, exit codes and lease are unchanged. | D7 |
| `app/maintenance/lock.py` | *Clarification:* a new read-only `lease_of()`. `acquire`, `holder_of` and `release` are unchanged. | D7 |
| `tests/test_expire_unpaid_concurrency.py` | *Clarification:* new, 10 regression tests. | D7 |
| *(clarification edits)* `scheduler.containerapp.json`, `maintenance.jobs.json`, `README_scheduler.md` | The flag is enforced (filter + append); the job gets `--in-progress-skip-ok`; the cron stays every minute; the README explains enabling and stopping. | D7 |
| `docs/instant_cycle5_decision_implementation_report.md` | New: this report. | — |

**Customer** (`customer/ecohomely_customer`):

| File | Change |
|---|---|
| `tool/release_verifier/expectations.dart` | `allowedPermissions` gains `WAKE_LOCK`, `POST_NOTIFICATIONS`, `com.google.android.c2dm.permission.RECEIVE` and `com.google.android.providers.gsf.permission.READ_GSERVICES`, each with a source comment. `pendingPermissions` is now `<String, String>{}`; the CANNOT VERIFY mechanism stays for any future library permission. |
| `test/tool/release_verifier/cli_expectations_test.dart` | The D1 test now expects the 8 approved permissions and an empty pending list. It still checks that the app's own manifest requests only approved permissions. `dart format` was applied to this file. |
| `test/tool/release_verifier/verifier_test.dart` | Two pending-based tests were replaced (`READ_GSERVICES` CANNOT VERIFY, and unexpected + pending). The new tests check that the approved library permissions PASS, that an unexpected `READ_CONTACTS` still FAILS and is the only permission named, and that nothing is pending. The existing CAMERA, foreign DYNAMIC_RECEIVER and AAB tests are unchanged. |
| `test/tool/release_verifier/merged_release_manifest_test.dart` | New. The staging and prod **release** merged manifests (`processStagingReleaseManifest`, `processProdReleaseManifest`) request only approved permissions plus their own DYNAMIC_RECEIVER, and declare only that one. The test is skipped when the merge has not been run. |

**Worker** (`worker/ecohomely_worker`). This is new tooling; no app code changed.

| File | Change |
|---|---|
| `tool/release_permissions/permissions.dart` | New, pure Dart:<br>• the approved list: the app manifest's 3 permissions plus the 5 approved library permissions, and the own `com.ecohomely.ecohomely_worker.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION`<br>• parsers for `aapt2 dump permissions` and for a text merged manifest<br>• the rule: requested ⊆ allowed ∪ own, and declared ⊆ {own}<br>• verdicts PASS / FAIL / CANNOT VERIFY |
| `tool/verify_release_permissions.dart` | New CLI: `dart run tool/verify_release_permissions.dart <app.apk \| AndroidManifest.xml>`. It finds aapt2 through `AAPT2`, `ANDROID_HOME`, `ANDROID_SDK_ROOT` or `android/local.properties`. Exit codes: 0 PASS, 1 FAIL, 2 CANNOT VERIFY. It is read-only. |
| `test/tool/release_permissions_test.dart` | New, 13 tests:<br>• the exact list, which must equal the customer verifier's `allowedPermissions` (cross-repository check)<br>• the app manifest requests only its own 3 permissions; the library ones arrive only through the merge<br>• parsing, including CRLF<br>• rules: CAMERA, background location, a foreign DYNAMIC_RECEIVER and a wrong package FAIL; empty input is CANNOT VERIFY<br>• the real `app-release.apk` through the CLI → PASS, skipped when no APK exists |

**Admin:** no change.

**Preservation check:**
- Snapshot of all four repositories, compared with the end of the Cycle 5 audit.
- HEADs are unchanged: backend `b369f1b`, worker `bf90711`, customer `8269740`, admin `72ee887`.
- Stashes: 0.
- The only differences are the files listed above.
- Every other uncommitted file keeps an identical SHA-256 (backend 556 → 561 dirty files, worker 291 → 294, customer 359 → 360, admin 221 → 221).

## 3. D1: permission lists

### 3.1 Approved release permissions (identical for Customer and Worker)

| Permission | Source | Protection | Declared in the app's own manifest? |
|---|---|---|---|
| `android.permission.INTERNET` | app (earlier D1) | normal | yes |
| `android.permission.ACCESS_FINE_LOCATION` | app (earlier D1; arrival check, while in use) | dangerous (runtime prompt, contextual) | yes |
| `android.permission.ACCESS_COARSE_LOCATION` | app (earlier D1) | dangerous (runtime prompt, contextual) | yes |
| `android.permission.ACCESS_NETWORK_STATE` | firebase_messaging / firebase-auth (earlier D1) | normal | no (merge) |
| `android.permission.WAKE_LOCK` | firebase-messaging 25.1.3 | normal | no (merge) |
| `android.permission.POST_NOTIFICATIONS` | firebase-messaging 25.1.3 | dangerous (runtime prompt on Android 13+, contextual) | no (merge) |
| `com.google.android.c2dm.permission.RECEIVE` | firebase-messaging 25.1.3 / play-services-cloud-messaging 17.4.0 | normal | no (merge) |
| `com.google.android.providers.gsf.permission.READ_GSERVICES` | com.google.android.recaptcha 18.6.1 via firebase-auth | legacy Google permission | no (merge) |
| `<applicationId>.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION` | androidx.core 1.18.0 | signature (own app only) | no (merge; the only permission declared) |

**Reading of the D1 wording.** "the dependency-added Android permissions identified in instant_cycle5_report.md" was read to cover all four permissions that report identified (§3 D1, §4), **including `READ_GSERVICES`**. In Cycle 4 that permission had been "pending device validation". **CONFIRMED / APPROVED:** the Owner had explicitly approved `READ_GSERVICES` (see §7, item 1), so it stays in the approved set.

### 3.2 Observed in the release builds

| Artifact | How it was produced | Requested permissions | Declared | Verifier |
|---|---|---|---|---|
| Worker `app-release.apk`, arm64, SHA-256 `18cc86af…789b907`, built 2026-11-12 10:48 local; worker sources unchanged since | `flutter build apk --release --no-pub --target-platform android-arm64` (debug-signed; not distributable) | the 8 above + own DYNAMIC_RECEIVER (9) | own DYNAMIC_RECEIVER | **PASS** (`dart run tool/verify_release_permissions.dart …`, exit 0) |
| Customer `stagingRelease` merged manifest (`com.ecohomely.customer.staging`) | `gradlew :app:processStagingReleaseManifest` (merge only; BUILD SUCCESSFUL, inputs up to date) | the 8 above + own DYNAMIC_RECEIVER | own DYNAMIC_RECEIVER | **PASS** (`merged_release_manifest_test.dart`) |
| Customer `prodRelease` merged manifest (`com.ecohomely.customer`) | `gradlew :app:processProdReleaseManifest` | the same | own DYNAMIC_RECEIVER | **PASS** |

No customer release APK or AAB was built. That still needs `google-services.json` for staging/prod and a `key.properties`. These guards were **not** bypassed: no `-PallowDebugSigning` and no dev release. The full customer verifier, which also checks signing, Firebase and so on, therefore still cannot run against a real artifact.

### 3.3 Contextual prompts (unchanged and confirmed)

- **Notification prompt:** `requestPermission()` is called once, only inside `token()` (customer `FirebasePushMessaging`, worker `WorkerPushMessaging`). `token()` is called only after sign-in, by `PushCoordinator.signedIn()` (customer) and `WorkerPushCoordinator.signedInAsWorker()` (worker), and never at launch. Existing tests pin this:
  - customer `test/features/cycle4/cycle4_customer_test.dart`: `tokenRequests == 0` with the flags off and with Cycle 4 without Cycle 3
  - worker `test/features/instant/cycle4_features_test.dart`: `tokenRequests == 0` for an applicant or inactive worker, and with the flag off
- **Location prompt:** unchanged; it is asked at the arrival check.
- No unrelated permission was added. Background location in particular is not approved, and a worker test asserts that it FAILS.

## 4. D7: scheduler deployment configuration (prepared, not deployed)

| Requirement | Configuration | Test |
|---|---|---|
| One scheduler application | One `Microsoft.App/containerApps` resource, `activeRevisionsMode: Single`, command `python -m app.scheduler` with args `run`. | `test_one_scheduler_app` |
| Min replicas 1, max replicas 1 | `scale: {minReplicas: 1, maxReplicas: 1, rules: []}` | `test_exactly_one_replica` |
| No ingress | No `ingress` block and no probes. | `test_no_ingress` |
| Existing intervals unchanged | No `SCHEDULER_*` variable anywhere; the code defaults stay at 60/60/30/60 s. | `test_intervals_unchanged` |
| Crash lease 15 minutes | No code change: `LEASE_MARGIN` 10 min, and every task budget 5 min. `terminationGracePeriodSeconds: 330` lets SIGTERM finish the current task. | `test_crash_lease_stays_15_minutes_…` |
| Other maintenance remains separate scheduled jobs | `maintenance.jobs.json`, schedule-triggered `Microsoft.App/jobs`, parallelism 1, retry 0:<br>• `cleanup-raw` `0 * * * *`, 1800 s<br>• `integrity-check` `30 21 * * *`, 3600 s<br>• `expire-unpaid` `expireUnpaidCron`, 900 s | `test_maintenance_tasks_are_separate_…`, `test_evidence_jobs_match_phase_2_7`, `test_expire_unpaid_…` |

Safety properties:
- **The feature flag stays off by default.** `instantSchedulerEnabled` defaults to `"false"`, which deploys nothing. The process exits 2 while the flag is off, so a running min-1 app with the flag off would only restart in a loop. The evidence jobs and `expire-unpaid` also default to not deployed. The template turns on no task flag (auto-dispatch, notifications, escalation); those come from the API's settings.
- **Secrets are Key Vault references only**, read through the user-assigned identity. The registry is pulled with that identity, with no password. The FCM service-account JSON is a Key Vault secret mounted as a read-only file, and `FCM_CREDENTIALS_FILE` points to it.
- **The same image digest as the API.** `APP_ENV=production` processes enforce the full production configuration, as they do for the API.

**Not validated by Azure.** `az deployment group what-if` needs a subscription and `az login`; it was not run, and no az/bicep CLI is installed. The tests check structure, values and expression syntax against the code, not ARM's own validation. Run `what-if` first on the staging subscription once it exists.

### 4.1 D7 clarifications (after review, 2026-11-12)

Two review points were addressed: the scheduler feature flag, and the concurrency behaviour of `expire-unpaid`. Nothing else changed:
- D1 and D9 files are byte-identical.
- No Azure access.
- Lease 15 min, intervals unchanged.
- No Regular Services change.

#### Point 1: how the scheduler is enabled when deployed

**What the code does.**
- `python -m app.scheduler run` reads `INSTANT_SCHEDULER_ENABLED` through pydantic settings, which match env names case-insensitively.
- If the flag is false, the process prints "INSTANT_SCHEDULER_ENABLED is not true; nothing to do." and exits **2** (`EXIT_DISABLED`).
- A min-1 Container App would restart such a process for ever.

**What the original template did, and the gap.**
- The resource was created only when `instantSchedulerEnabled == 'true'` (default `'false'`), and `INSTANT_SCHEDULER_ENABLED=true` was placed **first** in the env.
- The API's `settings` were appended after it. If those settings carried `INSTANT_SCHEDULER_ENABLED=false`, in any letter case, the container received two conflicting entries, which is exactly the restart-loop risk raised.

**Now (`scheduler.containerapp.json`).** The deployment parameter `instantSchedulerEnabled` is the **only** switch:
1. **`'false'` (still the default) creates nothing.** The resource `condition` is unchanged; deployment is not enabled by default.
2. **`'true'` creates the app, and the env is built as:**
   ```
   filter(settings + keyVaultSecrets, name.toUpper() != 'INSTANT_SCHEDULER_ENABLED')
   + [INSTANT_SCHEDULER_ENABLED = 'true']
   + [FCM_CREDENTIALS_FILE] when FCM is configured
   ```
   An existing app therefore always has **exactly one** flag entry, and it is `true`. No copied API setting or Key Vault entry can switch it off, so the exit-2 path, and with it the restart loop, cannot occur through this template.
3. **Turning it off.** ARM is incremental: redeploying with `'false'` does **not** delete an existing app. The documented way to stop the scheduler is to delete the app. Setting the flag false on a live app is explicitly forbidden in the README, because it would loop. SIGTERM finishes the current task, and the leases protect the next start.
4. **Architecture is unchanged:**
   - one app, `activeRevisionsMode: Single`, min 1 / max 1, no scale rules
   - no ingress, no probes
   - `python -m app.scheduler run`
   - no `SCHEDULER_*` variables
   - a 330 s grace period
5. **The API's own flag.** The API's `INSTANT_SCHEDULER_ENABLED` setting stays separate. It only controls whether the staff status route `GET /operations/scheduler` is mounted.

**Regression tests** (`tests/test_deploy_scheduler_config.py`, 18 → 24). A small evaluator runs the template's real ARM env expression (`filter`, `lambda`, `concat`, `copyIndex`, …) with given parameters. It verifies that:
- with settings containing `INSTANT_SCHEDULER_ENABLED=false`, `instant_scheduler_enabled=false`, mixed-case duplicates, or the flag as a Key Vault entry, the container gets exactly one entry, `INSTANT_SCHEDULER_ENABLED=true`, and every other setting is kept in order
- the FCM file variable is added only when configured
- the evaluated env, read by the real `Settings`, gives `instant_scheduler_enabled is True`
- `run` with the flag off really exits 2, which is the path the template rules out
- the README documents delete-to-stop, never flag-false

#### Point 2: `expire-unpaid` concurrency (cron stays every minute)

**Investigation.**
- `run_expire_unpaid` takes the `payments-expire-unpaid` lease in `maintenance_locks` for budget + 10 min = 15 min (unchanged).
- A run that cannot take the lease reported `skipped_locked` and exited **3**, whatever the reason.
- Container Apps jobs mark every non-zero exit as a **failed execution**. With a one-minute cron, any run longer than a minute therefore produced "failures", and a genuinely crashed run looked identical to a healthy overlap.

**Change** (`app/payments/ops.py`; `app/maintenance/lock.py` gains a read-only `lease_of`):
- A skipped run now reports `lock_state` and `lease_acquired_at`, beside the existing `status: skipped_locked`, `held_by` and `lease_expires_at`.
- Every expire-unpaid holder leases for budget + `LEASE_MARGIN`, so the holder's own budget ends at `expires_at − 10 min`. That gives three states:

| `lock_state` | Meaning | Default exit (manual use, unchanged) | With `--in-progress-skip-ok` (the scheduled job) |
|---|---|---|---|
| `in_progress` | The holder is inside its budget: a normal concurrency skip. | 3 | **0** (execution Succeeded) |
| `released` | The holder finished while this run was looking. | 3 | **0** |
| `overdue` | The holder is past its budget, but its lease has not expired: it crashed or is stuck. | 3 | **3** (execution Failed, a genuine problem) |

- Other failures are unchanged: 1 for problems or an exception, 2 for payments off.
- **No duplicate processing.** The lease logic is untouched. A skipped run never takes, extends or changes the lease and processes nothing; the next run takes over only after the 15-minute lease expires.
- **Visibility.** A crash shows up as failed executions within 5 minutes (once the holder's budget is over), and the lease frees itself after 15 minutes.
- **The job template** (`maintenance.jobs.json`) keeps `expireUnpaidCron` at `* * * * *` (Owner-confirmed) and adds `--in-progress-skip-ok` to the args. `deployExpireUnpaid` still defaults to false.

**Regression tests** (`tests/test_expire_unpaid_concurrency.py`, 10 new; PostgreSQL):
- the classification boundaries (exactly at the end of the budget = `overdue`)
- lease and margin unchanged (15 min); exit codes unchanged
- the default still exits 3 on any skip
- an in-progress skip exits 0, processes nothing and leaves the holder's lease byte-identical
- an overdue lease still exits 3
- after the lease expires the next run takes over and processes the booking
- **two overlapping runs**: a second run starts while the first is inside a provider call. It skips (`in_progress`, exit 0, `held_by` = the first run), and the booking's events are exactly `payment_pending → cancelled`, i.e. processed once
- `released` counts as a normal skip
- the CLI passes the flag (on and off)

**Negative controls** (mutations applied, run and restored byte for byte; SHA-256 checked):
- Reverting the template to "flag first, settings after" → 3 tests fail.
- Letting `overdue` exit 0 → 1 test fails.
- Ignoring the flag (always exit 3) → 3 tests fail.

## 5. D9: Docker

### 5.1 Build and smoke test

**Image:** `ecohomely-api:c5-d9`, id `sha256:a6752d9161cc6bb044746b4025a9965e2a401cc7d1202bbc6f7d6a96e182a249`, built 2026-11-12T05:48:13Z from the pinned base `python:3.12-slim@sha256:5e2bdb1b…` (unchanged).

- **Build:** succeeds, and every guard passes. Only `mount` was removed: 87 → 86 packages.
- **Setuid/setgid:** 0 files (before: 8 setuid-root, 3 setgid-shadow).
- **User:** uid 10001.
- **Kept libraries:** `sqlite3` 3.46.1 and `curses` still import.
- **Smoke test (`scripts/ci/docker_smoke.sh`): RESULT OK, 0 failures, 1 warning.** The warning is the known one: image Python 3.12.16 against the CI pin 3.12.4. The passes include:
  - uid 10001
  - a clean `/app`
  - no credentials
  - **no setuid/setgid files (D9)**
  - **mount removed; libncursesw6 and libsqlite3-0 kept (D9)**
  - `/health` and `/ready` (503 → migrate → 200)
  - HEALTHCHECK healthy
  - no password in the logs
- **Negative control:** the same smoke test on the pre-D9 image `ecohomely-api:c5` → RESULT FAILED. It reports both D9 failures and names all 11 binaries: `unix_chkpwd su umount expiry mount newgrp passwd gpasswd chfn chage chsh`.
- **Dockerfile tests** (`test_tls_trust_store.py`, `test_m9a_production_hardening.py`): pass, as part of 76 passed, 1 skipped in the targeted run, and in the full suite.

### 5.2 Fresh Trivy scan comparison

Trivy 0.76.1 (pinned), run with a fresh empty cache. The DB was updated 2026-11-12T01:03:48Z, the same DB as the c5 baseline, so the comparison is like-for-like.

| | Before (`ecohomely-api:c5`) | After (`ecohomely-api:c5-d9`) | Δ |
|---|---|---|---|
| HIGH | 47 | **43** | −4 |
| MEDIUM | 74 | 73 | −1 |
| LOW | 65 | 64 | −1 |
| UNKNOWN | 19 | 19 | 0 |
| **Total records** | **205** | **199** | **−6** |
| Fixable | 0 | 0 | 0 |
| Distinct HIGH CVEs | 11 | 11 | 0 |
| Secrets in layers | 0 | 0 | 0 |
| New findings | — | **none** | |

- **Removed:** the 6 `mount` records:
  - CVE-2026-76642, CVE-2026-78408, CVE-2026-78409, CVE-2026-78410 (HIGH)
  - CVE-2026-3184 (MEDIUM)
  - CVE-2022-0563 (LOW)
- **The same 4 util-linux HIGH CVEs remain on Essential packages,** so the distinct HIGH count stays 11. The packages are `util-linux`, `bsdutils`, `login`, `libmount1`, `libblkid1`, `libuuid1`, `libsmartcols1` and `liblastlog2-2`. Removing them is not possible (Essential), and they cannot be fixed until Debian ships fixes.
- **The setuid strip does not change the count, but it removes the exploitation path.** Most of these advisories need a local privilege-escalation path through a setuid binary, and none is left.
- **The security scan still fails by design.** There are 199 failing advisories, 0 excepted, and **no exceptions were added**.

The remaining distinct HIGH CVEs:

| CVE | Packages | Notes |
|---|---|---|
| CVE-2025-69720 | libncursesw6, libtinfo6, ncurses-base, ncurses-bin | `libncursesw6` kept (Owner instruction) |
| CVE-2026-119373, -119374, -119379 | libsqlite3-0 | kept (Owner instruction; Python `_sqlite3`) |
| CVE-2026-16742 | libsystemd0, libudev1 | |
| CVE-2026-54369 | libacl1 | |
| CVE-2026-76642, -78408, -78409, -78410 | util-linux family | Essential |
| CVE-2026-9538 | perl-base | Essential |

## 6. Test evidence

| Check | Result |
|---|---|
| **Backend full suite on PostgreSQL** (disposable PG 16 on :55432, `DATABASE_URL` unset; 115 files in 23 foreground chunks; every chunk exit 0; 2795 s) | **3235 tests: 3222 passed, 0 failed, 0 errors, 13 skipped.** Cycle 4 had 3204 passed; the +18 are the new D7 tests. The 13 skips are all known:<br>• 10 live Azure tests (`ECOHOMELY_AZURE_IT` not set)<br>• 2 SQLite-only row-lock cases<br>• 1 "no OS PEM trust store file" on Windows |
| PG coverage gate (`check_pg_coverage.py --min-tests 2700`) | RESULT: OK |
| Migration drift (`check_migration_drift.py`, a disposable DB that was then dropped) | head `0026_instant_cycle4`, 0 differences, **NO DRIFT** |
| Offline migrations (`check_migrations_offline.py`) | 1345 lines of SQL, RESULT: OK |
| Constraints (`check_constraints.py`) | 72 exact pins, CONSISTENT |
| Config profiles (`check_config_profiles.py`) | development and staging OK; wildcard `FORWARDED_ALLOW_IPS` and the dev Firebase project in staging are REFUSED, as expected |
| D7 template tests | 18 passed (the original run). After the clarifications: 24 passed. |
| D7 clarifications, targeted (PostgreSQL) | `test_expire_unpaid_concurrency.py` + `test_deploy_scheduler_config.py`: **34 passed**. Negative controls are in §4.1. |
| D7 clarifications, backend regression (PostgreSQL, foreground chunks) | **All passed**, 0 failed:<br>• payments: concurrency + deploy + Cycle 2 owner decisions + Batch A, 108 passed<br>• maintenance locks: `test_maintenance_runs`, `test_evidence_ops`, `test_integrity_resume`, 46 passed<br>• scheduler: `test_instant_cycle4`, 17 passed<br>• contract fixtures: 11 passed<br>• live HTTP integration: 23 passed<br><br>No model or migration change, so drift and offline migrations are unaffected (last run: NO DRIFT at `0026_instant_cycle4`). The full suite was not rerun for the clarifications. |
| Docker build / smoke test / negative control | OK / OK (0 failures) / FAILED as intended |
| Fresh Trivy scan | §5.2 |
| Customer release-verifier tests (`test/tool/release_verifier`) | 106 passed, 2 skipped (the existing skips) |
| Customer full suite (`flutter test --no-pub`) | **992 passed, 7 skipped, 0 failed.** Cycle 4 had 989; this run has the net +1 verifier test and +2 merged-manifest tests. |
| Customer `flutter analyze --no-pub` | No issues found |
| Worker permission tests | 13 passed, including the real-APK CLI run |
| Worker verifier CLI on `app-release.apk` | RESULT: PASS, exit 0 |
| Worker full suite (`flutter test --no-pub`) | **1300 passed, 6 skipped, 0 failed.** Cycle 4 had 1287; the +13 are the new permission tests. |
| Worker `flutter analyze --no-pub` | No issues found |
| Customer staging/prod release manifest merge | BUILD SUCCESSFUL; both merged manifests PASS |

## 7. Unresolved decisions and open items (nothing below was changed)

**Owner decisions still open (from `instant_cycle5_report.md` §3):**
- D2: notification preferences
- D3: quiet hours and wording
- D4: activation authority and prerequisites
- D5: KYC document storage and retention
- D6: out-of-hours escalation recipients and channels
- D8: extra-work payment policy
- Earlier: decisions A–I, final prices and GST, Bathroom Cleaning

**Confirmations raised by this implementation:**
1. **`READ_GSERVICES` included under D1** (§3.1): **CONFIRMED / APPROVED.** The Owner had explicitly approved it earlier. It stays in the approved release permission set for both apps, and no further confirmation is needed.
2. **`expire-unpaid` cadence.** Resolved: every minute (Owner-confirmed). The overlap noise this item described is fixed (§4.1, point 2): a normal concurrency skip now exits 0, and only an overdue lease exits 3.
3. **D7 lease TTL and second instance.** Kept at 15 min, one instance, as instructed. Shortening it is a later decision, once staging timings exist.
4. **Scheduler resources.** 0.25 vCPU / 0.5 GiB is a proposal and costs money once deployed. Size it after the staging timings.
5. **Monitoring.** There is no Azure alert rule on scheduler staleness yet: `GET /operations/scheduler` reports `stale`, and job failures are visible in the job's execution history. Alert rules are part of staging provisioning, which was not started.

**Engineering findings held from the audit** (each changes behaviour, so each needs an Owner instruction):
- worker `allowBackup` defaults to true
- the worker app has no https-only API rule for release builds
- the worker app has no environment flavours (one Android id), and its iOS and Android ids differ
- iOS push is not configured in either app, and the customer app has no iOS staging bundle id
- staff role revocation is a hard delete
- no request IDs or structured logs
- `staging_runbook.md` predates Cycles 1–4

**Blockers that were not touched:**
- no customer release build without staging/prod `google-services.json` and signing keys
- worker builds are debug-signed
- no remotes or CI, and almost everything is uncommitted (the largest operational risk)
- no staging resources: provisioning was not started, as instructed

## 8. Final verification (after acceptance, 2026-11-12)

This was verification only: no application code, test, template or configuration file changed. The only file edited is this report.

The procedure is the established Cycle 5 one:
- the disposable PostgreSQL 16 container `ecohomely-phase1-test-pg` on 127.0.0.1:55432, database `ecohomely_e2e`
- `DATABASE_URL` unset, so the backend `.env` database was never used
- contract clients required (`ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`)
- every test file, sorted, in 12 batches of 10, each split into foreground halves: **24 chunks, every one exit 0, 3703 s in total**

### 8.1 Full backend suite

| Measure | Result |
|---|---|
| Test files | 116 (every `tests/**/test_*.py`); each run exactly once, with no file in two chunks |
| Collected (`pytest --collect-only`, same environment) | **3251**, all unique |
| Executed (merged JUnit of the 24 chunks) | **3251**, all unique |
| Passed | **3238** |
| Failed / errors | **0 / 0** |
| Skipped | **13** (below) |
| Missing (collected, not run) / extra (run, not collected) / duplicates | **0 / 0 / 0**: the collected node ids and the JUnit ids match one-to-one |

Compared with the earlier full run (3235 tests): +16 are the D7 clarification tests (6 template + 10 `expire-unpaid` concurrency).

**Skips** (all expected, none hides a failure):

| Count | Test | Reason |
|---|---|---|
| 10 | `test_azure_evidence_live` | Live Azure tests run only with `ECOHOMELY_AZURE_IT=1`. They are not run because Azure access is out of scope. |
| 1 | `test_evidence_raw_lifecycle::test_concurrent_completions_verify_once_and_delete_the_raw_once[sqlite]` | The row-lock race needs PostgreSQL; the **`[postgres]` variant ran and passed**. |
| 1 | `test_re_clean_workflow::test_a_create_that_loses_a_race_is_answered_like_a_retry[postgres]` | The interleaving it forces cannot happen on PostgreSQL, where the job's row lock serialises the requests. That serialisation is the protection; the test exercises the SQLite path. |
| 1 | `test_tls_trust_store` (one case) | There is no OS PEM trust store file on Windows. The Docker image is checked separately (smoke test). |

### 8.2 Gates

| Gate | Result |
|---|---|
| PostgreSQL coverage (`check_pg_coverage.py --min-tests 2700` on the merged JUnit) | tests 3251, passed 3238, skipped 13, failed/errored 0 → **RESULT: OK** (exit 0) |
| Migration head (`alembic heads`) | **`0026_instant_cycle4` (head)**: a single head, unchanged in Cycle 5 |
| Migration drift (`check_migration_drift.py`, own disposable database, dropped afterwards) | upgrade to `0026_instant_cycle4`, 0 model/schema differences → **NO DRIFT** (exit 0) |
| Offline migrations (`check_migrations_offline.py`) | 1345 lines of SQL → **RESULT: OK** (exit 0) |
| Constraints (`check_constraints.py`) | 72 exact pins → **CONSISTENT** (exit 0) |
| Configuration profiles (`check_config_profiles.py`) | development OK, staging OK; staging with `FORWARDED_ALLOW_IPS=*` **REFUSED**, staging with the development Firebase project **REFUSED**, each as expected → **RESULT: OK** (exit 0) |

### 8.3 Preservation

Snapshots were taken of all four repositories, with a SHA-256 of every uncommitted file, before and after the full run.

| Repository | HEAD (unchanged) | Stashes | Uncommitted files | Changed during the final verification |
|---|---|---|---|---|
| backend | `b369f1b` | 0 | 563 | none |
| worker | `bf90711` | 0 | 294 | none |
| customer | `8269740` | 0 | 360 | none |
| admin | `72ee887` | 0 | 221 | none |

- The D1, D7 and D9 files are byte-identical to the accepted implementation. Compared with the post-clarification snapshot, the only differing file is this report.
- No reset, restore, stash, commit or push was run. Nothing was deployed and Azure was not accessed.

## 9. Cycle 5 Formal Closure

> **CYCLE 5 IMPLEMENTATION: CLOSED**
>
> **STAGING READINESS: NOT APPROVED**
>
> **PRODUCTION LAUNCH: NOT APPROVED**

Recorded 2026-11-12, after Owner and ChatGPT review of the implementation (§1–§5), the D7 clarifications (§4.1) and the final verification (§8). This is documentation only: this section changes no code, test, migration, Dockerfile, deployment template or configuration.

### 9.1 Final decisions

| Decision | Final status | Notes |
|---|---|---|
| **D1** Android permissions | **ACCEPTED** | The release permission set in §3.1 is enforced by the customer release verifier and the new worker release permission verifier. The confirmation on `READ_GSERVICES` (§7, item 1) stays recorded as written there. |
| **D7** Scheduler implementation | **ACCEPTED LOCALLY** | **Azure ARM validation remains pending:** `az deployment group what-if` has not been run. **No Azure resources have been deployed.** The templates are a prepared configuration only (§4, §4.1). |
| **D9** Docker hardening | **ACCEPTED** | `mount` removed and setuid/setgid stripped (§5). **The remaining Docker vulnerabilities are documented and remain open:** 199 OS advisories, HIGH 43, 11 distinct HIGH CVEs, 0 fixable (§5.2), no exceptions. **This is not a security clearance:** the image security scan still fails by design. |

### 9.2 Final verification evidence (from §8)

- **Backend full suite on disposable PostgreSQL:** **3,251 tests; 3,238 passed; 0 failed; 0 errors; 13 skipped.** The skips are all expected and explained in §8.1.
- All 116 test files ran exactly once, across 24 successful chunks. The collected and executed tests match one-to-one, with no missing or duplicate tests.
- **All verification gates passed:**
  - PostgreSQL coverage gate: OK
  - migration head `0026_instant_cycle4`
  - migration drift: none
  - offline migrations: OK
  - all 72 constraint pins consistent
  - development and staging configuration gates: OK
- **Repository preservation confirmed:**
  - HEADs unchanged: backend `b369f1b`, worker `bf90711`, customer `8269740`, admin `72ee887`
  - no stashes
  - all existing uncommitted work preserved
- **No commits, pushes, deployments or Azure access** took place.

### 9.3 What remains open (unchanged)

Closing Cycle 5 does **not** resolve, remove or change any open item. Everything in **§7** is carried forward exactly as written:
- the open Owner decisions D2–D6 and D8, and the earlier decisions A–I, prices and GST, and Bathroom Cleaning
- the confirmations raised by this implementation that are still open (items 3–5). Item 1, `READ_GSERVICES`, is confirmed and approved; item 2, the `expire-unpaid` cadence, is resolved.
- the engineering findings held from the audit
- the blockers that were not touched

Staging readiness and production launch remain **not approved** until those items, ARM validation, staging provisioning and the open Docker vulnerabilities are addressed under separate Owner approval. No Cycle 6, staging or production work has been started.

## Appendix: evidence locations (session scratch, outside the repositories)

`C:\Users\sathi\AppData\Local\Temp\claude\7964442dd6e2d754\cb58c2c4-7430-4301-83ce-8ef6fbea5a0b\scratchpad\`:

| Path | Contents |
|---|---|
| `c5\docker_build_d9.log` | Docker build |
| `c5\docker_smoke_d9.log` | Smoke test on c5-d9 |
| `c5\docker_smoke_negative.log` | Negative control on c5 |
| `c5\scan\` | Trivy scan before D9 |
| `c5\scan_d9\` | Trivy scan after D9 (`summary.json`, `image.findings.json`, `image.trivy.json`) |
| `c5\customer_merge_d1.log` | Customer release manifest merge |
| `c5\customer_full_d1.log` | Customer full suite |
| `c5\worker_full_d1.log` | Worker full suite |
| `c5dsuite\` | Backend chunks (`chunks.jsonl`, `batch*.xml`, `merged.xml`, `offline.sql`) |
| `c5final\` | Final full verification (§8): `collected.txt`, 24 `batch*.xml`, `chunks.jsonl`, `merged.xml`, `coverage.log`, `drift.log`, `offline.log` / `offline.sql`, `constraints.log`, `profiles.log` |
| `c5\final_start.json`, `c5\final_end.json` | Preservation snapshots around the final run |
| `c5\end.json`, `c5\d_impl.json` | Preservation snapshots |
