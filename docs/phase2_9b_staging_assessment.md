# Phase 2.9B — Staging infrastructure assessment and execution plan

> **Status: PLAN ONLY.** Nothing was provisioned, deployed, committed, staged
> or pushed.
> - No Azure, Firebase or Entra resource was created or contacted. No real
>   provider integration has been tested.
> - Every check in §9 is **Not run**.
> - Cost figures are estimates, to be confirmed in the Azure pricing
>   calculator.
> - This is not a production-readiness statement.

Inputs:
- `docs/phase2_8e_integration_readiness_audit.md`;
- `docs/phase2_9a_production_safety_hardening.md`;
- `docs/staging_runbook.md`;
- the source of all four repositories (traced in §1).

Where the earlier documents and the code differ, the code wins (§12 lists
the corrections made).

---

## 1. What the code actually requires (traced)

### 1.1 Backend — `app/core/config.py`, `app/main.py`, `app/api/health.py`

`Settings` reads environment variables (case-insensitive field names) and
`.env`. The image does not ship `.env` (`.dockerignore`). Validation errors
never echo values (`hide_input_in_errors`).

| Variable | Production requirement (`APP_ENV=production`) | Source |
| --- | --- | --- |
| `APP_ENV` | `production` for staging (production rules) | config |
| `DATABASE_URL` | required; `postgresql+psycopg://…`; a non-loopback host needs `sslmode=require` / `verify-ca` / `verify-full` | `_require_postgres`, `_database_tls_in_production` |
| `ENABLE_DEV_AUTH` | must be false | `_no_dev_auth_in_production` |
| `CUSTOMER_AUTH_PROVIDER` / `FIREBASE_PROJECT_ID` | `firebase` + project id | `_customer_auth_fails_closed` |
| `FIREBASE_AUTH_EMULATOR_HOST` | must be unset | same |
| `WORKER_AUTH_PROVIDER` / `WORKER_FIREBASE_PROJECT_ID` | `firebase` + project id (may equal `FIREBASE_PROJECT_ID`) | `_worker_and_staff_auth_fail_closed`, `_production_is_complete` |
| `STAFF_AUTH_PROVIDER` / `ENTRA_TENANT_ID` / `ENTRA_API_AUDIENCE` / `ENTRA_REQUIRED_SCOPE` | `entra` + all three | same |
| `EVIDENCE_STORAGE_PROVIDER` | `azure_blob` | `_production_is_complete` |
| `EVIDENCE_AZURE_ACCOUNT_URL` | exactly `https://<3–24 lowercase/digits>.blob.core.windows.net` (no path, query, port) | `_azure_evidence_storage` |
| `EVIDENCE_AZURE_CONTAINER` | default `evidence`; a valid container name | `_azure_container_name` |
| `EVIDENCE_AZURE_CREDENTIAL` | `managed_identity` (the default) | `_azure_evidence_storage` |
| `EVIDENCE_AZURE_MANAGED_IDENTITY_CLIENT_ID` | the client id of the **user-assigned** identity. Unset = system-assigned | `azure_blob._credential` |
| `EVIDENCE_STORAGE_REQUIRED` | **must be `true`**; the default is false | `_production_is_complete` + `create_app` |
| `CORS_ALLOWED_ORIGINS` | exact `https://` origins, comma-separated; needed only for a browser client on another origin (the Management App) | `_cors_https_in_production` |
| `RE_CLEAN_WORKFLOW_ENABLED` | false (refused without a real verifier; keep off by rule) | `create_app` |
| `BATHROOM_CLEANING_CUSTOMER_ENABLED` | false | config |
| `INCIDENT_OPERATIONS_CONTACT_PHONE` | empty until the owner supplies the real number | config |
| `LOG_LEVEL`, `API_HOST`, `API_PORT` | optional (the Dockerfile binds `0.0.0.0:8000`) | config, `Dockerfile` |
| `EVIDENCE_UPLOAD_MAX_BYTES`, `…_URL_TTL_SECONDS`, `…_PENDING_UPLOAD_TTL_SECONDS`, `…_READ_URL_TTL_SECONDS`, `…_MAX_UPLOADS_PER_JOB`, `…_MAX_COMPLETION_ATTEMPTS`, `EVIDENCE_QUARANTINE_HOURS`, `EVIDENCE_RETENTION_DAYS` | optional; bounded defaults | config |

Startup also refuses:
- `AZURE_STORAGE_CONNECTION_STRING`, `AZURE_STORAGE_KEY`,
  `AZURE_STORAGE_ACCOUNT_KEY`, `AZURE_STORAGE_SAS_TOKEN`,
  `AZURE_CLIENT_SECRET` and `AZURE_CLIENT_CERTIFICATE_PATH`
  (`azure_blob.FORBIDDEN_CREDENTIAL_ENV`);
- any non-real storage, any dev provider, and any non-Firebase customer
  provider (`create_app`).

**Applies to every process, not only the API.** `alembic/env.py`,
`python -m app.staff.cli` and `python -m app.evidence.ops` all call
`get_settings()`. With `APP_ENV=production`, therefore, migrations, staff
grants and maintenance jobs need the **complete** production configuration
above, including `EVIDENCE_STORAGE_REQUIRED=true`. This drives the deployment
order in §8.

**Health:**
- `GET /health` is liveness: always 200, with the database state in the body.
- `GET /ready` is readiness: 503 unless the database answers, `alembic_version`
  equals the image's migration head, and (in production) worker auth, staff
  auth, real storage + verifier and the evidence setting are present. It shows
  names only, never values.
- The Docker `HEALTHCHECK` uses `/health`.

**HTTPS:**
- The app speaks HTTP on port 8000 behind the platform's TLS termination.
  `uvicorn --proxy-headers --forwarded-allow-ips "*"` trusts any forwarded
  header. That is acceptable only if the ingress is the sole way in: no
  direct exposure of port 8000.
- The app adds no HSTS or HTTPS redirect itself; the ingress must enforce
  HTTPS.

### 1.2 Identity verification (outbound calls the backend must be able to make)

