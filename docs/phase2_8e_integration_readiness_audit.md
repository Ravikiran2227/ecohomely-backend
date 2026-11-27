# Phase 2.8E — Cross-repository integration and readiness audit

Audit only: no feature work and no fixes were made in this phase. Nothing was
committed, staged, pushed or deployed; no cloud resource was created; only
the disposable PostgreSQL on 127.0.0.1:55432 was used. **ECOHOMELY is not
production-ready** (§6).

## 1. Executive summary

- **Local implementation is coherent and well tested.** Every repository
  passes its full local suite (§3). A scripted sweep of all 99 production
  routes (807 requests with no credentials, development tokens and
  wrong-realm tokens) found no route that answers anything but a refusal. Without
  credentials every route/method answers 401 (`/health` 200), and no
  development route is mounted in production (§5.1).
- **Integration is verified by contract, not end to end.** The clients are
  tested against fixtures recorded from the real backend routes, and the
  backend against fakes of Firebase, Entra and Azure. No client has talked to
  a running backend in an automated test, and no real provider or device was
  exercised.
- **Most critical gap: evidence is not yet mandatory.** With
  `EVIDENCE_STORAGE_REQUIRED` off (required in this phase), the production
  API accepts free-text placeholder evidence references (e.g. `mock://…`)
  for ordinary jobs, and their quality pass does not require verified
  evidence. Only re-clean follow-ups are gated. Production startup only
  *warns* (the Phase 2.5F refusal is not built). This must be closed before
  any real customer job.
- **Open business decisions block features, not the core flow:**
  - earnings (A / U8);
  - issue closure and follow-up withdrawal (U5);
  - incident resolution, cancellation, alerting and evidence (I-2, I-3, I-5,
    I-7) and the time window for reporting;
  - scope-change follow-ups;
  - evidence deletion (G, H);
  - maintenance scheduling (J);
  - launcher names (K);
  - profile builds (I).
- **No confirmed functional defect** was found in this audit. The findings in
  §5.3 are risks and hardening gaps.

## 2. Repository state (verified, nothing changed)

| Repository | Branch | HEAD (unchanged) | Staged | Modified | Deleted | Untracked files |
| --- | --- | --- | --- | --- | --- | --- |
| Backend `instant/ecohomely_backend` | main | `b369f1b` | 0 | 41 | 0 | 243 |
| Customer `instant/customer/ecohomely_customer` | main | `8269740` | 0 | 27 | 0 | 98 |
| Worker `instant/worker/ecohomely_worker` | main | `bf90711` | 0 | 53 | 1 (`android/…/com/example/ecohomely_worker/MainActivity.kt`, moved to `com/ecohomely/…` in Phase 2.3A) | 120 |
| Management `dashbord/ecohomely-admin` | master | `72ee887` | 0 | 39 | 0 | 67 |

All work since the baseline snapshots is uncommitted and preserved. No reset,
clean or stash was used. `dashbord/dashbord` was not accessed.

## 3. Test results

All suites were rerun for this audit on 2026-10-16 (no code had changed
since Phase 2.8D).

| Suite | Command | Result |
| --- | --- | --- |
| Backend, full (SQLite + disposable PostgreSQL; cross-repository contract checks including the client copies) | `ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e ECOHOMELY_CONTRACT_CLIENTS=<Desktop> .venv/Scripts/python -m pytest -p no:cacheprovider -q -rfEs` | **2,508 passed, 0 failed, 12 skipped** (48 min, 11:43–12:32 UTC) |
| Worker | `flutter analyze` · `flutter test` | No issues · **1,036 passed** |
| Customer | `flutter analyze` · `flutter test` | No issues · **329 passed** |
| Management | `npm run typecheck` · `npm test` · `npm run build` · `npx prettier --check app tests` | exit 0 · **548 passed** (25 files) · build exit 0 · clean |
| Management, whole repository | `npx prettier --check .` | 11 files flagged: existing docs and config files untouched since the baseline (not new) |
| Route authorization sweep (audit probe; scratch script, not added to the repository) | production-configured app on a throwaway SQLite file | 99 paths / 110 route-methods / 807 requests: without credentials all **401** (except `/health` 200); development, wrong-realm and garbage tokens all refused; **0** development routes mounted |

