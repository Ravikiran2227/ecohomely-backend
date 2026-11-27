# Phase 2.9C — Local integration and safety verification

> **Local only.** Nothing was committed, staged, pushed or deployed.
> - No cloud resource was created, and no Azure, Firebase or Entra service
>   was contacted.
> - Only the disposable PostgreSQL on `127.0.0.1:55432` (`ecohomely_e2e`)
>   was used; the shared database on 5432 was never touched.
> - `EVIDENCE_STORAGE_REQUIRED` and `RE_CLEAN_WORKFLOW_ENABLED` were not
>   enabled; no guard was weakened.
> - **Not production-ready.** Real-provider verification is still
>   outstanding (§7).

## 0. Starting point

| Repo | Branch | HEAD | Working tree before (M / ?? / D) |
| --- | --- | --- | --- |
| Backend | main | `b369f1b` | 45 / 251 / 0 |
| Customer App | main | `8269740` | 27 / 99 / 0 |
| Worker App | main | `bf90711` | 53 / 121 / 1 |
| Management App | master | `72ee887` | 43 / 70 / 0 |

All earlier uncommitted work was preserved; nothing is staged. Final counts
are in §8.

## 1. Defects found and fixed

Both were found only because requests now travel over a **real socket**.
In-process `TestClient` calls wait for the whole request cycle, so they
cannot see either one.

### D1 — A response could be sent before its database commit (data-integrity defect)

- **Cause:**
  - The request session was committed in the exit code of the `yield`
    dependency `get_db`.
  - In FastAPI 0.142, a `yield` dependency's default scope runs that exit
    code **after the response has been sent**.
- **Effect:**
  - A client could receive 200 before the write was committed, so an
    immediate read could miss it.
  - Worse, if the commit then failed, the client had already been told
    "success" while nothing was stored.
- **Evidence:**
  - The production end-to-end lifecycle, run over HTTP, intermittently saw a
    job event appear *after* the 200 (1 run in 4).
  - Deterministic regression tests reproduced it, failing before the fix on
    SQLite and PostgreSQL:
    - **slow commit:** the 200 arrived while the row was not yet committed;
    - **failing commit:** the API answered 200 while nothing was stored.
- **Fix:**
  - Both sites that depend on `get_db` now use
    `Depends(get_db, scope="function")`: `app/workers/dependencies.DbSession`
    and `app/auth/dependencies.get_current_worker`. They must match, so the
    request keeps one shared session.
  - The commit or rollback now runs when the endpoint returns, before the
    response; a failed commit is the existing 503 `unavailable`.
  - The reason is documented on `get_db` (`app/db/session.py`).
- **Verified:**
  - `test_a_write_is_committed_before_its_response_is_sent[{sqlite,postgres}-{slow,fails}]`
    pass;
  - the previously flaky HTTP lifecycle passed 8 of 8 repeated runs;
  - the full suite passes (§6).

### D2 — A database outage made staff requests fail with 500 instead of 503

- **Cause:** `staff_principal` (`app/auth/dev_actors.py`) opens its own
  session for the staff lookup, outside `get_db`, and did not handle
  `OperationalError`.
- **Effect:** any Operations/Quality request during an outage answered
  500 `internal` (an "unhandled error"), while worker routes correctly
  answered 503.
- **Fix:** the lookup maps `OperationalError` to the same 503 `unavailable`
  ("Database is unavailable.").
- **Verified:** `test_a_database_outage_over_http`, and by hand against a
  separately started server process (§3.3).

No business rule, job status, earnings or incident workflow was changed.

## 2. Evidence safety (step 2)

| Guard | Coverage | Status |
| --- | --- | --- |
| Production refuses to start without enforced real evidence, worker auth, staff auth | `test_evidence_production_guard.py`, `test_production_authorization.py`, `test_config.py` (2.9A); manual start refusals (2.9A) | Existing; all pass |
| Placeholder (`mock://`) submission refused in production | `test_e2e_production_auth` (now also over HTTP) | Existing; all pass |
| **New:** legacy `mock://` rows already in a production database can never pass review (409 `evidence_not_verifiable`, nothing written; fail still allowed) | `test_legacy_placeholder_evidence_never_passes_a_production_review[sqlite,postgres]` | Added (gap) |
| **New:** the request-time requirement is forced in production even if the setting were off; development follows the setting | `test_every_production_request_requires_stored_evidence` (5 cases) | Added (gap) |
| Review pass re-reads stored photos; tampered or missing → 409; storage down → 503, nothing written | `test_evidence_lifecycle.py` (strict mode) + **new** production HTTP `test_a_review_pass_fails_closed_while_storage_is_down_over_http` | Existing + added |
| Upload failures: storage outage, completion before bytes, too-small image, another worker | **new** `test_upload_and_verification_failures_over_http` | Added |