| Provider | Verification | Needs |
| --- | --- | --- |
| Firebase (customers, `app/auth/firebase_customer_provider.py`; workers, `app/auth/worker_identity.py`) | Firebase Admin `verify_id_token` with a **verification-only credential**: no service account or secret. It requires `sign_in_provider == "phone"`, an E.164 `phone_number` and a uid | Outbound HTTPS to Google's public token certificates |
| Entra (`app/auth/entra.py`) | v2.0 **access** token: RS256 via the tenant JWKS; `iss`, `tid`, `aud == ENTRA_API_AUDIENCE`, `ver == "2.0"`, `oid`, `scp` contains `ENTRA_REQUIRED_SCOPE`. Roles come from the backend's own `staff_role_grants`, never the token | Outbound HTTPS to `login.microsoftonline.com`; the API registration must issue **v2** tokens (`requestedAccessTokenVersion: 2`, `docs/phase2_3a_real_sign_in_setup.md`) |
| Azure Blob (`app/evidence/azure_blob.py`) | `ManagedIdentityCredential` → **user-delegation key** (6 h, refreshed) → per-object SAS: create-only for uploads, read-only for signed reads. Server-side read/write/delete under `incoming/…` and `evidence/…` | IMDS (managed identity endpoint), outbound HTTPS to the blob endpoint; roles **Storage Blob Delegator** (account) + **Storage Blob Data Contributor** (container) |

- The worker link is made only by Operations
  (`PUT /api/v1/operations/workers/{id}/identity`), never by phone matching.
- Staff are granted by `python -m app.staff.cli grant --tenant <tid>
  --object-id <oid> --name … --role operations|quality_reviewer --by …`.

### 1.3 Database and migrations

- PostgreSQL via psycopg 3; **no extensions** used by any migration.
- 23 linear revisions, head `0023_append_only_audit`, which adds triggers
  refusing UPDATE/DELETE/TRUNCATE on the five audit tables.
- Several downgrades refuse while data exists; offline downgrades are
  refused. `alembic upgrade head --sql` renders DDL without a connection.

### 1.4 Maintenance and retention — `app/evidence/ops.py`, `app/evidence/retention.py`

| Command | Purpose | Exit codes / notes |
| --- | --- | --- |
| `azure-smoke` | Proves the configured identity can create-only upload, read and delete under `incoming/_smoke/…` | 0 ok, 1 failed |
| `lifecycle-policy` / `check-policy FILE` | Prints / validates the account lifecycle policy (raw prefixes only) | 0 / 1 refused |
| `cleanup-raw --confirm [--batch ≤1000] [--max-minutes ≤30]` | Removes **raw** holding-area objects only, under the `evidence-cleanup-raw` lease | 0 done (incl. `more_due`), 1 problems, 2 not confirmed, 3 lease held |
| `integrity-check --resume [--limit ≤10000] [--max-minutes ≤60]` | Read-only re-verification of stored photos, resumable cursor, lease | 0 / 1 (mismatch or storage outage) / 3 |

- **Retention:** `retention.py` only *reports* blockers (180-day policy,
  legal holds); nothing deletes verified evidence.
- **Audit tables:** cannot be deleted from at all (0023).

### 1.5 Management App — `app/config.ts`, `Dockerfile` (build-time `VITE_*`, public values)

| Variable | Staging value |
| --- | --- |
| `VITE_API_ORIGIN` | `https://<backend staging host>` (origin only). Must be listed in the backend's `CORS_ALLOWED_ORIGINS`, or empty when served same-origin through a proxy |
| `VITE_STAFF_AUTH` | `entra` (the Dockerfile default) |
| `VITE_ENABLE_DEV_AUTH` | `false` (combining it with `entra` is refused) |
| `VITE_ENTRA_TENANT_ID` / `VITE_ENTRA_CLIENT_ID` | the tenant id / the **SPA** registration's client id |
| `VITE_ENTRA_API_SCOPE` | full scope `<API Application ID URI>/<scope>` (must contain `/`) |
| `VITE_ENTRA_REDIRECT_URI` | optional; defaults to the page origin (it must be registered on the SPA) |
| `VITE_API_TIMEOUT_MS` | optional (15000) |

- Runtime: **Node server-side rendering** (`react-router-serve`, port 3000,
  non-root `node` user). It is not a static site, so it needs its own
  container host.
- The Dockerfile uses `node:20-alpine`, while the 2.9A CI file uses Node 22.
  Confirm one version before the first deployment.
- Photos are shown with `<img src=signed URL>`, so the storage account needs
  **no CORS rule**. Mobile uploads are direct HTTPS PUTs (no CORS either).

### 1.6 Worker App — `lib/core/backend/backend_config.dart` (`--dart-define`, public values)

- **Data and sign-in defines:** `ECOHOMELY_DATA_SOURCE=remote`,
  `ECOHOMELY_API_BASE_URL=https://<backend>`, `ECOHOMELY_AUTH=firebase`.
- **Firebase defines:** `ECOHOMELY_FIREBASE_API_KEY`,
  `ECOHOMELY_FIREBASE_APP_ID`, `ECOHOMELY_FIREBASE_PROJECT_ID`,
  `ECOHOMELY_FIREBASE_MESSAGING_SENDER_ID`. These are the Worker
  registration's public client configuration; no `google-services.json` is
  used.
- **Must not be set:** `ECOHOMELY_DEV_TOKEN`, `ECOHOMELY_DEV_DECISIONS`,
  `ECOHOMELY_PLACEHOLDER_EVIDENCE`, `ECOHOMELY_DEMO_BUILD` (each is refused
  in the relevant combination).
- **Ids:** Android `com.ecohomely.ecohomely_worker`; iOS
  `com.ecohomely.ecohomelyWorker`.
- **Release signing:** from `android/key.properties`, outside source control.

### 1.7 Customer App — `lib/core/backend/backend_config.dart`, `lib/firebase_options.dart`

