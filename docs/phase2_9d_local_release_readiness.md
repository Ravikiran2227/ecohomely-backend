# Phase 2.9D — Local release readiness and blocker closure

> **Local only.** Nothing was committed, staged, pushed or deployed.
> - No cloud resource was created. No Azure, Firebase or Entra service was
>   contacted. No device was used.
> - Only the disposable PostgreSQL on `127.0.0.1:55432` (`ecohomely_e2e`) was
>   used. The shared database on 5432 was never touched.
> - `EVIDENCE_STORAGE_REQUIRED` and `RE_CLEAN_WORKFLOW_ENABLED` were not
>   enabled. No startup guard, authentication rule or test was weakened.
> - **Not production-ready.** Real-provider and device verification is still
>   outstanding (§8).

## 1. Baseline repository state (2026-10-17)

| Repo | Branch | HEAD | Working tree before (M / ?? / D) | After | Staged |
| --- | --- | --- | --- | --- | --- |
| Backend `instant/ecohomely_backend` | main | `b369f1b` | 47 / 254 / 0 | 47 / 255 / 0 (this document) | 0 |
| Customer `instant/customer/ecohomely_customer` | main | `8269740` | 27 / 100 / 0 | 27 / 100 / 0 | 0 |
| Worker `instant/worker/ecohomely_worker` | main | `bf90711` | 53 / 122 / 1 | 53 / 122 / 1 | 0 |
| Management `dashbord/ecohomely-admin` | master | `72ee887` | 43 / 71 / 0 | 43 / 71 / 0 | 0 |

- The "before" counts match the Phase 2.9C final counts exactly.
- All changes from earlier phases (2.3A–2.9C, listed in each phase document)
  were preserved. No reset, clean, stash or checkout was used.
- The Worker App's single deletion (the moved `MainActivity.kt`) is
  untouched. `dashbord/dashbord` was not accessed.
- The three files changed in this phase were already modified or untracked,
  so the counts do not move.

## 2. Changes made and why

| # | File | Change | Why | Verified |
| --- | --- | --- | --- | --- |
| C1 | Worker `test/features/jobs/evidence_upload_ui_test.dart` | "upload progress and the checking step are visible": the two completers are now created inside `runAsync`, and the test waits until the PUT is actually being held (`putHeld`, 5 s timeout) instead of a fixed 100 ms | Root cause of the 2.9C flake (§3). The fixed wait was a symptom; the real defect was the completer's zone | 17/20 before → 30/30 after, under full CPU load; full Worker suite passes |
| C2 | Worker `test/features/jobs/evidence_upload_fakes.dart` | `FakeEvidenceBackend.putHeld`: an optional completer, completed when a PUT starts waiting on `holdPut` | The signal C1 waits on. It is null by default, so the other `holdPut` users (plain `test()`s in the service and integration tests) are unchanged | Full Worker suite |
| C3 | Backend `requirements.txt` | `fastapi>=0.115,<1` → `fastapi>=0.121,<1`, with a comment | The 2.9C D1 fix uses `Depends(get_db, scope="function")`. That parameter first appears in FastAPI **0.121.0**: checked in the published wheels, where `Depends()` has no `scope` in 0.115/0.118/0.120 and has it in 0.121/0.122. With 0.115–0.120 (allowed before) the app would fail at import. CI installs from these ranges (§5) | `pip install --dry-run -r requirements-dev.txt` resolves with nothing to change (installed: 0.142.2); full backend suite passes |

**Proposed, not applied (owner decision): Management security upgrade (§5.3).**

No application code, business rule, incident status, configuration default or
production guard was changed.

## 3. Asynchronous test reliability (Worker `evidence_upload_ui_test.dart`)

**Before:**
- 20 runs of the file while the backend suite ran: **17 passed, 3 failed**.
- All three failures had the same signature: the "Uploading" step was shown,
  then "Before photo • Verified" never appeared. The test took about 7 s
  instead of about 1 s.

**Root cause, proven with a temporary probe test (deleted afterwards):**
- `holdPut` was a `Completer` created in the widget test's fake-async zone.
- The upload runs in real time inside `runAsync`. If the PUT reached the fake
  storage *after* `holdPut.complete()` had been called, its `await` on that
  future was scheduled in the fake zone and never ran.