**Skipped (12), all expected:**
- 10 live Azure tests (`tests/test_azure_evidence_live.py`): they need
  `ECOHOMELY_AZURE_IT=1` and a real storage account;
- 1 row-lock test that is PostgreSQL-only, skipped in its SQLite variant
  (`test_evidence_raw_lifecycle.py:224`);
- 1 interleaving that PostgreSQL row locks make impossible
  (`test_re_clean_workflow.py:660`).

**Environment limitations:**
- one Windows development machine, no CI;
- long suites slow down when run in parallel;
- a transient PostgreSQL connection timeout during the Phase 2.8D run
  coincided with the machine sleeping and did not reproduce (42/42 on
  rerun);
- the Android SDK licence status is "unknown" (not accepted by the
  assistant).

## 4. Lifecycle integration matrix

Legend:
- **L** — implemented and tested locally (real routes, real database:
  SQLite and PostgreSQL);
- **F** — the provider is a fake or mock (Firebase, Entra, Azure SDK, device
  camera/GPS);
- **C** — contract-tested (the client parses recorded backend payloads) but
  not end to end;
- **D** — blocked by a business decision;
- **I** — blocked by provider or infrastructure configuration;
- **X** — missing or defective.

| # | Flow | Status | Evidence | Gaps |
| --- | --- | --- | --- | --- |
| 1 | Customer booking creation and idempotency | L, F, C | `test_customer_booking_api` (18), `test_customer_package_booking` (22), `test_customer_session_race`; Customer contract fixtures | Real Firebase customer sign-in (I); no price, payment or cancellation (D: pricing not designed) |
| 2 | Worker authentication, assigned-job access, lifecycle | L, F, C | `test_workers_jobs_api`, `test_production_authorization` (20), `test_e2e_production_auth`, `test_e2e_booking_lifecycle`; Worker contract and app tests | Real Firebase worker project and linking of real workers (I); device runs (I) |
| 3 | Evidence capture, upload, verification, submission | L, F, C | `test_evidence_lifecycle` (25), `test_evidence_raw_lifecycle` (17), `test_evidence_production_guard`; Worker upload tests with a fake camera and transport | **Not mandatory** (§1, §5.3 R1); Azure live test not run (I); camera on device not tested (I) |
| 4 | Incidents: report, queue, notes, acknowledge | L, F, C | `test_incidents` (15 test functions, each on SQLite and PostgreSQL), `test_incidents_migration`; Worker and Management incident tests and contracts | I-5 resolution/cancel (D); I-2/I-3 real alerting (D, I); I-7 evidence (D); the contact number is not configured (I); reporting window not decided (D, §5.3 R6) |
| 5 | Scope changes: request, queue, decision, worker visibility | L, F, C | `test_scope_changes` (15 test functions on both databases, incl. a threaded decision race), migration test; Worker and Management tests and contracts | Customer approval, any job effect, withdrawal, evidence/notes (D) |
| 6 | Quality Reviewer access and decisions | L, F, C | `test_quality_review_access` (10), `test_evidence_access_production`, `test_evidence_access_denials` (12); Management quality tests and contracts | Real Entra tenant and app registrations (I); placeholder evidence can pass for first visits (R1) |
| 7 | Re-clean creation, linked follow-up, evidence gate | L, F | `test_re_clean_workflow` (15), `test_re_clean_production` (5), `test_e2e_re_clean_production` (3); Management re-clean tests | Off by design (`RE_CLEAN_WORKFLOW_ENABLED=false`); production refuses it without a real verifier (I: Azure); issue close / withdraw (D: U5) |
| 8 | Worker earnings | L (unavailable state only) | `backend_earnings_unavailable_test`, `test_financial_boundaries` | No ledger or policy (D: A/U8). Backend-connected apps correctly show "not available" |
| 9 | Management authorization and route protection | L, F, C | `test_production_authorization`, the §5.1 sweep, Management session/role tests | Some Operations pages lack a UI role gate (R7, cosmetic: the backend refuses); real Entra sign-in (I) |

