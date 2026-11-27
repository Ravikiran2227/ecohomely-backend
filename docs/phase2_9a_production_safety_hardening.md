# Phase 2.9A — Production safety hardening

This phase closes Phase 2.8E risks R1, R2, R3, R4, R7 and R8, and adds CI
definitions and a staging runbook.

- **Local only.** Nothing was committed, staged, pushed or deployed. No cloud
  resource was created. Only the disposable PostgreSQL on port 55432 was used.
- **Not production-ready.** Real-provider verification is still missing; see
  §9 and §10.

## 0. Starting point

| Repo | Branch | HEAD | Working tree before → after (M / ?? / D) |
| --- | --- | --- | --- |
| Backend | main | `b369f1b` | 41 / 244 / 0 → 45 / 250 / 0 |
| Customer App | main | `8269740` | 27 / 98 / 0 → 27 / 99 / 0 |
| Worker App | main | `bf90711` | 53 / 120 / 1 → 53 / 121 / 1 |
| Management App | master | `72ee887` | 39 / 67 / 0 → 43 / 70 / 0 |

- All earlier uncommitted work was kept. Nothing is staged.
- HEADs are unchanged, and the Worker App's single deletion (the moved
  `MainActivity.kt`) is untouched.

## 1. R1 closed — placeholder evidence can no longer reach a production pass

**Before:**
- With `EVIDENCE_STORAGE_REQUIRED` off (the default), production accepted
  legacy `reference` evidence such as `mock://…`.
- A first-visit job could pass quality review without verified photos.
- Production only logged a warning.

**Now (production, `APP_ENV=production`):**

| Layer | Behaviour |
| --- | --- |
| Settings (`app/core/config.py`, `_production_is_complete`) | Startup refuses unless `EVIDENCE_STORAGE_PROVIDER` is a real provider (`azure_blob`) **and** `EVIDENCE_STORAGE_REQUIRED=true`. The message says why: "placeholder evidence is never accepted there" |
| `create_app` (`app/main.py`) | The Phase 2.5B readiness report (`production_evidence_readiness`) is now a **refusal**, not a warning: no real storage, no verifier of real evidence, or the setting off → `RuntimeError` "Production requires enforced real evidence; refusing to start: …". This also catches a configuration that bypassed `Settings` |
| Requests (`app/reclean/dependencies.py`) | `evidence_required_for_all_jobs` is always true in production (defence in depth), so: |
| — evidence submission | every item must be a server-verified upload; a `reference` (e.g. `mock://x`) is 422 `placeholder_evidence_not_accepted`, nothing written |
| — quality pass | every job (not only re-cleans) needs verifiable evidence: the verifier re-reads each stored photo; `mock://` never verifies (unchanged, `app/reclean/evidence.py`); storage down → 503, nothing written |

Unchanged:
- Development and test keep their placeholder and mock flows;
  `EVIDENCE_STORAGE_REQUIRED` still defaults to **false**.
- **The flag was not enabled anywhere.**
- `RE_CLEAN_WORKFLOW_ENABLED` stays off.
- The Worker App already submits only `upload_id` items when it talks to a
  backend. Its `mock://` path exists only behind its explicit dev flag
  (`evidence_submission_source.dart`).

**Configuration consequence (for the owner):**
- No `APP_ENV=production` deployment, staging included, can start until real
  evidence storage is provisioned and verified, and `EVIDENCE_STORAGE_REQUIRED=true`
  is approved.
- This is exactly what the requirement asks for: production must not start
  with a configuration that silently permits placeholders.