- So the PUT hit its 2 s transport timeout three times (`maxAutoAttempts` 3)
  and the photo ended `failed`.
- The fixed 100 ms only decided which ordering happened, which is why the
  test failed under load.

| Probe (`capture` → `idle`, hold already released) | Result |
| --- | --- |
| Completer created in the fake-async zone | `failed`, 3 PUTs, 6,128 ms |
| Completer created in the real zone | `verified`, 1 PUT, 47 ms |

**Fix:** C1 + C2. Deterministic: the test proceeds when the PUT is held, and
fails with a `TimeoutException` (not silently) if it never is.

**After:** 30/30 runs of the file under the same load. 10/10 for an
intermediate variant. Full Worker suite: 1036 passed.

**Remaining real-time waits (not changed; none observed failing):**
- `evidence_upload_ui_test.dart` `tapReal` (50 ms, then `idle()`);
- `remote_availability_capacity_test.dart:265`;
- `remote_job_actions_offers_test.dart:313`;
- `remote_job_completion_test.dart:535`.

They could be made condition-based in the same way if they ever flake.

## 4. Release configuration findings (Customer and Worker)

| Area | Worker App | Customer App | Assessment |
| --- | --- | --- | --- |
| Mock data in release | Refused unless `ECOHOMELY_DEMO_BUILD=true`, which adds a permanent DEMO banner; demo + remote refused; an unknown `ECOHOMELY_DATA_SOURCE` refused (`backend_config.dart`) | Same rules | OK |
| Dev auth in release | Remote + release requires `ECOHOMELY_AUTH=firebase`, so a dev token can't ship; placeholder evidence refused with Firebase and in release | Remote + `ECOHOMELY_AUTH=dev` refused in release | OK |
| **Profile builds** | `kReleaseMode` is false, so profile builds may use mock data without the banner and remote with a dev token | Same | Open owner decision I (unchanged): whether profile builds count as release |
| Firebase configuration | None compiled in; four `--dart-define`s, validated at startup; no `google-services.json` | `firebase_options.dart` and `android/app/google-services.json` are **tracked** and compiled in for project `ecohomely-dev` (2.9B F2); no `GoogleService-Info.plist` | Public client identifiers, not secrets. They must be API-key-restricted in the Firebase console; a separate staging project needs a config change (D4) |
| iOS phone auth | No URL scheme, no `GoogleService-Info.plist`, no APNs setup | Same | Blocked (2.9B F3/F4) |
| Android signing | `key.properties` (git-ignored with `*.jks` / `*.keystore`), else debug-signed with a Gradle warning; an incomplete file fails the build | Same | OK. No `key.properties` exists locally. **The existing `build/…/app-release.apk` (Worker, Phase 2.7 demo build) is signed with `CN=Android Debug`** (checked with `apksigner verify --print-certs`) and must never be distributed |
| iOS signing | `CODE_SIGN_STYLE = Automatic`, no `DEVELOPMENT_TEAM` | Same | Needs the owner's Apple team and profiles (I6) |
| Transport | No cleartext flag or network security config; no ATS exception. Release builds block `http://` by platform default; no app-level `https` check (2.9B §1.8) | Same | OK for release; use HTTPS URLs only |
| Permissions | Internet, fine and coarse location; iOS camera and location usage strings | Internet only | Consistent with the features |
| Launcher names | `ecohomely_worker` | `ecohomely_customer` | Owner decision K |
| `android:allowBackup` | Not set (Android default: backup allowed) | Not set | Low. Worth reviewing for the Worker App's pending-photo queue before store release; not changed (product/privacy decision) |

**Secret handling.** A scan of every tracked and non-ignored file in all four
repositories looked for account keys, private keys, Google API keys, Slack /
GitHub / Stripe tokens and client secrets. The only hits were the Customer
App's two Firebase client-configuration files above (expected public
identifiers). In addition:
- the backend and Management `.env` files are git-ignored;
- their `.dockerignore` files exclude `.env` / `.env.*`;
- no value was copied into this report.

## 5. CI workflow audit (definitions only; no CI service used)

### 5.1 Local validation