- **Defines:** `ECOHOMELY_DATA_SOURCE=remote` and
  `ECOHOMELY_API_BASE_URL=https://<backend>`. Remote mode defaults to
  Firebase sign-in, and `ECOHOMELY_AUTH=dev` is refused in release builds.
- **Firebase configuration is compiled in** from `lib/firebase_options.dart`
  and `android/app/google-services.json`, both for project **`ecohomely-dev`**.
  There is no `ios/Runner/GoogleService-Info.plist`, though
  `firebase_options.dart` has iOS options.
- **Ids:** Android `com.ecohomely.ecohomely_customer`; iOS
  `com.ecohomely.ecohomelyCustomer`.

### 1.8 Mobile transport

- Neither app checks for `https` in `ECOHOMELY_API_BASE_URL`. Android release
  builds (no `usesCleartextTraffic` / network security config) and iOS (no
  ATS exception in `Info.plist`) block plain HTTP by platform default.
- Always use the HTTPS staging URL.

---

## 2. Findings that shape the plan

| # | Finding | Effect |
| --- | --- | --- |
| F1 | Every `APP_ENV=production` process (API, `alembic`, staff CLI, ops CLI) needs `EVIDENCE_STORAGE_REQUIRED=true` (§1.1) | The production-mode database cannot even be migrated before the owner approves the setting. Pre-approval storage checks must run as verification-only jobs with `APP_ENV=test` (§8, S3) |
| F2 | The Customer App's Firebase project (`ecohomely-dev`) is compiled in | Using a separate staging Firebase project needs a configuration change in the Customer repository (regenerated `firebase_options.dart` / `google-services.json`, or flavours). Decision D4 |
| F3 | Neither app has iOS phone-auth plumbing: no URL scheme (reCAPTCHA fallback) in `Info.plist`, no `GoogleService-Info.plist`, no documented APNs setup | iOS sign-in is expected to fail until configured. iOS device checks are **blocked**; Android first |
| F4 | `phase2_3a` registers only the **Android** Worker app | An iOS Worker Firebase registration is still to be created |
| F5 | `--forwarded-allow-ips "*"` | The backend must only be reachable through the ingress |
| F6 | Container Apps Consumption environments do not guarantee dedicated outbound IPs (confirm in current Azure documentation) | A PostgreSQL firewall allow-list of app IPs may be fragile. Prefer VNet integration and PostgreSQL private access (D6) |
| F7 | `docs/phase2_5e_azure_device_validation.md` §4.3 passes `--logs-workspace-key <key>` on the command line | That key is a secret. Prefer a workspace-linked environment without handling the key in shells or history, or treat it as a secret (never in chat, tickets or logs) |
| F8 | `node:20` (Management Dockerfile) vs Node 22 (CI) | Align before deployment (D10) |
| F9 | Raw-upload soft delete keeps deleted raw photos (may contain GPS EXIF) for 14 days (provisioning script) | Owner decision on soft-delete days (D8) |

---

## 3. Proposed minimum staging architecture

```
                 Internet (HTTPS only)
   Worker/Customer apps ─┐          ┌─ Management App (browser)
                         ▼          ▼
     ┌──────────── Azure Container Apps environment (staging) ─────────────┐
     │  ca-ecohomely-api     (ingress external, HTTPS, port 8000)          │
     │  ca-ecohomely-admin   (ingress external, HTTPS, port 3000)          │
     │  job-migrate          (manual)    alembic upgrade head              │
     │  job-cleanup-raw      (hourly)    ops cleanup-raw --confirm …       │
     │  job-integrity        (daily)     ops integrity-check --resume …    │
     │  job-verify-storage   (manual, APP_ENV=test) ops azure-smoke        │
     │        all use user-assigned identity  id-ecohomely-api-staging     │
     └───────┬───────────────────────┬──────────────────────┬──────────────┘
             │ TLS (sslmode)         │ RBAC + delegation SAS│ AcrPull / KV secret
             ▼                       ▼                      ▼
   PostgreSQL Flexible       Storage account (shared key  ACR (Basic) · Key Vault
   (private access, D6)      off; containers `evidence`,  (DATABASE_URL only)
                             `evidence-it`, private)
   Logs: Container Apps env → Log Analytics; storage diagnostics → same workspace
   External SaaS: Firebase (phone auth), Microsoft Entra (staff)
```

- **Region:** one region for every Azure resource. Recommended: **Central
  India** (customers and phone numbers are Indian; low latency), or South
  India.
  - Confirm that Container Apps, PostgreSQL Flexible Server (Burstable SKUs)
    and Key Vault are offered in the chosen region (D2).
  - Data residency is a legal and owner decision (D3), with India's DPDP Act
    in scope. Firebase Authentication and Entra are global or tenant-region
    services whose storage location this project does not control. Staging
    should use **test numbers and test accounts only**: no real customer data.
- **Backend hosting:** Container Apps (Consumption).
  - Min replicas 0 outside test windows, 1 during verification (avoids cold
    starts), max 1–2.
  - Probes: liveness `/health`; readiness and startup `/ready`.
  - HTTPS on the default `*.azurecontainerapps.io` domain with
    platform-managed TLS. `allowInsecure` off. No custom domain is required.
- **Management App:** a second Container App (Node SSR). Its origin goes into
  the backend's `CORS_ALLOWED_ORIGINS`.
- **PostgreSQL:** Flexible Server, Burstable B1ms (2.5E sizing),
  - one database, TLS enforced;
  - automated backups 7 days, point-in-time restore; HA off;
  - geo-redundant backup off (optional);
  - admin credential only in Key Vault.
- **Blob storage:** created by `deploy/azure/provision_evidence_staging.sh`:
  - StorageV2 LRS Hot, HTTPS only, TLS 1.2;
  - public blob access off, shared key off, OAuth default;
  - soft delete 14 days (D8);
  - private containers `evidence` (app) and `evidence-it` (live test only);
  - the lifecycle backstop on raw prefixes only;
  - storage diagnostics to Log Analytics.