- It turns the standing rule ("keep `EVIDENCE_STORAGE_REQUIRED` disabled
  until an approved configuration and real-provider verification") into a
  launch gate. The setting is approved and enabled together with the §5
  verification in `docs/staging_runbook.md`, never to make a check pass.
- `docs/phase2_5e_azure_device_validation.md` listed `=false` for staging.
  That line is now marked superseded.

## 2. R2 closed — production startup guards

| Condition (`APP_ENV=production`) | Settings | `create_app` |
| --- | --- | --- |
| `WORKER_AUTH_PROVIDER` ≠ `firebase` (the default is `dev`, previously worker routes 503) | `ValueError` "WORKER_AUTH_PROVIDER must be firebase …" | `RuntimeError` "A worker identity provider … is required" |
| `STAFF_AUTH_PROVIDER` ≠ `entra` (the default is `none`, previously no Operations/Quality routes) | "STAFF_AUTH_PROVIDER must be entra …" | "A staff identity verifier … is required" |
| Selected provider without identifiers, dev auth, emulator, dev providers injected, non-Firebase customer provider | unchanged refusals | unchanged |

- Checked in the last validator, so an earlier, more specific refusal (TLS,
  dev auth, customer provider) is still reported first.
- Messages never echo values (`hide_input_in_errors`). Checked by hand with a
  fake password in `DATABASE_URL`: it never appeared.
- Local/test: unchanged. `dev` and `none` remain the defaults outside
  production.

## 3. R4 closed — readiness separate from liveness

| Endpoint | Purpose | Answer |
| --- | --- | --- |
| `GET /health` | **Liveness**: is the process alive? | Always 200 while it runs; `database` reported in the body (unchanged) |
| `GET /ready` (new, `app/api/health.py`) | **Readiness**: can this replica serve traffic? | 200 `{"status":"ready","checks":{…}}` only if every check is `ok`; otherwise **503** `not_ready` |

Checks:
- `database` (`ok` / `unavailable`).
- `schema`: `ok` when `alembic_version` equals the migration head shipped with
  the code; `not_migrated` otherwise; `unknown` if the database is down or the
  migrations can't be read.
- In production only: `worker_auth`, `staff_auth`, `evidence_storage` (real
  storage + real verifier) and `evidence_required` (`ok` / `missing`).

What it never reveals:
- It is unauthenticated, like `/health`.
- It returns check names and words only: never a URL, host, password,
  revision id or setting value (tested, including an unreachable PostgreSQL
  URL with a password).

Probe guidance:
- Liveness → `/health`; readiness and startup → `/ready`.
- Documented in the `Dockerfile` comment, `README.md` and the runbook. The
  Docker `HEALTHCHECK` stays on `/health`.

## 4. R3 closed — append-only audit tables enforced by the database

Migration `0023_append_only_audit` (`alembic/versions/0023_append_only_audit_tables.py`):

| Table | Refused |
| --- | --- |
| `job_events`, `evidence_access_log`, `incident_notes`, `incident_events`, `scope_change_events` | UPDATE and DELETE of any row (both dialects); TRUNCATE (PostgreSQL) |

- **PostgreSQL:** one function `ecohomely_refuse_audit_change()` raises
  `restrict_violation`. Row-level `BEFORE UPDATE OR DELETE` triggers plus a
  statement-level `BEFORE TRUNCATE` trigger cover each table.
- **SQLite:** `BEFORE UPDATE` / `BEFORE DELETE` triggers with
  `RAISE(ABORT, …)`.
- **Errors:** both surface as `IntegrityError`, and the whole transaction
  rolls back.
- **Not blocked:**
  - INSERT;
  - dropping tables (earlier revisions' downgrades);
  - this revision's downgrade, which drops exactly the triggers and the
    function, with no data change.
- **Retention:** no retention or deletion of these rows is approved or
  implemented, so no legitimate path is blocked. A future approved retention
  job needs its own reviewed migration (stated in the migration).
- **Scope:** tables created by `Base.metadata.create_all` (unit tests)
  carry no triggers. Production schemas come from Alembic, and the coverage
  below runs on migrated databases.

Tests (`tests/test_append_only_audit.py`), SQLite **and** the disposable
PostgreSQL:
- UPDATE (even a no-op rewrite), DELETE and TRUNCATE (PG) are refused on each
  table, through raw SQL and through the ORM, and nothing changes;
- downgrade → upgrade removes and restores the protection, with the tables
  unchanged;
- the full recorded contract scenario runs unchanged on a database carrying
  the triggers, and every audit table is written by it. The scenario covers
  bookings, dispatch, the lifecycle, evidence uploads and signed reads,
  incidents (notes, acknowledgement), scope changes (decisions) and quality
  reviews.

## 5. R7 and R8 closed — Management role gates; incident note order

- **R7:** the remaining Operations pages get a UI role gate, as Incidents and
  Scope Changes already had:
  - Jobs, Job detail, Offers, Offer detail and the Dispatch Queue;
  - `app/session/RoleGate.tsx`, shared; the scope-change gate now uses it.
  - A signed-in Quality Reviewer sees which role the page needs, and nothing
    is requested.
  - This mirrors the backend: every read behind these pages already requires
    the Operations grant (`OperationsActor`).
  - New `tests/operations-role-gates.test.tsx` (10 tests): each page as a
    Quality Reviewer shows the message and makes zero requests; as Operations
    it loads.
  - `tests/re-clean.test.tsx` "not offered to a Quality Reviewer" now expects
    the page's role message. Its assertions (no Re-clean section, no POST)
    are kept, and it adds: no request at all.
- **R8:** incident notes are ordered by `created_at`, then their `note_added`
  event's autoincrement id (insertion order), then id. Previously the
  tie-breaker was the random note id. No schema change; every note has a
  `note_added` event.
  - New `test_notes_written_at_the_same_instant_keep_the_order_they_were_written_in`:
    eight notes at one fixed instant, alternating worker and Operations,
    checked in both views.
  - It was confirmed to **fail** with the old ordering (SQLite and
    PostgreSQL) and pass with the new one.

## 6. CI and staging artifacts (definitions only — never run)

| File | Jobs |
| --- | --- |
| `ecohomely_backend/.github/workflows/ci.yml` | `test`: Python 3.12, `pip install -r requirements-dev.txt`, offline migration render (`alembic upgrade head --sql`), full pytest with a throwaway `postgres:16` service bound to `127.0.0.1:55432/ecohomely_e2e` (accepted by `tests/disposable_db.py`); `image`: `docker build` (not pushed) |
| `ecohomely_worker/.github/workflows/ci.yml` | `flutter pub get --enforce-lockfile`, `flutter analyze`, `flutter test` (Flutter 3.41.5) |
| `ecohomely_customer/.github/workflows/ci.yml` | same as the Worker App |
| `ecohomely-admin/.github/workflows/ci.yml` | `npm ci`, typecheck, tests, build, `prettier --check app tests` |

- All four: `permissions: contents: read`, no `secrets.*`, no deploy or
  publish step, no external service. They parse as YAML (checked locally).
- `docs/staging_runbook.md` covers:
  - infrastructure prerequisites;
  - the exact backend configuration, plus what must never be set and what
    refuses to start;
  - Firebase/Entra/staff/worker identity setup;
  - migrations (backup, offline review, migrate before traffic, the 0023
    triggers);
  - evidence-storage verification before enabling the flag;
  - deployment order with 15 smoke tests;
  - rollback (app, config, schema, data, objects);
  - monitoring and alerts;
  - the feature-flag policy.

## 7. Files changed in this phase

**Backend**
- App:
  - `app/core/config.py` (`_production_is_complete`, comments);
  - `app/main.py` (worker/staff refusals, evidence refusal, `schema_heads`);
  - `app/api/health.py` (`/ready`);
  - `app/reclean/dependencies.py`;
  - `app/incidents/service.py` (`notes_for`).
- Migration: `alembic/versions/0023_append_only_audit_tables.py` (new).
- New tests: `tests/test_append_only_audit.py`, `tests/test_readiness.py`.
- Updated test support:
  - `tests/conftest.py` (`PRODUCTION_SETTINGS`, `production_settings`);
  - `tests/production_auth.py` (`create_production_app`, `upload_evidence`).
- Updated tests (§8 explains why):
  - `test_config.py`, `test_cors.py`, `test_database.py`;
  - `test_customer_auth_mode_boundary.py`, `test_customer_session_bootstrap.py`,
    `test_customer_session_postgres.py`, `test_customer_session_race.py`;
  - `test_evidence_access_production.py`, `test_evidence_azure_blob.py`,
    `test_evidence_production_guard.py`;
  - `test_financial_boundaries.py`, `test_incident_scope_boundaries.py`,
    `test_health_and_routing.py`;
  - `test_incidents.py`, `test_scope_changes.py`;
  - `test_production_authorization.py`, `test_re_clean_production.py`;
  - `test_e2e_re_clean_production.py`, `test_e2e_production_auth.py`,
    `test_quality_review_access.py`;
  - `test_seed.py`, `contract/scenario.py`.
- Other:
  - `Dockerfile` (probe comment), `README.md`, `.github/workflows/ci.yml` (new);
  - `docs/staging_runbook.md` (new), this document (new);
  - one-line status notes in `docs/phase2_5b_evidence_core.md`,
    `docs/phase2_5e_azure_device_validation.md` and
    `docs/platform_readiness_and_open_decisions.md`.

**Management App:**
- `app/session/RoleGate.tsx` (new), `app/scopeChanges/RoleGate.tsx`;
- `app/routes/jobs.tsx`, `job-detail.tsx`, `offers.tsx`, `offer-detail.tsx`,
  `dispatch-queue.tsx`;
- `tests/operations-role-gates.test.tsx` (new), `tests/re-clean.test.tsx`;
- `.github/workflows/ci.yml` (new).

**Worker App / Customer App:** `.github/workflows/ci.yml` (new) only.

**Contract fixtures:** unchanged; the client copies are verified identical.

## 8. Test changes — none weakened

The new guards made production test apps need a complete production
configuration. Tests now build them through `create_production_app` /
`production_settings`, which inject fake identity providers, the real Entra
verifier with local keys, and the in-memory storage double flagged real.

Where a test's meaning depended on the old behaviour:

| Test | Was | Now |
| --- | --- | --- |
| `test_e2e_production_auth` lifecycle | submitted `mock://` evidence in production and **passed** quality review (the R1 gap itself) | asserts the `mock://` submission is **422** `placeholder_evidence_not_accepted` with nothing written, then uploads real JPEGs through the Worker API and passes with the re-reading verifier |
| `test_quality_review_access` | `mock://` evidence; packet asserted the `mock://` references | uploads real photos; the packet's references are the uploads (`evidence:<id>`) and no `mock://` appears |
| `test_e2e_re_clean_production` | `mock://` / `store://` references and a TEST verifier stand-in | real uploads and the app's own `PersistedEvidenceVerifier` (the stand-in is kept for the unit check it still serves) |
| `test_evidence_production_guard`: "production starts today but reports …" | asserted a warning and a successful start | `test_production_settings_refuse_anything_but_enforced_real_evidence` + `test_production_refuses_to_start_without_enforced_real_evidence` (3 cases, also with validation bypassed) |
| `test_production_authorization`: "production without staff auth has no staff routes" | production started without staff routes | `…_refuses_to_start` (Settings and `create_app`), plus a new worker-provider equivalent |
| `test_re_clean_production`: no-verifier case (`None`) | refused for the re-clean reason | `NoEvidenceStore` still refused for the re-clean reason; with no storage at all, production now refuses earlier (asserted) |
| `test_customer_auth_mode_boundary`: "misconfigured production refuses" | partial base config | complete base, so each case still fails **only** because of its own override |
| `test_evidence_azure_blob` settings | production + Azure accepted with the flag off | accepted only with the flag on; off is refused (asserted) |
| `test_health_and_routing` exposed endpoints | `/health` only | `/health` + `/ready` |
| `test_database` linear head | `0022_scope_changes` | `0023_append_only_audit` |
| `test_seed` production refusal | partial production env | complete env; asserts the seed's own message |

## 9. Verification (final runs, this machine, 2026-10-16)

| Repo | Command | Result |
| --- | --- | --- |
| Backend | `ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e ECOHOMELY_CONTRACT_CLIENTS=C:\Users\sathi\OneDrive\Desktop .venv/Scripts/python -m pytest -q -p no:cacheprovider -rs` | **2528 passed, 0 failed, 12 skipped** (68 min; 2508 → 2528: +20 new tests) |
| Worker App | `flutter analyze` / `flutter test` | No issues found / **1036 passed** |
| Customer App | `flutter analyze` / `flutter test` | No issues found / **329 passed** |
| Management | `npm run typecheck` / `npx vitest run` / `npm run build` | exit 0 / **558 passed (26 files)** / exit 0 |
| Management | `npx prettier --check app tests` / `npx prettier --check .` | clean / the same 11 pre-existing files as in 2.8E (docs, `.prettierrc`, `tsconfig.json`, `react-router.config.ts`); nothing new |
| Backend | route sweep probe (2.8E `probe_routes.py`, updated to the complete production config) | 100 paths (99 + `/ready`), 813 requests, unauthenticated → 401 except `/health` 200 and `/ready` 503 (unmigrated throwaway DB), no `/dev/` route, **0 anomalies** |
| Backend | `alembic upgrade head --sql` (offline) | renders; 10 `CREATE TRIGGER` for PostgreSQL |
| Backend | production start with incomplete env (manual) | refused with the §2 messages; the fake password never appears |

Skips (backend):
- 10 live Azure tests (`ECOHOMELY_AZURE_IT` not set: no Azure resources);
- 2 dialect-specific row-lock tests (by design, one per dialect).

The first full run had 1 failure, `test_seed_refuses_production`: its
environment lacked the now-required production settings. It was fixed (§8)
and re-run in the final suite.

## 10. Remaining blockers and what was not tested

**Remaining blockers** (owner decisions, infrastructure):
- **B1 / I1:**
  - provision real evidence storage;
  - run the live Azure test and the Managed Identity check;
  - approve `EVIDENCE_STORAGE_REQUIRED=true`.
  
  Until then no production or staging deployment can start (§1). This is
  intended.
- Real Firebase projects and Entra registrations for staging and production;
  staff grants; worker linking.
- **Incidents:**
  - I-5 (statuses beyond acknowledged), I-2, I-3, I-7;
  - the reporting window (R6: reports are still accepted on any assigned job,
    including completed ones);
  - the real Operations contact number.
- Scope-change follow-ups, U5, earnings (A / U8), evidence retention (G/H),
  maintenance scheduling (J), launcher names (K), profile builds.
- The CI workflows must be enabled on a CI service and pass there, plus
  branch protection.
- A retention policy for the audit tables: none is approved. Any future
  deletion needs its own migration.

**Not tested:**
- No real Azure, Firebase, Entra, device or store testing: all identity and
  storage in tests are fakes or doubles.
- The CI workflows were not executed on any CI service; only parsed.
- The staging runbook was not executed.
- The Docker image was not built in this phase.
- No load or performance testing, and no backup-restore drill.
- `/ready` under a real Container Apps probe.
- R5 (clients against a running backend) is still covered only by the
  recorded contract fixtures.

**Not production-ready.**