**End-to-end as a whole:** the backend's in-process E2E tests drive one
booking through dispatch, execution, customer confirmation and quality, with
production-style identities faked. No test runs a client app against a
running backend process, and nothing ran on a phone or in Azure.

## 5. Security and data-integrity findings

### 5.1 Verified (with evidence)

| Check | Result | Evidence |
| --- | --- | --- |
| Role and ownership on every route | Pass | Sweep of the production route table (99 paths, 110 route/methods, 807 requests: without credentials all 401 except `/health`; development tokens and wrong-realm tokens all refused); per-feature 403/404 tests (another worker's job → 403/404; another worker's incident or scope change → 404; Quality Reviewer ↔ Operations → 403; inactive staff → 403) |
| Production cannot fall back to development auth | Pass | `Settings` refuses `ENABLE_DEV_AUTH` and non-Firebase customer auth in production; `create_app` refuses dev providers and non-Firebase customer identity; no `/dev` route in the production table (sweep); Management refuses Entra + dev sign-in together (`app/config.ts`) |
| Cross-worker / cross-customer leakage | Pass in tests | Worker reads scoped to the token's worker; customers to their own bookings; incident and scope-change worker views exclude staff ids, internal notes and reasons (tests); Quality packet redacts the customer's name, id, address, coordinates and instructions (`test_quality_review_access`) |
| Idempotency | Pass | Customer bookings, evidence uploads (`client_upload_id`), incident reports and notes, and scope-change requests: same key + body → original; another body → 409; concurrent duplicates resolved on unique constraints |
| Atomic and concurrent decisions | Pass | Compare-and-set on incidents, scope changes, quality decisions, re-clean creation, dispatch and offers; threaded and stale-session tests; PostgreSQL row locks where relevant |
| Append-only history | Pass (application level) | `job_events`, `evidence_access_log`, `incident_events`, `scope_change_events` have no update or delete code path or route; tests assert no PUT/PATCH/DELETE. **Not enforced in the database** (R3) |
| No unintended job changes | Pass | Incident and scope-change tests snapshot the job (status, worker, schedule, duration, priority, package, territory, updated_at, events, offers) before and after; `test_incident_scope_boundaries` pins the 17 job statuses; `test_financial_boundaries` pins no financial columns or routes |
| Mock evidence never counts as real | **Partial** | `mock://` is never viewable and never *verifiable* (re-clean gate). But with the flag off it is still *accepted* on first visits, and first-visit passes don't verify (R1) |
| No signed URLs, tokens or secrets in logs | Pass in tests | Evidence and access tests assert no `sig=`, storage keys, Bearer or JWT in logs or responses; settings errors hide input values (Phase 2.7); the log calls reviewed log ids only |
| Quality Reviewer / customer exposure | Pass | Redacted packet; there is no customer evidence route (U4); refused reads are audited without cross-job data |
| Feature flags and startup guards | Consistent, with one gap | Re-clean refused in production without a real verifier; dev auth refused; a non-real evidence storage is refused; DB TLS required; release builds can't run mock data unless they are labelled demos. **Gap:** production starts with `EVIDENCE_STORAGE_REQUIRED` off (warning only), and with default `WORKER_AUTH_PROVIDER=dev` / `STAFF_AUTH_PROVIDER=none` (fails closed with 503 / no staff routes, but isn't refused) (R2) |