- **Identity and least privilege:**
  - One user-assigned identity for the app and its jobs, holding:
    - Storage Blob Delegator (account);
    - Storage Blob Data Contributor on **`evidence`** only. Decided (D7):
      the provisioning script no longer grants the app identity anything on
      `evidence-it`;
    - AcrPull (registry);
    - Key Vault Secrets User (that vault).
  - Optionally a separate identity for jobs (D7).
  - Humans: the developer gets Data Contributor on `evidence-it` only
    (script). No standing human access to `evidence`.
- **Logging and monitoring:** one Log Analytics workspace (30-day retention),
  holding app and job stdout and storage Read/Write/Delete logs. Alert rules
  per `staging_runbook.md` §8 (optional at first; recommended before device
  tests).
- **Network:** see the table below.
- **CI boundary:**
  - Existing CI (2.9A) is read-only, with no secrets and no deploy.
  - A future deploy workflow (not written) would use GitHub OIDC federated
    credentials, with no stored secret. Its scoped roles:
    - AcrPush on the registry;
    - Contributor on the Container Apps and jobs only, not the resource
      group's data services.
  - It would run behind a protected `staging` environment with required
    reviewers.
  - Migrations stay a manual, approved job run. CI never holds
    `DATABASE_URL`.

| Network option | Description | Trade-off |
| --- | --- | --- |
| **N1 (minimum)** | Public endpoints. PostgreSQL public access with a firewall (the 2.5E plan) | Cheapest and simplest, but F6 makes IP allow-listing fragile, and widening it to "allow Azure services" admits other tenants' Azure IPs (the password plus TLS remain) |
| **N2 (recommended)** | VNet-integrated Container Apps environment; PostgreSQL **private access** (delegated subnet + private DNS zone); storage stays on its public endpoint with RBAC only | No public database endpoint. A small private DNS zone cost; more setup. Outbound to Google, Microsoft and the storage endpoint must stay allowed |
| N3 (optional) | N2 + storage private endpoint + NAT gateway | More cost; and mobile uploads go straight to storage over the internet, so the storage public endpoint cannot be closed anyway |

**Required:**
- resource group;
- storage account + containers + lifecycle policy;
- user-assigned identity + roles;
- Log Analytics;
- ACR;
- PostgreSQL;
- Container Apps environment + API app + migration job + verification job;
- Key Vault (or a Container Apps secret, D5);
- Management App container;
- Firebase project;
- Entra registrations.

**Optional:** maintenance job schedules (recommended once evidence flows),
VNet (N2 is recommended), alert rules, custom domains, geo-redundant backups,
private endpoints.

---

## 4. Resource and cost table (ESTIMATES — verify in the Azure pricing calculator)

The figures are rough USD/month for light staging use, carried over from
`phase2_5e` §3 where available. They are not quotes. Prices depend on region,
currency, SKU and usage.

| Resource | Purpose | Minimum configuration | Est. / month | Security | Depends on |
| --- | --- | --- | --- | --- | --- |
| Resource group | Boundary for all staging resources | tags `environment=staging` | $0 | Scope for RBAC and budgets | subscription |
| Storage account + 2 containers + lifecycle | Evidence photos | StorageV2, Standard_LRS, Hot; shared key off | < $1 (2.5E) | No public access; RBAC only; diagnostics on | RG |
| User-assigned managed identity + role assignments | Keyless access to storage, ACR, Key Vault | 1 identity | $0 | Least-privilege scopes (§3) | RG |
| Log Analytics workspace + storage diagnostics | Logs, download audit | 30-day retention; low ingestion | $0–3 (2.5E); grows with log volume | Restrict reader access | RG |
| Azure Container Registry | Images | Basic, admin user off | ~$5 (2.5E) | AcrPull via identity | RG |
| PostgreSQL Flexible Server | Database | Burstable B1ms, 32 GB, 7-day backups, HA off | ~$15–25 (2.5E) | TLS; private access (N2); admin password in Key Vault | RG, (VNet) |
| Container Apps environment | Hosting | Consumption | $0 itself | Workspace link; VNet (N2) | Log Analytics, (VNet) |
| Container App — API | Backend | 0.5 vCPU / 1 GiB, 0–1 replicas | ~$0–10 (2.5E); more with min replicas 1 for long periods | External HTTPS only; identity | env, ACR, KV, PG, storage |
| Container App — Management | Staff UI | 0.25–0.5 vCPU, 0–1 replicas | unknown, likely within a similar range | HTTPS; public build-time ids only | env, ACR |
| Container Apps Jobs (migrate, verify, cleanup, integrity) | Operations | short runs | unknown, small (billed per execution time) | Same identity; lease prevents overlap | env |
| Key Vault | `DATABASE_URL` secret | Standard, RBAC mode | ~$0–1 (per-operation pricing; estimate) | Secrets User role for the identity only | RG |
| VNet + delegated subnet + private DNS zone (N2) | Private database | /23 or larger subnet for the environment (confirm current sizing); PostgreSQL delegated subnet | VNet $0; DNS zone ≈ $1 (estimate) | No public database endpoint | RG |
| Firebase project | Phone sign-in | Phone provider; **test numbers** | $0 with test numbers. Real SMS is billed per message; confirm the plan (Blaze) requirement | App Check / Play Integrity, API key restrictions | Google account, billing |
| Entra app registrations (API + SPA) | Staff sign-in | single tenant | $0 (existing tenant) | v2 tokens, scope, assignment required (D9) | tenant admin |
| Apple Developer Program / Google Play Console | Device distribution | existing accounts? | **unknown**: not Azure; confirm whether the accounts exist | Signing keys outside repos | owner |
| **Storage-only phase (S1)** | | | **~$0–5** | | |
| **Full staging** | | | **~$25–50 + unknowns above** | | |

Set a **budget alert** on the resource group (e.g. $50) before anything is
created.

### 4.1 Access and ownership to confirm before provisioning

1. A **non-production** subscription ID, and who owns its billing.
2. Someone with **Owner**, or **Contributor + User Access Administrator**
   (or Role Based Access Control Administrator), on the target resource group.
   Role assignments are required.
