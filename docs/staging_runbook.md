# Staging runbook (Phase 2.9A)

How a staging environment for ECOHOMELY would be stood up, verified, rolled
back and watched.

> **Status: NOT EXECUTED.** Nothing in this runbook has been run. No Azure,
> Firebase or Entra resource exists for it. Creating them incurs charges and
> needs the project owner's approval. This is not a production-readiness
> statement: see §10 and `docs/phase2_9a_production_safety_hardening.md`.

Staging runs the production rules (`APP_ENV=production`) against its own
resources: its own database, Firebase project, Entra registrations and
storage account. It never shares any of them with production, and never with
the shared development database.

## 1. Infrastructure prerequisites

| # | Resource | Notes |
| --- | --- | --- |
| 1 | Non-production Azure subscription and resource group | e.g. `rg-ecohomely-staging`; owner approval and a budget alert first |
| 2 | Azure Database for PostgreSQL (Flexible Server) | Its own server/database. TLS required (`sslmode=require` or `verify-full`; startup refuses otherwise). Point-in-time restore enabled. Network restricted to the app tier |
| 3 | Container registry | Holds the image built from `Dockerfile` (CI builds it but never pushes: `.github/workflows/ci.yml`) |
| 4 | Azure Container Apps environment | One **app**: the API, ingress HTTPS only. **Jobs**: migrations (manual) plus `cleanup-raw` (hourly) and `integrity-check` (daily), per `docs/phase2_7_maintenance_operations.md` |
| 5 | User-assigned managed identity | Attached to the app and the jobs. Storage Blob Data Contributor on the evidence containers, Storage Blob Delegator on the account. No keys, SAS tokens or connection strings, ever |
| 6 | Evidence storage account | `deploy/azure/provision_evidence_staging.sh` (dry run by default; `--apply` only with approval) creates it with shared-key access disabled, private containers, soft delete, the lifecycle backstop and diagnostics |
| 7 | Key Vault | The only secret is `DATABASE_URL` (it carries the database password); reference it from the Container App. Everything else is a public identifier |
| 8 | Log Analytics workspace | App logs, job logs, storage diagnostic logs |
| 9 | Firebase project (staging) | Phone sign-in for customers and workers; app registrations per `docs/phase2_3a_real_sign_in_setup.md` Part 1 |
| 10 | Microsoft Entra app registrations (staging) | API + SPA, per `docs/phase2_3a_real_sign_in_setup.md` Part 2 |

## 2. Backend configuration

```
APP_ENV=production
DATABASE_URL=<Key Vault reference: postgresql+psycopg://USER:PASSWORD@<server>.postgres.database.azure.com:5432/ecohomely?sslmode=require>
LOG_LEVEL=INFO
CORS_ALLOWED_ORIGINS=https://<staging Management App origin>
CUSTOMER_AUTH_PROVIDER=firebase
FIREBASE_PROJECT_ID=<staging Firebase project>
WORKER_AUTH_PROVIDER=firebase                 # Phase 2.9A: required in production
WORKER_FIREBASE_PROJECT_ID=<staging Firebase project>
STAFF_AUTH_PROVIDER=entra                     # Phase 2.9A: required in production
ENTRA_TENANT_ID=<tenant id>
ENTRA_API_AUDIENCE=<the API registration's Application (client) id — the GUID in the token's aud>
ENTRA_REQUIRED_SCOPE=<bare scope name, e.g. access_as_user>
EVIDENCE_STORAGE_PROVIDER=azure_blob          # Phase 2.9A: required in production
EVIDENCE_AZURE_ACCOUNT_URL=https://<account>.blob.core.windows.net
EVIDENCE_AZURE_CONTAINER=evidence
EVIDENCE_AZURE_CREDENTIAL=managed_identity
EVIDENCE_AZURE_MANAGED_IDENTITY_CLIENT_ID=<client id of the user-assigned identity>
EVIDENCE_STORAGE_REQUIRED=true                # Phase 2.9A: required in production — see §5 and §9 first
RE_CLEAN_WORKFLOW_ENABLED=false
BATHROOM_CLEANING_CUSTOMER_ENABLED=false
INCIDENT_OPERATIONS_CONTACT_PHONE=            # empty until the owner provides the real number
```

