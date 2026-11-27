# Phase 2.9F — Database recovery and release-blocker remediation

> **Local only.** Nothing was committed, staged, pushed or deployed.
> - No cloud resource was created. No Azure, Firebase or Entra service was
>   contacted.
> - Only the disposable PostgreSQL on `127.0.0.1:55432` was used; the shared
>   database on 5432 was never touched.
> - `EVIDENCE_STORAGE_REQUIRED` and `RE_CLEAN_WORKFLOW_ENABLED` were not
>   enabled. No guard, authentication rule or test was weakened.
> - The Phase 2.9E React Router 7.18.4 upgrade was preserved
>   (`package.json` / `package-lock.json` checksums unchanged).
> - **Not production-ready** (§8).

Scope: the five items approved after the Phase 2.9F inspection, in this
order: R10, profile builds, Worker signing, backend dependency
reproducibility, Node.js runtime.

## 1. Repository state

| Repo | Branch @ HEAD | Before (M / ?? / D) | After | Staged |
| --- | --- | --- | --- | --- |
| Backend | main @ `b369f1b` | 47 / 255 / 0 | 47 / 258 / 0 (+`constraints.txt`, `tests/test_database_hang.py`, this document) | 0 |
| Customer App | main @ `8269740` | 27 / 100 / 0 | 27 / 100 / 0 | 0 |
| Worker App | main @ `bf90711` | 53 / 122 / 1 | 53 / 122 / 1 | 0 |
| Management App | master @ `72ee887` | 43 / 71 / 0 | 43 / 71 / 0 | 0 |

- Every other modified file was already modified or untracked, so its count
  does not move.
- All earlier uncommitted work was preserved.

## 2. R10 — database hang and health checks

### 2.1 Cause (confirmed)

- The request engine uses `pool_pre_ping`. The ping (`SELECT 1`) runs over an
  already-open pooled socket, which has no read timeout.
- `connect_timeout` (3 s) only covers *new* connections.
- `/health`, `/ready` and the startup check used that same pool, so a database
  that stopped answering made them wait until the operating system gave up
  on TCP.
- An exhausted pool raised `sqlalchemy.exc.TimeoutError`, which was not
  handled and answered **500**.

### 2.2 Fix

| # | Change | File |
| --- | --- | --- |
| (a) | `Database.probe_engine`: a separate `NullPool` engine (same URL and connect arguments). `is_reachable()` opens a fresh connection on it every time, so `connect_timeout` bounds `/health`, `/ready` and the startup check. `dispose()` disposes both engines | `app/db/session.py` |
| (b) | `POSTGRES_TCP_ARGS` on both engines (PostgreSQL only): `keepalives=1`, `keepalives_idle=30`, `keepalives_interval=10`, `keepalives_count=3`, `tcp_user_timeout=15000` | `app/db/session.py` |
| (c) | `DATABASE_UNAVAILABLE_ERRORS = (OperationalError, PoolTimeoutError)`: `get_db` and the staff lookup (`staff_principal`) map an exhausted pool to the existing 503 `unavailable` | `app/db/session.py`, `app/auth/dev_actors.py` |

- No API, response shape, setting, probe path or runbook contract changed.
- SQLite is unaffected: no TCP arguments, and its probe still works.

### 2.3 Automated tests (`tests/test_database_hang.py`, 7 tests)

`FreezeProxy` is a loopback TCP relay to the disposable PostgreSQL. When
frozen it keeps every socket open but forwards nothing: a server that still
acknowledges TCP but never answers.