### 5.2 Confirmed defects

None found in this audit. (Defects found in earlier phases were fixed and are
covered by tests: settings errors echoing the database password, the Alembic
logger disabling, a time-sensitive Entra test, and Worker release builds
silently using mock data.)

### 5.3 Risks and unknowns (not defects; ranked)

| Id | Risk | Severity | Type | Recommendation |
| --- | --- | --- | --- | --- |
| R1 | Placeholder evidence accepted and passable for ordinary jobs while `EVIDENCE_STORAGE_REQUIRED` is off | **Critical before launch** | Engineering + infrastructure | Provision Azure, run the live test, then turn on `EVIDENCE_STORAGE_REQUIRED` and build the Phase 2.5F startup refusal |
| R2 | Production starts in a degraded configuration (evidence not required; worker or staff auth unset → 503 / no staff API) instead of refusing | High | Engineering | Production startup refusal for an unset worker/staff provider and for the evidence requirements (2.5F) |
| R3 | Append-only history is enforced only by code; a database account with UPDATE/DELETE could rewrite audit rows | Medium | Engineering + infrastructure | A separate application role without UPDATE/DELETE on history tables, or triggers; backups with point-in-time restore |
| R4 | `/health` always answers 200 (database state only in the body): a readiness probe would route traffic to an instance without a database | Medium | Engineering | Add a readiness endpoint that fails without the database; keep `/health` as liveness |
| R5 | Integration is fixture-based: client ↔ backend mismatches in behavior (not shape) would not be caught | Medium | Engineering | A staging smoke suite: apps against a deployed backend with real Firebase/Entra test identities |
| R6 | Incidents can be reported on any job still assigned to the worker (including completed jobs): the reporting window was never decided | Low–Medium | Business decision | Decide the window (as for scope changes) |
| R7 | Management Jobs / Offers / Dispatch pages have no UI role gate: a Quality Reviewer sees a generic 403 error | Low (UX) | Engineering | Role gate like Quality / Incidents / Scope Changes |
| R8 | Incident notes with identical timestamps are ordered by random id (cosmetic) | Low | Engineering | Order by the note's event id |
| R9 | No CI: every result here comes from one developer machine; long suites were affected by machine sleep (one transient PostgreSQL connection timeout in Phase 2.8D, not reproducible) | Medium | Infrastructure | CI with the disposable-PostgreSQL job and the client suites |

## 6. Production blockers (prioritized, with dependencies)

### 6.1 Business decisions (owner)

| # | Decision | Blocks | Depends on |
| --- | --- | --- | --- |
| B1 | Evidence enforcement go-live: approve turning on `EVIDENCE_STORAGE_REQUIRED` | R1; customer launch | E1, I1 |
| B2 | Incident I-5 (resolve/cancel statuses), I-2/I-3 (Safety role, alert channel, deadlines), I-7 (evidence), the reporting window (R6), and the **real Operations contact number** | Closing incidents; real alerting | — |
| B3 | Scope-change follow-ups (customer approval, any job effect, withdrawal, notes/evidence) | Beyond the MVP | Pricing (B5) for any price effect |
| B4 | U5: issue close without re-clean; follow-up withdrawal | Enabling re-clean in production | E1 |
| B5 | Earnings (A/U8, the 11 questions in Phase 2.8A) and customer pricing | Earnings ledger; any charge | — |
| B6 | Evidence deletion (G) and raw soft-delete retention (H) | Retention workflow | I1 |
| B7 | Maintenance cadence, alert destination, integrity coverage (J) | Scheduling cleanup / integrity jobs | I1, I4 |
| B8 | Launcher names (K); whether profile builds count as release (I) | Store submission | — |

### 6.2 Engineering tasks