**Must never be set:**
- `ENABLE_DEV_AUTH`;
- `FIREBASE_AUTH_EMULATOR_HOST`;
- `AZURE_STORAGE_CONNECTION_STRING`, `AZURE_STORAGE_KEY`,
  `AZURE_STORAGE_ACCOUNT_KEY`, `AZURE_STORAGE_SAS_TOKEN`;
- `AZURE_CLIENT_SECRET`, `AZURE_CLIENT_CERTIFICATE_PATH`.

**The API refuses to start** with a clear error (and no echoed values) when:
- a provider is `dev`, `none` or missing its identifiers;
- dev auth or the emulator is configured;
- the database is remote without TLS;
- `http://` CORS origins are configured;
- the storage is not real, or `EVIDENCE_STORAGE_REQUIRED` is off;
- an account key or SAS variable is present.

A failed start is the intended outcome of a wrong configuration. Fix the
setting; never work around the check.

Client builds for staging:
- **Worker and Customer apps:** release builds with the staging backend URL
  and Firebase dart-defines, and without `ECOHOMELY_DEMO_BUILD`. Signing
  material stays outside source control (`key.properties`).
- **Management App:** the staging API base URL plus the Entra SPA client id,
  tenant and API scope.

## 3. Identity setup

1. **Firebase:** enable Phone sign-in. Register the Worker and Customer app
   ids with their SHA fingerprints and restrict the API keys
   (`docs/phase2_3a_real_sign_in_setup.md` §1–§9).
2. **Entra:** the API registration exposes the scope; the SPA registration
   requests it. The values must agree (`phase2_3a` "Values that must agree").
3. **Staff grants** (one-off job or an operator shell with the staging
   `DATABASE_URL`):
   ```
   python -m app.staff.cli grant --tenant <tid> --object-id <oid> --name "<name>" --role operations --by "<admin>"
   python -m app.staff.cli grant --tenant <tid> --object-id <oid> --name "<name>" --role quality_reviewer --by "<admin>"
   python -m app.staff.cli list
   ```
4. **Workers:** an Operations user links each worker to their Firebase UID
   (`PUT /api/v1/operations/workers/{worker_id}/identity`). An unlinked
   sign-in gets 403 `worker_not_linked`.

## 4. Database migrations

1. Take an on-demand backup (or note the point-in-time restore timestamp).
2. Review the DDL offline: `alembic upgrade head --sql` (no connection).
3. Run the migration job with the new image: `alembic upgrade head`. Always
   do this **before** the new API revision takes traffic. `/ready` stays 503
   (`schema: not_migrated`) until it has run.
4. Phase 2.9A's `0023_append_only_audit` adds triggers that refuse
   UPDATE / DELETE (and TRUNCATE) on `job_events`, `evidence_access_log`,
   `incident_notes`, `incident_events` and `scope_change_events`. Any manual
   "fix" of audit rows will fail; that is intended.
5. Downgrades are guarded: several refuse while data exists, and offline
   downgrades are refused. Prefer a forward fix (§7).

## 5. Evidence-storage verification (before `EVIDENCE_STORAGE_REQUIRED=true`)

In this order; stop at the first failure.

1. Provision (§1.6). Confirm shared-key access is disabled and the containers
   are private.
2. Live adapter test from a developer machine against the dedicated test
   container, never `evidence`. See `docs/phase2_5e_azure_device_validation.md`
   §4.2:
   ```
   ECOHOMELY_AZURE_IT=1 ECOHOMELY_AZURE_IT_ACCOUNT_URL=https://<account>.blob.core.windows.net \
   ECOHOMELY_AZURE_IT_CONTAINER=evidence-it ECOHOMELY_AZURE_IT_CREDENTIAL=azure_cli \
   python -m pytest tests/test_azure_evidence_live.py -v
   ```