3. The Entra tenant for staff, and a person who can create app registrations
   and grant admin consent (Application Administrator or Cloud Application
   Administrator).
4. The Firebase/Google Cloud owner for the staging project, and its billing
   account.
5. Apple Developer team and Google Play Console access, if store-signed
   builds or TestFlight are wanted.
6. Who holds the PostgreSQL admin credential, and how it rotates.
7. Who receives alerts, and who may approve flag changes and migrations.

---

## 5. Decisions and confirmations needed from the owner

| # | Decision | Recommendation |
| --- | --- | --- |
| D1 | Approve charges: storage-only phase (~$0–5) and full staging (~$25–50 + unknowns), with a budget alert | Approve S1 first; S2+ after S1 passes |
| D2 | Region | Central India, after an availability check |
| D3 | Data residency / legal review (DPDP), and a "test data only in staging" rule | Test numbers and accounts only |
| D4 | Firebase: a separate `ecohomely-staging` project (needs a Customer App config change, F2) or reuse `ecohomely-dev` | Separate project, for isolation from dev; needs approval for the Customer config change |
| D5 | `DATABASE_URL`: Key Vault reference or a Container Apps secret | Key Vault |
| D6 | Network N1 or N2 | N2 |
| D7 | One identity for the app and jobs, or separate; the app identity's role on `evidence-it` | One identity; no `evidence-it` role for the app unless needed |
| D8 | Soft-delete days for raw uploads (GPS EXIF exposure) | 7 days, or accept 14 |
| D9 | Entra: "assignment required" on the SPA/API, plus the list of staff and roles | Assignment required; named test staff only |
| D10 | Node version for the Management image (20 vs 22) | Use one version everywhere |
| D11 | **When to approve `EVIDENCE_STORAGE_REQUIRED=true` for staging.** Prerequisite of every production-mode process (F1) | After S3 passes (§8) |
| D12 | iOS in scope for the first staging round (F3/F4) | Android first; iOS after the plumbing is added |
| D13 | The real `INCIDENT_OPERATIONS_CONTACT_PHONE`, or leave it empty | Empty in staging unless a test number is approved |
| D14 | Maintenance schedules on in staging | Yes, once evidence flows (S7) |

### 5.1 Owner answers recorded (2026-10-16)

| Item | Answer | Effect |
| --- | --- | --- |
| D1 — storage-only budget | **Yes**, up to $5/month | — |
| D1 — full staging budget | **Yes**, up to $50/month (unverified costs excluded) | — |
| D1 — pricing verification + working budget alert before any paid resource | **Yes** — the alert is configured and verified **in the Azure portal** before `--apply` | `provision_evidence_staging.sh --apply` refuses (exit 2) unless `AZ_BUDGET_ALERT_VERIFIED=yes` is set by the operator; the script does not create or check the budget |
| D2 — region | **Yes**: Central India, subject to availability and pricing verification | Script default `centralindia` unchanged |
| D3 — data | **Yes**: synthetic/test data only | Test phone numbers, test staff, test jobs only (§9) |
| D7 — managed identity | **Yes**: no app access to `evidence-it`; test access kept separate | Script: the app identity gets Storage Blob Data Contributor on `evidence` only (plus Delegator on the account); the developer's `evidence-it` grant (`AZ_DEVELOPER_OBJECT_ID`) is unchanged. Consequences: the live test (`tests/test_azure_evidence_live.py`) runs from a developer machine (`ECOHOMELY_AZURE_IT_CREDENTIAL=azure_cli`), not inside Azure with the app identity. The in-Azure managed-identity check is `azure-smoke` on `evidence` (`incoming/_smoke/…` only, removed afterwards) |
| D8 — raw-photo soft delete | **Yes**: keep 14 days, subject to a privacy review | Script unchanged; privacy review still to be done |
| Access — non-production subscription | **Not confirmed** | Blocks S1 |
| Access — create resources and assign roles | **Not confirmed** | Blocks S1 |
| Access — create Entra app registrations | **Not confirmed** | Blocks S6–S7 staff sign-in |
| Access — Firebase owner/admin | **Not confirmed** | Blocks S8 device checks |
| Storage account name | **Pending** (globally unique, 3–24 lowercase letters/digits, no "prod") | Blocks a real dry run and S1 |

Still open: D4–D6 and D9–D14.

**Dry run with the updated script:**
- Placeholder subscription and account, no Azure call. It printed 12
  `az` commands, and the app identity's data role is scoped to
  `containers/evidence` only.
- Without `AZ_BUDGET_ALERT_VERIFIED=yes`, `--apply` exits 2 before any `az`
  command.
- Not run against a real subscription.

---

## 6. Exact configuration checklist (names only — values come from the owner; secrets never in chat or tickets)

**A. API Container App (`APP_ENV=production`):**
- the §1.1 table;
- `DATABASE_URL` as a `secretref` to Key Vault, `?sslmode=require` (or
  `verify-full`);
- `EVIDENCE_AZURE_MANAGED_IDENTITY_CLIENT_ID` set to the user-assigned
  identity's client id;
- `CORS_ALLOWED_ORIGINS` = the Management App origin;
- `EVIDENCE_STORAGE_REQUIRED=true` only after D11;
- `RE_CLEAN_WORKFLOW_ENABLED=false`;
- nothing from the forbidden list.

**B. Jobs:**
- **`job-migrate`, `job-cleanup-raw`, `job-integrity`:** exactly A's
  environment (F1) and the same identity.
- **`job-verify-storage` (pre-approval):**
  - `APP_ENV=test`;
  - `DATABASE_URL` set to a non-secret placeholder (it is required by
    `Settings` but unused by `azure-smoke`);
  - `EVIDENCE_STORAGE_PROVIDER=azure_blob`, `EVIDENCE_AZURE_ACCOUNT_URL`,
    `EVIDENCE_AZURE_CONTAINER=evidence`,
    `EVIDENCE_AZURE_CREDENTIAL=managed_identity`,
    `EVIDENCE_AZURE_MANAGED_IDENTITY_CLIENT_ID`;
  - command `python -m app.evidence.ops azure-smoke`;
  - no dev auth (not needed).