| # | Task | Depends on |
| --- | --- | --- |
| E1 | Phase 2.5F: production startup refusal unless real storage, a real verifier and `EVIDENCE_STORAGE_REQUIRED` are in place; refuse unset worker/staff auth providers (R2) | I1, B1 |
| E2 | Readiness endpoint (R4) | — |
| E3 | Database-level protection of history tables (R3) | I2 |
| E4 | Staging smoke suite across apps (R5) | I2, I3, I5 |
| E5 | UI role gates on the remaining Operations pages (R7); note ordering (R8) | — |
| E6 | CI pipelines for all four repositories (R9) | Remotes / CI provider |
| E7 | Features after decisions: incident resolution and alerting (B2), earnings ledger (B5), U5 routes (B4), retention deletion (B6) | Each decision |

### 6.3 Infrastructure and provider tasks (each needs owner approval; they incur cost)

| # | Task | Depends on |
| --- | --- | --- |
| I1 | Azure Storage (non-production first): account, containers, lifecycle backstop, managed identity, diagnostics; run `tests/test_azure_evidence_live.py` and `ops azure-smoke` | Approval |
| I2 | PostgreSQL Flexible Server (TLS, backups / PITR, restricted network), `alembic upgrade head` as a one-off job; Container Registry; Container Apps for the API and Management App; Key Vault for secrets | Approval |
| I3 | Firebase projects (customer and worker apps): Android/iOS registrations, SHA fingerprints, test phone numbers; link real workers | Bundle ids (done), signing keys (I6) |
| I4 | Microsoft Entra: API app registration and scope, SPA registration, staff records and role grants (`python -m app.staff.cli`) | Tenant access |
| I5 | Monitoring and alerting (Log Analytics, alerts on maintenance exit codes, 5xx, auth failures), backup and recovery drills, deployment verification checklist | I2, B7 |
| I6 | Android upload keystore (`android/key.properties`), iOS team and provisioning, Play / App Store accounts | Owner credentials |
| I7 | Physical-device runs: camera, uploads, GPS arrival, permissions, restart recovery (`phase2_5e_device_test_checklist.md`, rows 1–26) | I3, I6, a staging backend (I2) |
| I8 | Schedule `cleanup-raw` / `integrity-check --resume` as Container Apps Jobs | I1, I2, B7 |

### 6.4 Order of work (critical path)

1. B1 → I1 → E1. Real evidence is mandatory before any real job.
2. I2 + I4 + I3 → deploy to staging → E4 smoke → I7 device runs.
3. B2 (incidents) in parallel, with at least the Operations contact number
   configured before field use.
4. I5 / I8 monitoring and maintenance before production traffic.
5. B5, B4, B6, B3 as the business is ready; each unlocks its feature work.

## 7. Recommended next phase

**Phase 2.9 — Production hardening without new business rules:**
- E1: the 2.5F startup refusal, built and tested locally with the flag
  still default-off;
- E2: readiness endpoint;
- E3: database role / trigger design (migration plus documentation);
- E5: UI role gates and note ordering;
- E6: CI pipeline definitions (not executed in the cloud);
- a staging deployment runbook.

In parallel, the owner decides B1 and B2 and approves I1/I2 so that staging
can begin.

## 8. What was not tested

- **Providers:** no real Firebase (customer or worker), Microsoft Entra,
  Azure Storage, Azure Container Apps or Azure PostgreSQL. All were fakes,
  in-memory doubles or skipped (the 10 live Azure tests).
- **Devices:** no phone or tablet. Camera, GPS, permissions, uploads on
  mobile networks and app restarts were tested only with fakes. One Android
  release APK was built (demo build, debug-signed) in Phase 2.7; it was not
  installed or run.
- **Cross-process integration:** no client app against a running backend;
  integration is fixture contracts plus in-process backend E2E tests.
- **Load and performance:** none.
- **Real messaging:** none exists (no SMS, email or push).
- **Security:** no penetration test or dependency vulnerability scan.
- **Operations:** backup and restore, migrations on a production-sized
  database, multi-instance deployment.