## 3. Local backend integration (step 3)

### 3.1 HTTP integration tests (in the suite)

**`tests/http_server.py`:**
- serves the real app under **uvicorn on `127.0.0.1`** (ephemeral port, a
  background thread);
- `HttpApi` is a plain `httpx.Client` over TCP.

**`tests/test_http_integration.py`:**
- runs on databases built by **`alembic upgrade head`**: SQLite, and the
  disposable PostgreSQL;
- uses fake Firebase verifiers, the real Entra verifier with local keys, and
  the in-memory storage double.

| Test | What it proves over HTTP |
| --- | --- |
| `test_a_migrated_production_server_is_alive_and_ready` | `/health` 200; `/ready` 200 with all six checks `ok` on a migrated database |
| `test_the_recorded_contract_scenario_over_http` | The full recorded Customer/Worker/Management scenario (booking, dispatch, lifecycle, evidence uploads and signed reads, incidents, scope changes, quality, errors). Every response keeps its fixture shape and every request fixture is accepted |
| `test_every_route_refuses_anonymous_callers_over_http` | All 100 paths: 401 without a token (`/health`, `/ready` 200) |
| `test_a_write_is_committed_before_its_response_is_sent` (×4) | D1 |
| `test_concurrent_scope_change_decisions_over_http` | 6 concurrent decisions: exactly one recorded; the rest 409 `already_decided` (SQLite may also answer 503 when locked); one `decided` event |
| `test_retries_are_recorded_once_over_http` | Scope-change, incident and booking retries return the same record (201 then 200); same key with another body → 409 |
| `test_cross_worker_and_cross_role_access_is_refused_over_http` | Another worker 403/404; Quality on an Operations decision 403; wrong-realm, dev and garbage tokens 401; another customer's booking 403; nothing written |
| Evidence tests (§2) | Legacy placeholders, upload failures, storage outage |
| `test_a_database_outage_over_http` | `/health` 200 unavailable, `/ready` 503, worker and staff data routes 503 (D2), no password or host in responses or logs |

`tests/test_e2e_production_auth.py` now runs every production flow twice:
in-process **and** over HTTP (`transport="http"` in
`tests/production_auth.production_app`).

### 3.2 A separately started backend process, called by each client's own code

- **Database:** the disposable PostgreSQL, reset and `alembic upgrade head`
  (`0023_append_only_audit`), then `python -m app.dev.seed`.
- **Process:** `python -m uvicorn app.main:create_app --factory --host
  127.0.0.1 --port 8765`, as the Dockerfile starts it, with
  `APP_ENV=development`, `ENABLE_DEV_AUTH=true`, the disposable
  `DATABASE_URL` and `CORS_ALLOWED_ORIGINS=http://localhost:5173`.
- It was started from a scratch directory, so the backend's local `.env`
  (not read) could not influence it.