| Test | Before the fix | After |
| --- | --- | --- |
| `test_probes_answer_promptly_while_the_database_hangs[postgres]` (pool warmed; frozen; `/health` and `/ready` each < 6 s) | **FAILED**: `httpx.ReadTimeout` (hung for the full 30 s client timeout) | passed |
| `test_everything_recovers_without_a_restart[postgres]` (freeze, thaw; `/health`, `/ready`, Operations data route all 200) | **FAILED**: the frozen probe hung (`ReadTimeout`) before recovery could be checked | passed |
| `test_the_reachability_check_never_uses_a_pooled_connection` | **FAILED**: no `probe_engine` | passed |
| `test_postgres_connections_bound_a_lost_network` (the arguments actually handed to the driver, captured with SQLAlchemy's `do_connect` event, on both engines) | **FAILED**: no `probe_engine` | passed |
| `test_sqlite_keeps_its_plain_connections` | passed (control) | passed |
| `test_an_exhausted_connection_pool_is_a_503[sqlite]` / `[postgres]` (pool of 1 held by the test; Operations route; `/health` still `ok` on its own connection) | **FAILED**: `(500, 'internal')` | passed |

- How the "before" run was made: the saved pre-fix `session.py` and
  `dev_actors.py` were swapped in temporarily, and the fix was restored with
  matching checksums afterwards.
- Result: 6 failed, 1 passed before; **7 passed** after.
- Without `ECOHOMELY_TEST_POSTGRES_URL`: 4 pass and the 3 PostgreSQL tests
  skip, as for the rest of the suite.

### 2.4 Linux network-partition drill

Setup:
- the real API image, built locally twice from the same tree: "before" with
  the pre-fix files, "after" with the fix. Never pushed; removed afterwards;
- `python:3.12-slim`, Linux x86_64, psycopg 3.3.6 with bundled libpq 18.0.6;
- the disposable PostgreSQL container attached (not stopped) to a temporary
  Docker network at a fixed IP;
- dev configuration, dev seed;
- the partition is `docker network disconnect` of the database, so packets
  are silently dropped. Reconnecting uses the same IP;
- client cap 90 s.

Probe first:

| Request after the partition | Before | After |
| --- | --- | --- |
| `/health` | **no answer in 90 s** (client gave up) | 200 `database: unavailable` in **3.0 s** |
| `/ready` | 503 in 2.1 s | 503 in **3.0 s** |
| `worker/me` (pooled) | 503 in 3.0 s (`/health` had taken the stale connection) | 503 in **18.4 s** |

Data request first:

| Request after the partition | Before | After |
| --- | --- | --- |
| `worker/me` (pooled) | **no answer in 90 s** | 503 in **18.5 s** (15 s `tcp_user_timeout` + 3 s reconnect) |
| `/health` | 200 `unavailable` in 3.0 s | 200 `unavailable` in 3.0 s |

After reconnecting:
- `/health`, `/ready` and `worker/me` returned 200 on the first request in
  every run, with no restart;
- no password appeared in any container log.

Clean-up:
- network removed;
- drill containers and images removed;
- the disposable container is unchanged (still up on `127.0.0.1:55432`,
  default bridge only).

### 2.5 Verdict and residual risk

**R10 is resolved for what was tested:**
- the probes are bounded by `connect_timeout` (about 3 s) for both a hung
  server (proxy tests) and a network partition (Linux drill);
- pooled request connections are bounded at about 18 s during a partition
  on Linux;
- an exhausted pool is a 503;
- recovery needs no restart.

**Residual risk (not fixed, documented):**
- **Hung but TCP-alive server.** A request *already waiting on a pooled
  connection* when PostgreSQL stops answering waits until the server
  answers again. The proxy tests confirm the probes stay bounded in this
  case. Keepalives and `tcp_user_timeout` cannot detect it, because the
  peer's kernel still acknowledges. Bounding it would need query
  cancellation or a server-side statement timeout design (not in scope).
- **Thread pool exhaustion.** The pool allows 5 + 10 overflow connections,
  and other requests wait up to 30 s for a free one (then 503). Under heavy
  traffic, waiting requests can occupy the server's worker threads and delay
  `/health`. The platform liveness probe then restarts the replica, which
  also clears the pool.
- **Linux only.** `tcp_user_timeout` has no effect on Windows or macOS
  hosts; production runs on Linux.
- **Not validated against Azure.** Azure Database for PostgreSQL failover,
  gateway behaviour and Container Apps probes need the staging runbook.

## 3. Profile-build protection (owner decision I: profile = release rules)

| File | Change |
| --- | --- |
| Worker `lib/core/backend/backend_config.dart` | `static bool releaseRulesApply({release = kReleaseMode, profile = kProfileMode}) => release \|\| profile`; `fromEnvironment` passes `releaseBuild: releaseRulesApply()`; doc comment updated |
| Customer `lib/core/backend/backend_config.dart` | Same |
| Worker `test/core/backend/release_build_config_test.dart` | New group "build mode (Phase 2.9F)" (5 tests): the mapping; profile + mock without demo refused; profile demo build allowed and labelled; profile + backend needs Firebase (dev token refused); profile refuses placeholder evidence. One test renamed "debug/profile on mock data" → "debug on mock data" (same assertion: it is a debug build) |
| Customer `test/core/backend/release_build_config_test.dart` | 4 new tests (the mapping; profile + mock without demo refused, also with `auth=dev`; profile demo allowed; profile + backend: dev sign-in refused, Firebase used). **Replaced** "profile (kReleaseMode false): unchanged, like debug": it asserted the old policy that owner decision I reversed. Its configuration (`release: false`) is still covered by the debug test |

- **The explicit demo workflow is unchanged.** `ECOHOMELY_DEMO_BUILD=true`
  still gives a labelled mock-data build in release and now in profile.
- **Consequence for developers:** profiling on mock data needs
  `ECOHOMELY_DEMO_BUILD=true`, which shows the banner. Profiling against a
  backend needs Firebase sign-in.

| Check | Worker | Customer |
| --- | --- | --- |
| `flutter analyze` | No issues | No issues |
| Release-rule tests | `release_build_config_test.dart`: **15 passed** | `release_build_config_test.dart` + `production_gate_test.dart` + `session_lifecycle_test.dart`: **56 passed** |
| `flutter test` (full) | **1041 passed, 3 skipped** (1036 + 5 new; skips = opt-in live tests) | **332 passed, 1 skipped** (329 − 1 replaced + 4 new) |

**Not verified:** a real profile build starting on a device and showing the
refusal (needs a device or emulator).

## 4. Worker release signing

**Throwaway-key test (scratch copy of the Worker repository only):**
- The copy excluded `build/`, `.dart_tool/`, `.git/`, any `key.properties`
  and any keystore.
- `keytool` created a PKCS12 keystore with 2-day validity and DN
  `CN=ECOHOMELY THROWAWAY TEST KEY - NOT FOR DISTRIBUTION`.
- The password was random (`secrets.token_urlsafe`). It was written only to
  the scratch `android/key.properties` (mode 600) and never printed, logged
  or committed.
- Build: `flutter build apk --release --dart-define=ECOHOMELY_DEMO_BUILD=true`
  → `app-release.apk` (51.9 MB). Gradle printed **no** "signed with the
  DEBUG key" warning.
- `apksigner verify --verbose --print-certs`: **Verifies**, APK Signature
  Scheme v2, 1 signer, `CN=ECOHOMELY THROWAWAY TEST KEY - NOT FOR
  DISTRIBUTION`. **Not `CN=Android Debug`.** The existing release signing
  path (`android/app/build.gradle.kts` + `key.properties`) works.
- Clean-up:
  - the scratch copy, keystore, `key.properties` and APK were deleted;
  - the Gradle daemon the build started (PID started 11:07:35, during the
    build) was stopped to release a file lock;
  - no `*.jks` or `key.properties` remains in scratch;
  - the real repository never had one.

**Stale artifact removed (approved):**
- Path: Worker `build/app/outputs/flutter-apk/app-release.apk`.
- Confirmed before deletion:
  - git-ignored (`.gitignore:33 /build/`) and untracked;
  - 54,253,298 bytes, dated 2026-10-15 14:20 (the Phase 2.7 demo build);
  - its `.sha1` sidecar matched;
  - signer `CN=Android Debug`.
- Only that file was deleted. Its sidecar `app-release.apk.sha1` (now
  orphaned) and the debug build `app-debug.apk` were left, because they were
  not in the approval.

**Production signing (not done; the authorized release process):**
1. Create the upload keystore and keep it and its passwords in a password
   manager or Key Vault.
2. Write `android/key.properties`, which is git-ignored.
3. Bump `version:` in `pubspec.yaml`.
4. `flutter build appbundle --release` with the remote and Firebase defines,
   and no demo or dev flags.
5. Check the signer with `apksigner verify --print-certs`.
6. Enrol in Play App Signing.
7. Register the SHA-1/SHA-256 of both the upload key and Play's app-signing
   key in Firebase.
8. The Customer App uses the same Gradle logic.

## 5. Backend dependency reproducibility

| File | Change |
| --- | --- |
| `constraints.txt` (new) | 72 exact pins from `pip freeze` of the venv the full suite passes in, with a header (purpose, usage, how to update) |
| `.github/workflows/ci.yml` | `pip install -r requirements-dev.txt -c constraints.txt`; `constraints.txt` added to the pip cache key |
| `Dockerfile` | `COPY requirements.txt constraints.txt ./` + `pip install -r requirements.txt -c constraints.txt` |

| Validation | Result |
| --- | --- |
| Install in `python:3.12-slim` (Linux) with the constraints | exit 0; `pip check`: no broken requirements; `import app.main` ok |
| Linux install vs constraints | Every installed package matches a pin exactly. Unused pins: `colorama` and `tzdata` (Windows-only; ignored as intended) |
| `docker build --pull` (local, not pushed; removed afterwards) | exit 0; runs as uid 10001; fastapi 0.142.2, SQLAlchemy 2.0.54, psycopg 3.3.6, the pinned versions |
| `actionlint` 1.7.7 (backend and Management workflows) | 0 errors |

- No hash pinning or pip-tools (as instructed).
- The cross-repository fixture check (`test_client_copies_are_identical`)
  still skips in CI. It **remains an explicit local release gate**: run the
  full suite with `ECOHOMELY_CONTRACT_CLIENTS=<directory holding the client
  repositories>` before any release. No CI secret was added.

## 6. Node.js runtime: Node 24 (option B)

**Official schedule** (`nodejs/Release` `schedule.json`, read 2026-10-17):
- Node 20: end of life 2026-04-30;
- Node 22: end 2027-04-30;
- **Node 24: LTS since 2025-10-28, maintenance from 2026-10-20, end
  2028-04-30**;
- Node 26: LTS from 2026-10-28.

| File | Change |
| --- | --- |
| Management `Dockerfile` | All four stages `node:20-alpine` → `node:24-alpine`, plus a comment to keep it in step with CI |
| Management `.github/workflows/ci.yml` | `node-version: '22'` → `'24'`, with the same note |

| Validation | Result |
| --- | --- |
| In `node:24-alpine` (Node 24.22.0, npm 11.19.1), on a copy of the repo with the backend mounted read-only | `npm ci` exit 0, **0 `EBADENGINE`**; typecheck exit 0; vitest **558 passed, 2 skipped** (same as 2.9E, including the 3 backend-mirror tests); build exit 0; `prettier --check app tests` clean; `npm audit --omit=dev` **0 vulnerabilities** |
| `docker build --pull` of the Management image (placeholder public `VITE_ENTRA_*` build args; local only) | exit 0; 327 MB |
| Container runtime | Node 24.22.0; process user `node` (uid 1000), not root; `NODE_ENV=production`; contents `build/`, `node_modules/`, `package*.json` |
| 17-path production-server smoke + `POST /overview` + headers (same script as 2.9E) | **Identical** to the 2.9E baseline (7.18.4 on Node 22): `/` 302 → `/overview`; the 12 pages 200 with their titles; unknown path 404; `.data` 200/202; `__manifest` 204; encoded traversal path rendered as a job id; POST without an action 405; `content-type: text/html; charset=utf-8`, no `x-powered-by` |
| Clean-up | Container and image removed |

**Observations (pre-existing, not caused by this phase):**
- `typescript` 5.9.3 is installed in the runtime image as a peer dependency
  of `@react-router/node` / `@react-router/express`. It is inert, and the
  production audit is clean.
- `react-router-serve` loads `react-router/dist/development/…`. React Router
  7's Node export map points only at the development build. This was the
  same with 7.14.0 and 7.18.4 in 2.9E (server logs). Worth a separate review
  of React Router's production-build guidance.
- Local development is still Node 22.23.2. Developers should move to Node 24
  so that local, CI and the image agree; no `engines` field was added.

The React Router 7.18.4 upgrade is untouched (checksums
`package.json 7dc9e8c4bad5…`, `package-lock.json c94483526b19…`, as in
2.9E).

## 7. Full results

| Suite | Command | Result |
| --- | --- | --- |
| Backend (SQLite + disposable PostgreSQL + cross-repo contract checks) | `ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e ECOHOMELY_CONTRACT_CLIENTS=C:\Users\sathi\OneDrive\Desktop .venv/Scripts/python -m pytest -q -p no:cacheprovider -rs` | **2569 passed, 0 failed, 12 skipped** (28 min; 2562 in 2.9D + 7 new) |
| Backend R10 file, before / after the fix | `pytest tests/test_database_hang.py -v` | 6 failed, 1 passed / **7 passed** |
| Worker | `flutter analyze` / `flutter test` | No issues / **1041 passed, 3 skipped** |
| Customer | `flutter analyze` / `flutter test` | No issues / **332 passed, 1 skipped** |
| Management (Node 24 container) | `npm ci`, typecheck, `vitest run`, build, `prettier --check app tests`, `npm audit --omit=dev` | exit 0 / **558 passed, 2 skipped** / exit 0 / clean / 0 vulnerabilities |
| Workflows | actionlint 1.7.7 | 0 errors (backend, Management) |

**Backend skips (12, all expected):**
- 10 live Azure tests;
- 2 dialect-specific row-lock tests.

**Failures:** none in the final runs. The only failures this phase:
- the deliberate pre-fix R10 run;
- one first-run assertion bug in my own unit test (`create_connect_args`
  does not show `connect_args`). It was rewritten to capture the driver
  arguments and confirmed failing before / passing after.

Runs were sequential. The client suites and container builds waited for the
backend suite, so they did not disturb its timing-sensitive tests.

## 8. Remaining risks and unresolved release blockers

**From this phase:**
- **R10 residual** (§2.5): in-flight requests against a hung but TCP-alive
  server; thread pool pressure; Azure failover behaviour not validated.
- **Profile refusal on a device** not observed; the Worker orphan
  `app-release.apk.sha1` remains.
- **Node 24 locally:** developers are still on Node 22.
- **React Router development build** loaded by the SSR server (pre-existing;
  needs review).

**Still open from earlier phases:**
- **Owner decisions:**
  - B1/D11 `EVIDENCE_STORAGE_REQUIRED=true` approval;
  - incidents I-2/I-3/I-5/I-7 and the reporting window (R6);
  - the real Operations contact number;
  - U5; earnings A/U8; retention G/H; maintenance J; launcher names K;
  - D4 Customer Firebase project.
  - Decision I is now settled: profile builds follow the release rules.
- **Management dev-tooling advisories** (vite, postcss, nanoid,
  source-map-js, esbuild; dev-only; 4 high, 1 low): a separate approval is
  needed for the vite 8.3 / rolldown 1.2 toolchain upgrade.
- **R11:** 500 on an unmigrated schema (low; readiness gate covers it).
- **CI:** the workflows have never run on a CI service; actions are pinned
  by tag, not SHA; the cross-repo fixture check is a local gate.
- **`android:allowBackup`** review for the Worker pending-photo queue.
- **Requires real providers or devices (none tested):**
  - **Azure:** storage, managed identity, live evidence tests, PostgreSQL
    Flexible Server failover/PITR, Container Apps probes, revisions and
    rollback, Key Vault, monitoring;
  - **Firebase:** phone sign-in on Android/iOS, iOS plumbing (F3/F4), API-key
    restrictions, SHA registration of the real keys;
  - **Entra:** registrations, tokens, staff grants;
  - **Devices:** camera, upload, GPS, restart recovery, signed release builds
    with the owner's keystore, store submission.

**Not production-ready.**