**C. Management image build args:** `VITE_API_ORIGIN`,
`VITE_STAFF_AUTH=entra`, `VITE_ENABLE_DEV_AUTH=false`,
`VITE_ENTRA_TENANT_ID`, `VITE_ENTRA_CLIENT_ID`, `VITE_ENTRA_API_SCOPE`
(optionally `VITE_ENTRA_REDIRECT_URI`).

**D. Worker build:** the §1.6 defines, release or profile build. None of the
dev or demo defines.

**E. Customer build:** the §1.7 defines; Firebase configuration per D4.

**F. Values that must agree:**

| Value | Backend | Clients |
| --- | --- | --- |
| Entra tenant | `ENTRA_TENANT_ID` | `VITE_ENTRA_TENANT_ID` |
| API audience | `ENTRA_API_AUDIENCE` = the API registration's **client id (GUID)** | — |
| API scope | `ENTRA_REQUIRED_SCOPE` = the bare scope name | `VITE_ENTRA_API_SCOPE` = `<Application ID URI>/<that scope>` |
| Customer Firebase project | `FIREBASE_PROJECT_ID` | the Customer App's compiled project |
| Worker Firebase project | `WORKER_FIREBASE_PROJECT_ID` | `ECOHOMELY_FIREBASE_PROJECT_ID` |
| Management origin | `CORS_ALLOWED_ORIGINS` | the SPA redirect URI |
| API URL | — | `VITE_API_ORIGIN` and `ECOHOMELY_API_BASE_URL` (same HTTPS host) |

---

## 7. Provider setup checklist

**Firebase (staging project per D4)**
1. Create or select the project; link billing if real SMS will be used.
   Enable **Phone** sign-in. Add **test phone numbers** with fixed codes for
   repeatable checks.
2. **Android apps:** register `com.ecohomely.ecohomely_customer` and
   `com.ecohomely.ecohomely_worker`.
   - Add the **debug and release SHA-1 and SHA-256** of each signing key
     (`phase2_3a` §4–6).
   - Ensure the Play Integrity API is enabled for the project's Google Cloud
     project. Without app verification, phone auth falls back to reCAPTCHA.
3. **iOS apps (D12):** register `com.ecohomely.ecohomelyCustomer` and
   `com.ecohomely.ecohomelyWorker`.
   - Upload an **APNs authentication key** (Apple Developer) for silent-push
     verification.
   - Add the reCAPTCHA fallback URL scheme (the encoded app ID) to each
     app's `Info.plist`. This is a code/config change not present today (F3).
4. **Customer App:** produce the staging `firebase_options.dart` /
   `google-services.json` (FlutterFire CLI), as an approved change in the
   Customer repository (F2).
5. **Worker App:** take the Worker registration's public values for the
   four `ECOHOMELY_FIREBASE_*` defines.
6. Restrict each API key to its app (Android package + SHA, iOS bundle)
   (`phase2_3a` §9).
7. **Backend:** set `FIREBASE_PROJECT_ID` / `WORKER_FIREBASE_PROJECT_ID`.
   No service account is needed (§1.2).

**Microsoft Entra**
1. **API registration (staging):**
   - Application ID URI;
   - delegated scope (e.g. `access_as_user`);
   - manifest `requestedAccessTokenVersion: 2`;
   - note its **client id** (the backend audience).
2. **SPA registration:**
   - platform *Single-page application*, redirect URI = the Management
     staging origin;
   - API permission to the scope; admin consent if the tenant requires it;
   - assignment required (D9).