3. Managed Identity check inside Azure (`phase2_5e` §4.3):
   `python -m app.evidence.ops azure-smoke`. **Correction (Phase 2.9B):**
   - every process that loads `Settings` with `APP_ENV=production` needs the
     complete production configuration, including
     `EVIDENCE_STORAGE_REQUIRED=true`. That covers the API, `alembic`, and
     `app.staff.cli` and `app.evidence.ops`;
   - so before the approval in step 5, run this check as a one-off
     verification job with `APP_ENV=test`, the storage settings and the
     managed identity. Give it no real `DATABASE_URL`: `azure-smoke` does not
     use the database, and the variable only needs a placeholder value.
   - See `docs/phase2_9b_staging_assessment.md` §6.
4. Storage diagnostic logs: delegation-SAS operations only, no `AccountKey`
   authentication entries.
5. **Owner approval recorded.** Only then deploy with
   `EVIDENCE_STORAGE_REQUIRED=true`. In production the API will not start
   without it.
6. After deployment:
   - `/ready` shows `evidence_storage: ok` and `evidence_required: ok`;
   - run the evidence smoke test (§6);
   - run `python -m app.evidence.ops integrity-check --limit 100` once (exit
     0, no mismatches).

## 6. Deployment order and smoke tests

**Release gate (Phase 2.10), before building a release image.** Run the full
backend suite with the cross-repository contract check made mandatory, from
the backend repository with all three client repositories checked out side by
side and the disposable PostgreSQL running:

```
ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1 \
ECOHOMELY_CONTRACT_CLIENTS=<directory holding the client repositories> \
ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e \
python -m pytest -q -p no:cacheprovider -rs
```

With `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`, a missing clients directory or
client repository fails the run instead of skipping
(`tests/contract/test_api_contract_fixtures.py`). Ordinary CI does not run
this check (it has no access to the client repositories), so it stays a
required manual gate until CI is given read access (owner decision).

Order (after §5 steps 1–5; the migration job and the API both run with
`APP_ENV=production`, so both need the complete configuration of §2):
1. Build the image (CI).
2. Push it to the registry.
3. Run the migration job (§4).
4. Deploy the API revision.
5. Wait for `/ready` = 200.
6. Shift traffic.
7. Enable the maintenance jobs.

Smoke tests (expected results; record each):

| # | Check | Expected |
| --- | --- | --- |
| 1 | `GET /health` | 200 `{"status":"ok","database":"ok"}` |
| 2 | `GET /ready` | 200, every check `ok` (`database`, `schema`, `worker_auth`, `staff_auth`, `evidence_storage`, `evidence_required`) |
| 3 | Any `/api/v1/...` route without a token | 401 (the Phase 2.8E route sweep, `probe_routes.py`, is the full version) |
| 4 | `GET /api/v1/dev/operations/jobs` with any token | 404 (no dev routes in production) |
| 5 | Management sign-in (Entra) → `GET /api/v1/staff/me` | 200 with the granted roles only |
| 6 | Quality Reviewer opens an Operations page | Role message; the backend answers 403 to its reads |
| 7 | Worker phone sign-in → `GET /api/v1/worker/me` | 200 when linked; 403 `worker_not_linked` otherwise |
| 8 | Customer phone sign-in → session → booking | 201 |
| 9 | Operations: territory → validate → explicit dispatch; the worker accepts | 200s; history in `/operations/jobs/{id}/events` |
| 10 | Evidence: upload intent → PUT → complete | Upload `verified`; the raw object later cleaned by `cleanup-raw` |
| 11 | Evidence submission with a `reference` (e.g. `mock://x`) | **422** `placeholder_evidence_not_accepted`, nothing written |
| 12 | Evidence submission with uploads → customer confirms → Quality pass | 200; the pass re-reads the photos (503 if storage is unreachable, nothing written) |
| 13 | Signed read of a photo (Operations / Quality) | Short-lived URL; audited in `evidence_access_log` |
| 14 | Incident report → note → acknowledge | 201 / 201 / 200; the worker sees no internal note |
| 15 | Scope-change request → decision | 201 / 200; the second decision gets 409 `already_decided` |