| Check | Result |
| --- | --- |
| `GET /health` / `GET /ready` | 200 `ok/ok` / 200 `ready` (`database`, `schema` ok) |
| Anonymous `/api/v1/worker/me` | 401 |
| Dev worker token → `/worker/me` | 200 `w-1001` |
| CORS preflight from `http://localhost:5173` | 200 with `access-control-allow-origin`; another origin → 400 |
| **Worker App** `test/live_backend/live_backend_test.dart` (app's `WorkerApiClient` + repositories) | 3 passed: offers, a job and scope changes load; a business-rule refusal reaches the app with the backend's message and changes nothing; another worker's job and a bad token are refused |
| **Customer App** `test/live_backend/live_backend_test.dart` | 1 passed: catalog → booking → retried booking (same id, `replayed`) → my bookings → detail; another account's read refused |
| **Management** `tests/live-backend.test.ts` (app's `createApiClient` + API functions) | 2 passed: health, jobs, job, history, incidents, scope changes; Quality Reviewer 403, anonymous 401 |

- The three client live tests are **opt-in**: they skip unless
  `ECOHOMELY_LIVE_BACKEND_URL` is set (verified), so normal runs and CI are
  unchanged.
- **Observation, not a defect:** the dev seed gives `w-1001` no work
  schedule, so schedule-aware dispatch refuses its offer acceptance ("Your
  current schedule does not cover this job."). The live Worker test asserts
  that refusal.

### 3.3 Failure scenario against a separate process

A second server process, with `DATABASE_URL` pointing at an unreachable
PostgreSQL (fake password):

| Request | Result |
| --- | --- |
| `/health` | 200, `database: unavailable` |
| `/ready` | 503 `not_ready` (`database: unavailable`, `schema: unknown`) |
| Worker and Operations data routes | 503 `unavailable` |
| Logs | The password never appears |

## 4. Failure scenarios (step 4) — where each is covered

| Scenario | HTTP integration | In-process (unit / mocked) |
| --- | --- | --- |
| Missing / invalid authentication | route sweep; wrong-realm, dev and garbage tokens | `test_production_authorization.py`, `test_staff_realm`, client tests |
| Cross-worker / cross-role | §3.1 isolation test; production e2e over HTTP | `test_scope_changes.py`, `test_incidents.py`, `test_quality_review_access.py`, Management role-gate tests |
| Duplicate requests / retries | §3.1 retries; Customer live retry | idempotency tests per feature |
| Concurrent scope-change decisions | §3.1, 6 concurrent requests over HTTP (SQLite + PostgreSQL) | `test_scope_changes.py` (2 threads) |
| Evidence upload / verification failures | §2 (HTTP tests) | `test_evidence_lifecycle.py`, `test_evidence_raw_lifecycle.py` |
| Backend / database unavailable | §3.1 outage test; §3.3 separate process | Worker/Customer/Management error-state tests (mocked backends) |
| Readiness with dependencies missing | §3.1 outage test; migrated-ready test | `tests/test_readiness.py` (2.9A) |

## 5. CI validation (step 5) — local only, no cloud CI

| Check | Result |
| --- | --- |
| `actionlint` 1.7.7 (official Docker image, read-only mount) on all four `.github/workflows/ci.yml` | exit 0, no findings, in each repo |
| Backend `image` job: `docker build -t ecohomely-api:phase29c-local .` | Built (exit 0). `.dockerignore` excludes `.env*`, `.venv`, tests, docs, deploy. Not pushed |
| Built image run against the disposable PostgreSQL (`host.docker.internal:55432`, dev config) | `/health` 200, `/ready` 200 (`schema: ok`: the image ships its migrations), dev worker 200, runs as uid 10001, Docker `HEALTHCHECK` → `healthy`. Container stopped and removed; the local image `ecohomely-api:phase29c-local` remains (`docker rmi` to delete) |
| Backend `alembic upgrade head --sql` (offline) | Renders (2.9A) |
| Worker / Customer `flutter pub get --enforce-lockfile` | exit 0 in both; `pubspec.lock` hashes unchanged |
| Management lockfile | `npm ls --all` exit 0; every dependency is in `package-lock.json`. Six optional WebAssembly helper packages (`@emnapi/*`, `@napi-rs/wasm-runtime`, `@tybys/wasm-util`, `tslib`) are installed locally but not in the lock; `npm ci` would not install them. Harmless |
| The CI jobs' commands (tests, analyze, typecheck, build, formatting) | Run locally (§6) |

**Not done:** no CI service was used. `npm ci` was not run (it would
reinstall `node_modules`).

## 6. Test results (final runs)

| Repo | Command | Result |
| --- | --- | --- |
| Backend | `ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e ECOHOMELY_CONTRACT_CLIENTS=C:\Users\sathi\OneDrive\Desktop .venv/Scripts/python -m pytest -q -p no:cacheprovider -rs` | **2562 passed, 0 failed, 12 skipped** (2528 in 2.9A + 34 new; wall time 9 h 13 min — the run overlapped the client suites and the night, earlier runs took 50–70 min) |
| Worker App | `flutter analyze` / `flutter test` | No issues / **1036 passed, 3 skipped** (the opt-in live tests) |
| Customer App | `flutter analyze` / `flutter test` | No issues / **329 passed, 1 skipped** (the opt-in live test) |
| Management | `npm run typecheck` / `npx vitest run` / `npm run build` | exit 0 / **558 passed, 2 skipped** (26 files + the skipped opt-in live file) / exit 0 |
| Management | `npx prettier --check app tests` / `npx prettier --check .` | clean / the same 11 pre-existing files as in 2.8E and 2.9A |
| Live (opt-in) | `ECOHOMELY_LIVE_BACKEND_URL=http://127.0.0.1:8765 …` (Worker, Customer, Management) | 3 / 1 / 2 passed against the running local backend (§3.2) |

**Skips:**
- Backend: 10 live Azure tests (no Azure) and 2 dialect-specific row-lock
  tests.
- Clients: only the new opt-in live tests.

**Flaky (pre-existing, not changed):** the Worker App's
`test/features/jobs/evidence_upload_ui_test.dart` "upload progress and the
checking step are visible" failed once.
- The full Worker suite was running at the same time as the backend suite.
- The test gives the photo pipeline a fixed 100 ms of real time inside
  `runAsync`.
- It passed 5 of 5 runs on its own and in the final Worker run.
- Not an app defect; it could be made condition-based later.

## 7. What kind of evidence each result is

| Category | What it covers |
| --- | --- |
| **Local HTTP integration (passed)** | `tests/test_http_integration.py` (23); `tests/test_e2e_production_auth.py` HTTP variants (6); a separately started uvicorn process exercised by curl and by the three clients' opt-in live tests (§3.2–3.3); the built Docker image run locally (§5) |
| **Contract tests** | `tests/contract/` (backend recorded fixtures; also replayed over HTTP in §3.1); client contract tests: Worker `test/contract/`, Customer `test/contract/`, Management `tests/contract/`. These parse recorded responses; they do not call a backend |
| **Unit and mocked** | The rest of the backend suite (in-process `TestClient` on SQLite/PostgreSQL); the Worker, Customer and Management suites (mocked HTTP clients) |
| **Requires real providers or devices — NOT tested** | Azure Blob (live suite skipped; managed identity, delegation SAS, lifecycle, diagnostics); Firebase Phone Auth (Customer and Worker, Android and iOS); Microsoft Entra sign-in (v2 tokens, SPA consent); physical-device camera, upload and GPS; HTTPS ingress, CORS on a real origin, platform probes. See `docs/phase2_9b_staging_assessment.md` §9 (all checks "Not run") |

## 8. Files changed in this phase

**Backend:**
- App:
  - `app/db/session.py` (`get_db` doc);
  - `app/workers/dependencies.py`, `app/auth/dependencies.py` (D1);
  - `app/auth/dev_actors.py` (D2).
- New tests: `tests/http_server.py`, `tests/test_http_integration.py`.
- Updated tests:
  - `tests/production_auth.py` (`transport="http"`);
  - `tests/test_e2e_production_auth.py` (both transports);
  - `tests/test_evidence_production_guard.py` (+5 cases).
- New doc: this document.

**Worker App:** `test/live_backend/live_backend_test.dart` (new, opt-in).

**Customer App:** `test/live_backend/live_backend_test.dart` (new, opt-in).

**Management App:** `tests/live-backend.test.ts` (new, opt-in).

**Final working-tree counts (M / ?? / D):** Backend 47 / 254 / 0; Customer 27 / 100 / 0; Worker 53 / 122 / 1; Management 43 / 71 / 0. HEADs unchanged; nothing staged.

**Disposable database:** left migrated and seeded by the live run until the
final suite reset it. Nothing else was used.

## 9. Remaining blockers

- The Azure subscription and access confirmations (Phase 2.9B §5.1);
  provider setup; D4–D6, D9–D14.
- Real-provider and device verification (`phase2_9b` §9), including iOS
  phone-auth configuration (F3/F4).
- R6 (incident reporting window) and other owner decisions from 2.8E.
- CI not yet running on a CI service.
- The flaky Worker widget test (§6) could be made condition-based.

**Not production-ready.**