3. **Staff:** for each test user record tenant id + object id, then run
   `app.staff.cli grant` (as a job with A's environment) with
   `--role operations` or `--role quality_reviewer`. Include one user with
   both roles and one with none, for the isolation checks.

**Azure storage and identity**
1. Dry run: `deploy/azure/provision_evidence_staging.sh`. Review it, then
   `--apply` only after D1.
2. Verify the account (`phase2_5e` §4.1):
   - shared key off, public off, TLS 1.2, HTTPS only;
   - `check-policy` returns OK.
3. Grant the identity AcrPull and Key Vault Secrets User. Revisit the
   `evidence-it` grant (D7).

**Database**
1. Create the server: TLS enforced, network per D6, backups 7 days.
2. Create the app database and a dedicated app login. Store the full
   `DATABASE_URL` only in Key Vault.
3. Review the migrations offline (`alembic upgrade head --sql`), then run
   `job-migrate` (after D11).

**Mobile signing and devices**
1. Android release keystores per app, outside source control:
   `android/key.properties`, referenced by `build.gradle.kts`. Register the
   SHA fingerprints (Firebase, step 2).
2. iOS: Apple team, bundle ids, provisioning profiles with Push
   Notifications capability (APNs for phone auth).
3. At least one physical Android device, plus an iOS device if D12 includes
   it. Test phone numbers configured. The staging HTTPS URL reachable from
   the device network.

---

## 8. Deployment sequence (each step gated; stop on failure)

| Step | Action | Gate / output |
| --- | --- | --- |
| S0 | Decisions D1–D14 recorded; budget alert; access confirmed (§4.1) | Written approval |
| S1 | Storage only: run the provisioning script (dry run, then `--apply`); account checks; developer live test `tests/test_azure_evidence_live.py` against `evidence-it` (APP_ENV=test in-process; `ECOHOMELY_AZURE_IT_*`) | §9 V4.1–V4.6 |
| S2 | App tier without traffic: ACR, Key Vault (DATABASE_URL), PostgreSQL (D6), Container Apps environment linked to Log Analytics; build and push the API image | Resources exist; no app running in production mode |
| S3 | `job-verify-storage` (APP_ENV=test, managed identity) → `azure-smoke`; check storage diagnostics show OAuth/delegation-SAS access only | §9 V1.3, V4.7 |
| S4 | **Owner approves D11:** `EVIDENCE_STORAGE_REQUIRED=true` for staging, recorded with S1/S3 evidence | Approval record |
| S5 | `job-migrate` (A's environment): `alembic upgrade head` | Exit 0; `alembic_version` = `0023_append_only_audit` |
| S6 | Deploy the API revision (probes `/health`, `/ready`); grant staff via `app.staff.cli` job | §9 V1 |
| S7 | Build and deploy the Management App; set the backend `CORS_ALLOWED_ORIGINS`; register the SPA redirect | §9 V3 |
| S8 | Mobile builds (Android first) with staging defines and Firebase config | §9 V2 |
| S9 | Live verification §9 V4–V8 | Evidence pack |
| S10 | Enable the `cleanup-raw` (hourly) and `integrity-check --resume` (daily) schedules (D14) | §9 V9 |

---

## 9. Live verification plan (status: **every check Not run**)

**Evidence:**
- Store it in a staging evidence folder outside the repositories:
  screenshots, command output with exit codes, log query results and
  timestamps.
- Redact tokens, signed URLs, keys and phone numbers before sharing.
- **Never paste secrets into chat or tickets.**

**V1 — Infrastructure and readiness**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V1.1 | Storage account properties | publicBlob false, sharedKey false, TLS1_2, HTTPS only | `az storage account show` output | Not run |
| V1.2 | Lifecycle policy | `check-policy` → `OK: … act only on raw holding areas` | Command output | Not run |
| V1.3 | Managed identity storage access (S3) | `azure-smoke`: `credential` managed_identity, upload 201, overwrite 409, read-with-upload-link 403, anonymous 401/403/404/409, read link 200, deleted true, `ok: true` | Job log + exit 0 | Not run |
| V1.4 | Migration | `job-migrate` exit 0; head `0023_append_only_audit`; the 5 audit tables carry triggers | Job log; `SELECT version_num FROM alembic_version` | Not run |
| V1.5 | Liveness | `GET /health` → 200 `{"status":"ok","database":"ok"}` | curl output | Not run |
| V1.6 | Readiness | `GET /ready` → 200, all six checks `ok` | curl output | Not run |
| V1.7 | HTTPS only | `http://` to the app → redirect/refused by ingress; TLS valid | curl -v output | Not run |
| V1.8 | Startup guard in the environment | A revision with `EVIDENCE_STORAGE_REQUIRED=false` fails to start with the guard message (then discard the revision) | Revision log | Not run |
| V1.9 | No dev surface | `/api/v1/dev/...` → 404 with any token; unauthenticated `/api/v1/*` → 401 | Route sweep output | Not run |

**V2 — Real Firebase sign-in (Android first; iOS when D12 allows)**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V2.1 | Customer phone sign-in (test number) → session | `POST /customer/session` 201/200; customer created once | App screenshots; API log line (no token) | Not run |
| V2.2 | Customer signs in on a second device with the same number | Firebase returns the same UID, so the session maps to the **same** customer id; no second customer row | Screenshots; customer id from both sessions | Not run |
| V2.3 | Worker phone sign-in, **unlinked** | 403 `worker_not_linked`; app shows the not-linked state | Screenshot, API status | Not run |
| V2.4 | Operations links the worker UID → worker signs in | `GET /worker/me` 200 | Screenshot | Not run |
| V2.5 | Expired / garbage token | 401; app returns to sign-in | Log | Not run |
| V2.6 | iOS sign-in (after F3) | As V2.1/V2.4 | Screenshots | Not run (blocked: F3) |

**V3 — Real Entra sign-in**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V3.1 | Operations user signs in to Management | `GET /staff/me` → roles `["operations"]`; Operations pages load | Screenshot | Not run |
| V3.2 | Quality Reviewer signs in | roles `["quality_reviewer"]`; Operations pages show the role message; Quality queue loads | Screenshot | Not run |
| V3.3 | Tenant user with no grant | 403 on `/staff/me` | Screenshot | Not run |
| V3.4 | Token from another tenant / app-only token | 401 | Test output | Not run |
| V3.5 | Token `ver` 1.0 (misconfigured manifest) | 401; fixed by `requestedAccessTokenVersion: 2` | Note | Not run |

**V4 — Signed evidence upload to Azure**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V4.1–V4.6 | Developer live suite `tests/test_azure_evidence_live.py` (S1) | All its tests pass against `evidence-it` | pytest output | Not run |
| V4.7 | Storage diagnostics during V1.3 | Delegation-SAS / OAuth only; no `AccountKey` | Log Analytics query result | Not run |
| V4.8 | Worker app takes before/after photos on a job in progress | Intent 201 → PUT to storage 201 → complete → `verified` | App + API log; blob exists under `incoming/` then `evidence/` | Not run |
| V4.9 | Upload link reused after expiry / for another object | Refused by storage | Device/proxy output | Not run |

**V5 — Server-side verification**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V5.1 | Non-image or too-small upload | Completion → `rejected` with a reason; object quarantined | API response | Not run |
| V5.2 | Verified photo stripped of EXIF/GPS | Stored object has no GPS metadata | Downloaded via a signed read; EXIF dump | Not run |
| V5.3 | Quality pass re-reads the stored photos | Pass 200; a tampered or missing object → 409, nothing written | API responses | Not run |
| V5.4 | Storage unavailable during a pass (e.g. temporary role removal in staging, by approval) | 503; nothing written | API response + DB state | Not run |

**V6 — Placeholder evidence rejected**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V6.1 | `POST …/evidence` with `reference: "mock://x"` | 422 `placeholder_evidence_not_accepted`, nothing written | API response; job status unchanged | Not run |
| V6.2 | Worker build with `ECOHOMELY_PLACEHOLDER_EVIDENCE=true` + Firebase | App refuses to start | Screenshot | Not run |

**V7 — Complete lifecycle**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V7.1 | Customer books → Operations validates → explicit dispatch → worker accepts → journey → arrive (GPS) → scope → start → checklist → photo evidence → customer confirms → Quality passes | Job `completed`; history in `/operations/jobs/{id}/events` matches each step and actor | Event list export, screenshots | Not run |
| V7.2 | Same, with a Quality **fail** | `re_clean_required`, an issue open; re-clean command absent (flag off) | API responses | Not run |
| V7.3 | Incident report → note → acknowledge; scope-change request → decision | 201/201/200; 201/200; second decision 409 | API responses | Not run |

**V8 — Authorization and isolation**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V8.1 | Worker B reads/acts on worker A's job, uploads, evidence | 403/404; nothing written | API responses | Not run |
| V8.2 | Customer B reads customer A's booking | 404/403 | API responses | Not run |
| V8.3 | Quality Reviewer calls Operations routes; Operations calls the Quality decision | 403 | API responses | Not run |
| V8.4 | Worker/customer token on staff routes; staff token on worker routes | 401 | API responses | Not run |
| V8.5 | Signed read by an unauthorized principal | Refused; `signed_read_denied` audited | `evidence_access_log` row | Not run |
| V8.6 | Audit tables immutable in the real database | `UPDATE job_events …` → error (`append-only`) | psql output (staging DB, by an approved operator) | Not run |

**V9 — Raw cleanup and integrity**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V9.1 | `cleanup-raw` without `--confirm` | Exit 2, nothing deleted | Job log | Not run |
| V9.2 | `cleanup-raw --confirm --batch 50 --max-minutes 5` | Exit 0; only `incoming/…` objects of verified/rejected/expired uploads removed; `evidence/…` untouched | JSON report; blob listing before/after | Not run |
| V9.3 | Two overlapping cleanup runs | Second exits 3 | Job logs | Not run |
| V9.4 | `integrity-check --resume --limit 100` | Exit 0, no mismatches; cursor advances | JSON report | Not run |

**V10 — Failure recovery, monitoring, rollback**

| ID | Check | Expected | Evidence | Status |
| --- | --- | --- | --- | --- |
| V10.1 | Stop PostgreSQL briefly (staging, approved window) | `/health` 200 with database unavailable; `/ready` 503; replica out of rotation; recovers on restart | Probe logs | Not run |
| V10.2 | Bad configuration revision | Refused at startup; the previous revision keeps serving | Revision history | Not run |
| V10.3 | Roll back to the previous revision | Traffic on the old revision; `/ready` 200 | Commands + output | Not run |
| V10.4 | PITR restore to a **new** server | Restore completes; data at the chosen time; never over the live server | Restore output | Not run |
| V10.5 | Alerts fire (5xx, readiness, job exit ≠ 0) | Alert received by the named owner | Alert notification | Not run |
| V10.6 | Logs contain no token, SAS, signed URL or password | Log Analytics search returns none | Query + result count | Not run |

---

## 10. Rollback plan

| What | How | Notes |
| --- | --- | --- |
| API / Management revision | Activate the previous Container Apps revision; move traffic 100% to it | Schema is additive; safe while the previous image understands the schema |
| Configuration | Revert the setting → new revision | Production guards still apply: cannot roll back to dev providers or `EVIDENCE_STORAGE_REQUIRED=false` (refused) |
| Migration | Forward fix preferred; `alembic downgrade -1` only online, after a backup | Guards refuse lossy downgrades; `0023` downgrade only drops triggers (audit tables lose DB protection until re-upgraded) |
| Data | PITR to a **new** server, repoint `DATABASE_URL` (Key Vault), restart | Never restore over the live server |
| Evidence objects | Not deleted by any rollback; soft delete (D8) + lifecycle backstop | Raw cleanup is raw-only |
| Whole staging | Stop the apps (min/max replicas 0) and disable job schedules; resources deleted only on owner instruction | Deleting storage loses evidence; soft delete windows apply |
| Identity / access | Remove role assignments; disable the SPA; revoke staff (`app.staff.cli revoke/deactivate`) | Immediate effect on new requests |

---

## 11. Remaining blockers and risks

**Blockers before S1:** D1 (charges), D2 (region), §4.1 access, and a
non-production subscription.

**Blockers before S5/S6:**
- D11, the approval of `EVIDENCE_STORAGE_REQUIRED=true`. Nothing in
  production mode runs without it (F1).
- D5, D6 and the database credential owner.

**Blockers for device checks:**
- D4, which may need the Customer Firebase configuration change (F2);
- the Firebase project and test numbers;
- signing keys and SHA registration;
- iOS phone-auth plumbing and an iOS Worker registration (F3/F4), for iOS.

**Risks:**
- R6 is still open: incidents are reportable on completed jobs (owner
  decision on the reporting window).
- No infrastructure-as-code for the app tier: the commands are manual, so
  there is drift risk. Consider Bicep later.
- The CI workflows have never run on a CI service.
- No load or performance testing.
- No backup-restore drill yet (V10.4).
- Container Apps outbound IPs and VNet sizing must be confirmed against
  current Azure documentation (F6).
- Real SMS costs, if test numbers aren't used.
- Firebase/Entra data location (D3).

---

## 12. Documentation corrections made in this phase (no application code changed)

1. **`docs/staging_runbook.md` §8:** the `cleanup-raw` exit codes were wrong
   ("2 lock held, 3 time-boxed"). Corrected from `app/evidence/ops.py`:
   - 0 done (a time-boxed run is 0 with `more_due`);
   - 1 problems;
   - 2 not confirmed;
   - 3 lease held.
2. **`docs/staging_runbook.md` §5 and §6:**
   - added that every `APP_ENV=production` process, including `alembic` and
     the ops/staff CLIs, needs the complete configuration;
   - so the pre-approval Managed Identity check runs as an `APP_ENV=test`
     verification job, and the deployment order follows §5 steps 1–5.

   The earlier text implied the migration could run before the evidence
   setting was approved, which the code refuses.
3. **Not edited, noted here:**
   - `phase2_5e` §4.3's `--logs-workspace-key` usage (F7);
   - `phase2_5e` §6 "photo viewer not built": the Management App now shows
     signed photos (`tests/quality-evidence-photos.test.tsx`).