Use test accounts and test jobs only. Delete nothing afterwards: the audit
tables cannot be changed (§4.4). Mark test data by name.

## 7. Rollback

- **App:**
  - Reactivate the previous Container Apps revision and shift traffic back.
  - Safe while the schema is backward-compatible: every migration so far is
    additive except the guarded downgrades.
- **Configuration:**
  - Revert the changed setting and restart.
  - Production rules still apply: a rollback cannot turn off
    `EVIDENCE_STORAGE_REQUIRED` or switch to dev providers. Those starts are
    refused.
- **Schema:**
  - Prefer a forward fix.
  - `alembic downgrade` only to the previous revision, online, after a
    backup. The guards refuse when data would be lost.
  - `0023` downgrade only drops the triggers: no data change, but the audit
    tables lose their database protection until re-upgraded.
- **Data:**
  - Point-in-time restore to a NEW server, then repoint `DATABASE_URL`.
  - Never restore over the live server.
- **Evidence objects:**
  - Never deleted by rollback. Soft delete plus the lifecycle backstop are
    the safety net.

## 8. Monitoring

| Signal | Source | Alert |
| --- | --- | --- |
| Liveness | Platform probe on `GET /health` | Restart after repeated failures (process hung) |
| Readiness | Platform readiness/startup probe on `GET /ready` | Take the replica out of rotation on 503; alert if no ready replica for 5 min |
| 5xx / `unavailable` (503) rate | App logs / ingress metrics | Above baseline for 5 min |
| Auth failures | 401/403 counts by route | Sudden spike (misconfigured audience or project id, or an attack) |
| `cleanup-raw` job | Exit code (`app/evidence/ops.py`: 0 done, 1 problems to look at, 2 not confirmed — `--confirm` missing, 3 another run holds the lease); work cut off by `--max-minutes` is exit 0 with `more_due: true` | Any exit ≠ 0 except 3; repeated 3s (a stuck lease) |
| `integrity-check` job | Exit code and mismatched ids | Exit 1 or any mismatch |
| Storage | Diagnostic logs | Any `AccountKey` / non-OAuth access; 403 bursts |
| Database | Server metrics | Connections, storage, failed connections; TLS-only enforced |
| Startup refusals | App logs | Any — a revision refusing to start is a configuration error |

Logs never contain tokens, connection-string passwords, SAS tokens or signed
URLs (`hide_input_in_errors`, adapter redaction). Treat any sighting as an
incident.

## 9. Feature-flag policy

| Flag | Default | Staging / production | Rule |
| --- | --- | --- | --- |
| `ENABLE_DEV_AUTH` | false | **never** (refused) | Development only |
| `EVIDENCE_STORAGE_REQUIRED` | false | **true required** (Phase 2.9A; the API refuses to start otherwise) | Setting it in any environment needs the owner's approval **and** the §5 verification. Until both exist, no `APP_ENV=production` deployment can start |
| `RE_CLEAN_WORKFLOW_ENABLED` | false | false | Stays off until the owner approves it with verified real evidence (startup refuses it without a real verifier) |
| `BATHROOM_CLEANING_CUSTOMER_ENABLED` | false | false | Off until its operations and Worker App support exist |
| `INCIDENT_OPERATIONS_CONTACT_PHONE` | empty | the real number, once provided | Never invented |
| `ECOHOMELY_DEMO_BUILD` (clients) | off | **never** in staging/production builds | Demo builds only; mocks are refused otherwise |

Changes:
- every flag change is a reviewed configuration change with an owner
  approval, applied by a new revision, followed by §6 smoke tests 1–2 and
  those for the affected area;
- no flag is changed to make a failing check pass.

## 10. Not covered here / open

- Network isolation (private endpoints / VNet), WAF, custom domains and
  certificates.
- Backup retention and restore drills: needs an owner decision.
- On-call ownership and the alert routing destination.
- Store distribution of the mobile apps.
- The open product decisions in `docs/phase2_8e_integration_readiness_audit.md`,
  e.g. the incident reporting window and evidence retention.