| Check | Result |
| --- | --- |
| `actionlint` 1.7.7 (official Docker image, read-only mount), all four `ci.yml` | **0 errors** in each |
| Worker / Customer `flutter pub get --enforce-lockfile` | exit 0 in both; `pubspec.lock` SHA-1 unchanged |
| Management `npm ci` (in a scratch copy, so the repo's `node_modules` was not touched) | exit 0, 301 packages; `npm ls --all` exit 0, so `package-lock.json` is consistent with `package.json` |
| Backend `pip check` (local venv) | no broken requirements |
| The jobs' commands | Run locally; see §6 |

### 5.2 Findings

| # | Finding | Severity | Status |
| --- | --- | --- | --- |
| CI1 | Permissions `contents: read` on all four; no `secrets.*`; no deploy, push or publish step; concurrency cancels superseded runs | — | OK |
| CI2 | Backend dependencies are **ranges without a lockfile**. CI and the Docker image install the newest versions in range, not the versions tested locally. One range was already wrong (FastAPI, fixed: C3) | Medium | C3 done. **Recommended:** a pinned constraints/lock file (e.g. `pip-tools`) used by CI and the Dockerfile |
| CI3 | Backend CI does not check out the client repositories, so the cross-repository fixture-copy check (`test_api_contract_fixtures.py:84`) **skips in CI**. It ran locally (§6) | Low–Medium | Recommended: a multi-repo checkout or a fixture-sync job |
| CI4 | Python 3.12 in CI = Dockerfile `python:3.12-slim` = local venv 3.12.4. Flutter 3.41.5 in CI = local | — | OK |
| CI5 | Node 22 in CI and locally, but the Management `Dockerfile` uses `node:20-alpine` (2.9B F8 / D10). Node 20 is past end of life | Medium | Owner decision D10; not changed |
| CI6 | Actions are referenced by tag (`@v4`, `@v5`, `@v2`), not commit SHA | Low | Recommended before enabling: pin to SHAs (supply-chain hardening) |
| CI7 | No artifacts are uploaded (test reports, coverage, the built image). Failures would be visible only in the job log | Low | Acceptable; optional JUnit upload |
| CI8 | Backend `timeout-minutes: 90`. Local full runs take 52–70 min on this machine; a 2-core runner may be slower | Low | Watch the first real runs |
| CI9 | Branch triggers match the repositories (`main` ×3, `master` for Management) | — | OK |

### 5.3 Dependency vulnerabilities (Management) — release blocker, fix verified but not applied

`npm audit --omit=dev` on the current lock reports **10 production
advisories (1 critical, 6 high, 2 moderate, 1 low)**. They sit in the SSR
runtime (`react-router-serve` → express), for example:
- `react-router` 7.14.0: GHSA-49rj-9fvp-4h2h (turbo-stream deserialization,
  "unauthenticated RCE"), GHSA-chx6-hx7r-mcp5 / GHSA-8x6r-g9mw-2r78 (DoS),
  open-redirect and CSRF advisories;
- `proxy-addr` 2.0.7: GHSA-jqcg-44mw-7w3h (critical, IP spoofing);
- `compression` 1.8.1: GHSA-vc2v-76pw-4v95 (DoS).

These come from the npm advisory database; exploitability in this app was not
assessed.

**Trial in a scratch copy:**
- Pins changed: `react-router`, `@react-router/node`, `@react-router/serve`
  and `@react-router/dev` `7.14.0` → `7.18.4` (exact pins kept);
  `react-router-dom` `^7.18.4`.
- Steps: the old `react-router*` lock entries removed, then `npm install`,
  then `npm audit fix`.
- Results:
  - typecheck exit 0;
  - vitest **555 passed, 5 skipped**. The 3 extra skips are the
    backend-mirror tests, which can't find `../../instant/ecohomely_backend`
    from the scratch location; they are unrelated to the upgrade;
  - build exit 0; `prettier --check app tests` clean;
  - production audit **10 → 1 moderate** (`qs` under express 4; would need
    an `overrides` entry).
- **Why not applied:** it moves **100 lock entries**, including vite
  8.0.7→8.3.4, rolldown 1.0.0-rc.13→1.2.14, esbuild 0.27→0.28 and Babel.
  That is a dependency-policy change for the owner.
- **To apply:** the same pin changes, then `npm install` and
  `npm audit fix`, then the full Management checks (including the 3
  backend-mirror tests in place).

The backend and Flutter apps were not audited with a vulnerability scanner in
this phase (no scanner is installed; not added).

## 6. Test results (this machine, 2026-10-17)

Run one after another, except that the Step 3 repetitions overlapped the
backend suite on purpose (to reproduce the load-dependent flake).

| Repo | Command | Result |
| --- | --- | --- |
| Backend (full, SQLite + disposable PostgreSQL, cross-repo contract checks) | `ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e ECOHOMELY_CONTRACT_CLIENTS=C:\Users\sathi\OneDrive\Desktop .venv/Scripts/python -m pytest -q -p no:cacheprovider -rs` | **2562 passed, 0 failed, 12 skipped** (52 min, 08:48–09:40) |
| Worker App | `flutter analyze` / `flutter test` | No issues / **1036 passed, 3 skipped** (the opt-in live tests) |
| Customer App | `flutter analyze` / `flutter test` | No issues / **329 passed, 1 skipped** (the opt-in live test) |
| Management | `npm run typecheck` / `npx vitest run` / `npm run build` | exit 0 / **558 passed, 2 skipped** (26 files + the skipped opt-in live file) / exit 0 |
| Management | `npx prettier --check app tests` / `npx prettier --check .` | clean / the same 11 pre-existing files as in 2.8E–2.9C (`.prettierrc`, 8 docs, `react-router.config.ts`, `tsconfig.json`) |
| Worker (Step 3) | `flutter test test/features/jobs/evidence_upload_ui_test.dart` ×20 before, ×30 after | 17/20 → **30/30** |

**Skips (backend, 12, all expected):**
- 10 live Azure tests (`ECOHOMELY_AZURE_IT` not set);
- `test_evidence_raw_lifecycle.py:224` (PostgreSQL-only row lock, SQLite
  variant);
- `test_re_clean_workflow.py:660` (an interleaving PostgreSQL row locks make
  impossible).

**Failures:** none in the final runs. The only failures this phase were the
3/20 pre-fix Step 3 runs (§3). The backend client-suite counts equal 2.9C's.

## 7. Operational recovery coverage

Legend:
- **Drill** — run by hand in this phase against a local server process and
  the disposable PostgreSQL;
- **Tests** — automated, in the suite above (SQLite and PostgreSQL unless
  noted);
- **Azure** — requires real Azure; not tested.

### 7.1 Local drill (Phase 2.9D)

Setup:
- `uvicorn app.main:create_app --factory`, started from a scratch directory
  so the backend's `.env` could not be read;
- `APP_ENV=development`, dev auth, the disposable `DATABASE_URL`;
- a separate `alembic.ini` in the scratch directory pointing at the same
  database.

| Step | Observed |
| --- | --- |
| Empty schema, API running | `/health` 200 `database: ok`; `/ready` **503** `schema: not_migrated`; a worker data route **500** |
| `alembic upgrade head` + dev seed, API **not** restarted | `/ready` **200** (`database`, `schema` ok); worker route 200 |
| Database frozen (`docker pause`) | The **first request reusing a pooled connection hung ≥ 180 s**: curl gave up at 180 s, and the server logged the failed check about 183 s after the pause. Later requests: `/health` 200 `database: unavailable`, `/ready` 503, worker route 503 `unavailable`, each in about 3 s (`connect_timeout`) |
| Database resumed, API not restarted | `/health`, `/ready`, worker route all 200 on the first request |
| Logs | Only `Database connectivity check failed: OperationalError`; the connection password never appears |

**New findings from the drill (not fixed; recommendations):**
- **R10 — a hung database can block requests for minutes.**
  - `Database.is_reachable()` and request sessions use `pool_pre_ping`. The
    ping runs over an existing pooled socket, which has no client-side read
    timeout; `connect_timeout` (3 s) only covers new connections.
  - The liveness endpoint `/health` itself blocks. A platform liveness probe
    would then fail and restart replicas, and request threads can pile up.
  - `docker pause` models a hung server (TCP still acknowledged by Docker's
    proxy). A real network partition on Linux would hang until the kernel
    gives up on TCP, which is much longer by default.
  - **Recommendation:**
    - (a) keep the liveness probe independent of the database, or bound
      `/health`'s check;
    - (b) add libpq keepalive and `tcp_user_timeout` connection options for
      PostgreSQL;
    - (c) confirm both against Azure PostgreSQL (failover, partition).
  - Not changed here: neither (a) nor (b) can be validated on this Windows
    machine, and (a) changes the probe contract the runbook documents.
- **R11 — data routes answer 500 on an unmigrated schema.** Low.
  - `/ready` correctly keeps traffic away (runbook §4 step 3 + probes), so
    this only matters if traffic is routed without readiness.
  - Recommendation: map missing-table errors to 503, or rely on the readiness
    gate and alert on 5xx.
- **Operational note:** the disposable container is started with `--rm`
  (`docs/phase1_integration_testing.md`), so `docker stop` deletes it. An
  early drill attempt stopped it, which removed the container and its
  throwaway data. It was recreated with the documented command; the final
  drill used `docker pause`. No other container was touched.

### 7.2 Coverage by scenario

| Scenario | Verified locally | Procedure (runbook §) | Needs real Azure |
| --- | --- | --- | --- |
| **Database outage** | Drill (§7.1); 2.9C HTTP test `test_a_database_outage_over_http` and the separate-process unreachable-URL check: `/health` 200 `unavailable`, `/ready` 503, worker and staff routes 503 (not 500), no password in logs; automatic recovery without restart (drill) | §8 readiness probe takes the replica out; **R10** for hangs; restart replicas if requests hang (they clear the pool) | Azure PostgreSQL failover/restart behavior, PITR restore to a new server (§7 data), firewall/VNet partitions |
| **Readiness failures** | `tests/test_readiness.py`; `test_a_migrated_production_server_is_alive_and_ready`; drill: `not_migrated` → migrate → ready without restart; production checks (`worker_auth`, `staff_auth`, `evidence_storage`, `evidence_required`) tested with fakes | §4 migrate before traffic; §2 configuration; a failed start is a configuration error (fix the setting, never bypass) | Container Apps readiness/startup probes, Key Vault references, real provider checks |
| **Interrupted evidence uploads** | Backend: retry and resume tests (`test_a_partial_failure_keeps_the_raw_object_and_a_retry_succeeds`, `test_an_unexpected_processing_crash_keeps_the_raw_object`, `test_duplicate_completions_finalise_once`, `test_pending_uploads_expire`, `test_the_retry_limit_is_bounded_and_the_upload_then_expires`). Worker: `an upload interrupted by an app restart resumes with the same upload`, link-expired and object-lost resend, idempotent `client_upload_id` | Nothing to do server-side: the app resumes; expired uploads become `expired` and raw objects are cleaned | Real mobile networks, app kill on a device, real SAS expiry |
| **Failed evidence verification** | Rejected/quarantined uploads (`test_bad_uploads_are_rejected_recorded_and_quarantined`, size, duplicates); storage outage never yields `verified` (`test_storage_outages_never_produce_verified_evidence`); review pass re-reads photos, tampered/missing → 409, storage down → 503 nothing written (2.9C HTTP); legacy `mock://` never passes in production; `integrity-check` mismatch reporting and cursor safety (`test_integrity_resume.py`, 8 tests) | §8: `integrity-check` exit 1 or any mismatch → alert; the worker retakes a rejected photo | Azure re-read latency/failures, diagnostic logs, managed identity |
| **Raw-upload cleanup failures** | `test_cleanup_is_bounded_and_stops_at_a_storage_outage`, `test_a_cleanup_failure_mid_batch_leaves_consistent_state`, `test_cleanup_finishes_a_verified_uploads_failed_raw_deletion`, `test_a_failed_raw_deletion_is_retried_by_a_repeated_completion`, `test_cleanup_never_deletes_verified_evidence_whatever_the_state_or_time`; `test_a_storage_outage_is_reported_as_a_problem` (exit 1); `--confirm` required (exit 2) | §8: exit 1 → investigate, next scheduled run retries; work cut off by `--max-minutes` is exit 0 `more_due`; the Azure lifecycle backstop removes raw blobs the app misses | The scheduled Container Apps Job, the lifecycle rule itself, soft delete |
| **Maintenance lock contention** | `test_maintenance_runs.py`: one holder at a time; only the holder releases; 6 concurrent starters → exactly 1 lease (threads); a crashed run's lease expires and is taken over once; a second run never overlaps; the lease is released when the run fails; `test_overlapping_runs_never_race_on_the_cursor` (integrity). Not drilled via the CLI: `cleanup-raw` needs a real storage provider (`none` / `azure_blob` only) | §8: exit 3 = another run holds the lease, normal once; repeated 3s = stuck lease, which expires by itself after the run budget + `LEASE_MARGIN` (10 min); never delete the lease row by hand while a run may be alive | Overlapping schedules in Container Apps Jobs |
| **Failed deployments and rollback** | Startup refusals tested (settings and `create_app`, 2.9A); `test_schema_migration.py` / migration tests including guarded downgrades and `0023` downgrade/upgrade (`test_append_only_audit.py`); built image run locally in 2.9C (`/ready` 200 with shipped migrations) | §6 order: migrate → deploy → `/ready` 200 → shift traffic; §7: previous revision, forward fix preferred, `downgrade -1` only online after a backup, PITR to a **new** server | Container Apps revisions and traffic shifting, registry, Key Vault, PITR restore drill (none done) |

The runbook (`docs/staging_runbook.md`) remains **not executed**. Nothing in
§7.2's last column was tested.

## 8. Remaining blockers

**Engineering (local; can be done without cloud):**
- **Management dependency advisories** (§5.3): apply the verified upgrade
  after the owner approves it; add a `qs` override.
- **R10** hung-database behavior (§7.1): probe design + keepalive /
  `tcp_user_timeout`; needs Linux/Azure validation.
- **R11** 500 on an unmigrated schema (low).
- **CI2** backend lockfile; **CI3** cross-repo contract check in CI;
  **CI6** SHA-pinned actions.
- Decide profile-build policy (owner decision I) and `allowBackup` (Worker).

**Owner decisions (unchanged from 2.8E–2.9C):**
- B1/D11 `EVIDENCE_STORAGE_REQUIRED=true` approval;
- incidents I-2/I-3/I-5/I-7 and the reporting window (R6);
- the real Operations contact number;
- U5; earnings A/U8; retention G/H; maintenance J; launcher names K;
- profile builds I; D4 (Customer Firebase project); **D10 (Node 20 → 22 in
  the Management image)**.

**Requires Azure, Firebase, Entra or physical devices (not tested in this
phase; see `phase2_9b_staging_assessment.md` §9, all "Not run"):**
- **Azure:**
  - evidence storage, managed identity, delegation SAS and lifecycle; the 10
    skipped live tests; `ops azure-smoke`;
  - PostgreSQL Flexible Server (TLS, failover, PITR restore drill, R10 under
    partition);
  - Container Apps probes, revisions, rollback and traffic shift; Key Vault;
    the maintenance jobs on schedule; monitoring and alerts;
  - the runbook end to end.
- **Firebase:**
  - Worker and Customer phone sign-in on Android and iOS; the staging
    project (D4); API-key restrictions; SHA fingerprints;
  - iOS URL scheme, `GoogleService-Info.plist` and APNs (F3/F4).
- **Entra:** API + SPA registrations, v2 tokens, consent, staff grants.
- **Devices:**
  - camera, upload, GPS arrival and restart recovery
    (`phase2_5e_device_test_checklist.md`);
  - signed release builds (the owner's upload keystore, Apple team);
  - store submission.
- **CI service:** the four workflows have never run remotely. **No claim is
  made that CI passes.**

## 9. Files changed in this phase

- Worker App:
  - `test/features/jobs/evidence_upload_ui_test.dart` (C1);
  - `test/features/jobs/evidence_upload_fakes.dart` (C2).
- Backend:
  - `requirements.txt` (C3);
  - this document (new).
- Customer App, Management App: none.
- Outside the repositories:
  - scratch files only (logs, the probe, the Management trial copy);
  - the disposable PostgreSQL container was recreated from its documented
    command (§7.1). It is left migrated and seeded by the drill; any test run
    resets it.

**Not production-ready.**
