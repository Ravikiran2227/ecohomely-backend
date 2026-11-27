# Phase 2.5E — Real Azure and device integration validation (PREPARATION)

Status: **prepared, not executed.** No Azure resource exists, none was
created, nothing was deployed, and no real Azure or device test has run.
Everything below is the reproducible procedure for a NON-PRODUCTION
subscription, to be run only after the project owner approves the costs and
provides the access listed in §7.

## 1. Pre-integration audit

| Item | Finding |
| --- | --- |
| Azure SDK | `azure-storage-blob` 12.31, `azure-identity` 1.26 (backend `.venv`, `requirements.txt`). |
| Storage adapter | `app/evidence/azure_blob.py`: Entra credential only (Managed Identity in production, `az login` outside production); refuses key/connection-string/SAS/client-secret env vars; user-delegation SAS only. Tested with an SDK fake and offline SAS generation; **never against Azure**. |
| Managed Identity | `EVIDENCE_AZURE_CREDENTIAL=managed_identity` (required by `Settings` in production); user-assigned identity selected with `EVIDENCE_AZURE_MANAGED_IDENTITY_CLIENT_ID`. Needs **Storage Blob Data Contributor** on the container and **Storage Blob Delegator** on the account (user delegation keys are account-level). |
| Private container | Container `evidence` (staging also `evidence-it` for the live test). The adapter never makes anything public; the account must have `allowBlobPublicAccess=false` and `allowSharedKeyAccess=false` (the latter makes key-signed SAS impossible). |
| Lifecycle rule | `python -m app.evidence.ops lifecycle-policy --container evidence --container evidence-it` → one rule per container, base block blobs with prefix `<container>/incoming/`, delete 7 days after creation (defaults). `check-policy` refuses any rule that could reach `evidence/` objects or is shorter than the app keeps raw uploads. |
| Upload SAS | `sp=c` (create only), `sr=b` (one blob), `spr=https`, `se` = min(now + `EVIDENCE_UPLOAD_URL_TTL_SECONDS` (600, max 900), pending expiry); only `incoming/` keys. Size/content type are enforced by the server at completion (SAS can't bind them). |
| Read SAS | `sp=r`, `sr=b`, `spr=https`, `se` = now + `EVIDENCE_READ_URL_TTL_SECONDS` (300, max 900), `rsct=image/jpeg`, `rscd=inline; filename=…`, `rscc=private, no-store, max-age=0`; issued only after the role check, each one audited. |
| Diagnostic logging | Application audit: `evidence_access_log` (intent, verified, rejected, expired, completion_failed, incoming_deleted, signed_read_issued). Downloads made with a link are only visible in Azure Storage logs → diagnostic settings (StorageRead/Write/Delete) to Log Analytics (in the provisioning script). |
| Database | Azure Database for PostgreSQL Flexible Server, `DATABASE_URL=postgresql+psycopg://…?sslmode=require`. The URL validator accepts query params; TLS is not enforced by the app — put `sslmode=require` in the URL. Password auth via a Container App secret / Key Vault reference (Entra DB auth is not implemented). Migrations: `alembic upgrade head` as a one-off job. |
| Deployment artefacts | Previously none. Added: `Dockerfile` + `.dockerignore` (built and smoke-tested locally: non-root, no `.env`, migrations to 0018, `/health` ok). No IaC for the app tier yet (commands in §4.3). |
| Background jobs | `cleanup_raw_uploads` and `integrity_check` existed only as functions. Added `python -m app.evidence.ops cleanup-raw --confirm [--batch 1-1000]` / `integrity-check [--limit 1-10000] [--after-id ID]` (resumable from the report's `last_checked_id`) for Container Apps Jobs (not scheduled). |
| Worker App | Camera-only capture, signed upload, restart recovery (Phase 2.5D). Staging build needs `ECOHOMELY_DATA_SOURCE=remote`, `ECOHOMELY_AUTH=firebase`, an HTTPS `ECOHOMELY_API_BASE_URL` and the Firebase options. iOS `NSCameraUsageDescription` present; Android uses the system camera intent (no CAMERA permission declared). |

### Required environment (staging backend; no secrets except `DATABASE_URL`)

```
APP_ENV=production                 # staging runs with production rules (no dev auth)
DATABASE_URL=<secret: postgresql+psycopg://USER:PASSWORD@<server>.postgres.database.azure.com:5432/ecohomely?sslmode=require>
LOG_LEVEL=INFO
CUSTOMER_AUTH_PROVIDER=firebase
FIREBASE_PROJECT_ID=<staging Firebase project>
WORKER_AUTH_PROVIDER=firebase
WORKER_FIREBASE_PROJECT_ID=<staging Firebase project>
STAFF_AUTH_PROVIDER=entra
ENTRA_TENANT_ID=<tenant id>
ENTRA_API_AUDIENCE=<api://… of the staging API app registration>
ENTRA_REQUIRED_SCOPE=<scope name>
EVIDENCE_STORAGE_PROVIDER=azure_blob
EVIDENCE_AZURE_ACCOUNT_URL=https://<account>.blob.core.windows.net
EVIDENCE_AZURE_CONTAINER=evidence
EVIDENCE_AZURE_CREDENTIAL=managed_identity
EVIDENCE_AZURE_MANAGED_IDENTITY_CLIENT_ID=<client id of id-ecohomely-api-staging>
RE_CLEAN_WORKFLOW_ENABLED=false     # unchanged
EVIDENCE_STORAGE_REQUIRED=false     # SUPERSEDED by Phase 2.9A: APP_ENV=production now refuses to start unless this is true (see docs/staging_runbook.md §5, §9)
```

Must NOT be set: `ENABLE_DEV_AUTH`, `FIREBASE_AUTH_EMULATOR_HOST`,
`AZURE_STORAGE_CONNECTION_STRING`, `AZURE_STORAGE_KEY`,
`AZURE_STORAGE_ACCOUNT_KEY`, `AZURE_STORAGE_SAS_TOKEN`, `AZURE_CLIENT_SECRET`,
`AZURE_CLIENT_CERTIFICATE_PATH` (startup refuses the storage ones).

## 2. Azure resource checklist (non-production)

| # | Resource | Configuration | Needed for |
| --- | --- | --- | --- |
| 1 | Resource group `rg-ecohomely-staging` | region e.g. Central India; tags | all |
| 2 | Storage account (StorageV2, Standard_LRS, Hot) | HTTPS only, TLS 1.2, public blob access **off**, shared key **off**, OAuth default, blob + container soft delete 14 days, versioning off | storage tests |
| 3 | Containers `evidence`, `evidence-it` | private, Entra auth | storage tests |
| 4 | Lifecycle management policy | generated by `app.evidence.ops lifecycle-policy` (raw prefixes only, 7 days) | test 10 |
| 5 | User-assigned managed identity `id-ecohomely-api-staging` | Blob Data Contributor on `evidence` only (Phase 2.9B, D7; previously both containers), Blob Delegator on the account | test 1, staging API |
| 6 | Log Analytics workspace + blob diagnostic setting | StorageRead/Write/Delete, Transaction metric, 30-day retention | test 12 (download audit) |
| 7 | Role for the test developer | Blob Data Contributor on `evidence-it` only + Blob Delegator | local live test |
| 8 | Azure Container Registry (Basic) | admin user off; Container App pulls with the managed identity (`AcrPull`) | staging deploy |
| 9 | PostgreSQL Flexible Server (Burstable B1ms, 32 GB) | TLS required, public access restricted to the Container Apps environment outbound IP / VNet; database `ecohomely` | staging deploy |
| 10 | Container Apps environment + Container App `ecohomely-api-staging` | the identity from #5, ingress HTTPS external, min replicas 0–1, secrets for `DATABASE_URL` | staging deploy, device tests |
| 11 | Container Apps Jobs (optional) | `alembic upgrade head`; later `ops cleanup-raw --confirm` / `integrity-check` | staging deploy |
| 12 | Firebase staging project | Phone auth, test phone numbers, Android/iOS app registrations | device tests |
| 13 | Entra app registration (staging API) | audience + scope for staff tokens | staff read tests |

Items 1–7 are created by `deploy/azure/provision_evidence_staging.sh`
(prints the plan; `--apply` only after approval). Items 8–11 are in §4.3.

## 3. Estimated recurring costs (ESTIMATES ONLY)

Rough monthly figures in USD for a lightly used staging environment in an
Indian region, from list prices as generally published — **not quotes; verify
with the Azure pricing calculator for the chosen region and currency before
approving.** Actual cost depends on usage, retention and region.

| Resource | Estimate / month |
| --- | --- |
| Blob storage (a few GB, Hot LRS, low transactions) | < $1 |
| Log Analytics (well under 1 GB/month ingestion, 30-day retention) | $0–3 |
| Managed identity, role assignments | $0 |
| PostgreSQL Flexible Server B1ms + 32 GB storage + backups | ~$15–25 |
| Container Apps (scale to zero, within the monthly free grant for light use) | ~$0–10 |
| Container Registry Basic | ~$5 |
| Firebase phone auth with test numbers | $0 (real SMS is billed per message) |
| **Storage-only setup (items 1–7)** | **~$0–5** |
| **Full staging (items 1–11)** | **~$25–45** |

## 4. Azure integration test procedure

### 4.1 Prerequisites
1. Approval (§7) and the storage-only resources (items 1–7):
   ```
   export AZ_SUBSCRIPTION_ID=<non-production subscription>
   export AZ_STORAGE_ACCOUNT=<e.g. stecohomelystg01>
   export AZ_DEVELOPER_OBJECT_ID=$(az ad signed-in-user show --query id -o tsv)
   deploy/azure/provision_evidence_staging.sh            # review the printed plan
   deploy/azure/provision_evidence_staging.sh --apply    # only after approval
   ```
   Role assignments can take a few minutes to apply.
2. Account checks (expected values in comments):
   ```
   az storage account show -n $AZ_STORAGE_ACCOUNT --query "{publicBlob:allowBlobPublicAccess, sharedKey:allowSharedKeyAccess, tls:minimumTlsVersion, https:enableHttpsTrafficOnly}"
   # {"publicBlob": false, "sharedKey": false, "tls": "TLS1_2", "https": true}
   az storage account management-policy show -n $AZ_STORAGE_ACCOUNT -g rg-ecohomely-staging > policy.json
   python -m app.evidence.ops check-policy policy.json --container evidence --container evidence-it
   # OK: 2 rule(s) act only on raw holding areas and outlast the app.
   ```

### 4.2 Live test from a developer machine (developer identity via `az login`)
```
cd ecohomely_backend
az login
export ECOHOMELY_AZURE_IT=1
export ECOHOMELY_AZURE_IT_ACCOUNT_URL=https://$AZ_STORAGE_ACCOUNT.blob.core.windows.net
export ECOHOMELY_AZURE_IT_CONTAINER=evidence-it
export ECOHOMELY_AZURE_IT_CREDENTIAL=azure_cli
export ECOHOMELY_AZURE_IT_POLICY_FILE=policy.json
.venv/Scripts/python -m pytest tests/test_azure_evidence_live.py -v     # ~3 minutes (two 65 s expiry waits)
```
The API runs in-process on a throwaway SQLite file (no shared database); storage is real.

| Requirement | Test | Expected outcome |
| --- | --- | --- |
| 1. Upload authorization by the backend identity | `test_01_…` (+ §4.3 `azure-smoke` for Managed Identity) | upload link `sp=c, sr=b, spr=https` with `skoid` (user delegation) |
| 2. Real JPEG to the private holding area | `test_02_…` | PUT 201 |
| 3. Validation and processing | `test_02_…` | completion `verified` |
| 4. EXIF/GPS removed | `test_02_…` | original has a GPS IFD; downloaded evidence has no EXIF/ICC |
| 5. Processed evidence stored and verified | `test_02_…`, `test_12_…` | `evidence/{job}/{upload}.jpg`, `image/jpeg`, SHA-256 = DB; integrity check clean |
| 6. Raw removed only after finalisation | `test_02_…`, `test_11_…` | raw gone after `verified`; kept on a failure |
| 7. Read links work and expire | `test_07_…` | 200, then 403 after 65 s |
| 8. Unauthorized access rejected | `test_08_…`, `test_08b_…` | other worker 403/404, no session 401, overwrite 409, upload link can't read 403, anonymous not 200, expired upload link 403 then recovered with the same upload id |
| 9. `mock://` never passes | `test_09_…` | 409 `evidence_not_verifiable` with the real verifier |
| 10. Lifecycle can't delete evidence | `test_10_…` + §4.1 check | policy accepted only if raw prefixes and ≥ 7 days |
| 11. Failures and retry are safe | `test_11_…`, `test_11b_…` | 503, still pending, raw kept, retry verifies; rejected raw quarantined then cleaned, evidence kept |
| 12. Audit records | `test_02_…`, `test_11_…` | exact `evidence_access_log` sequence incl. `incoming_deleted`, `completion_failed`; StorageRead entries in Log Analytics for the SAS download (manual query below) |

Manual log check (allow ~5–15 minutes for ingestion):
```
az monitor log-analytics query -w <workspace customer id> --analytics-query \
  "StorageBlobLogs | where TimeGenerated > ago(1h) | where Uri has 'evidence-it/evidence/' | project TimeGenerated, OperationName, StatusCode, AuthenticationType | take 20"
# expected: GetBlob 200 with AuthenticationType = DelegationSas; no AccountKey entries
```

### 4.3 Managed Identity check inside Azure (needs the staging app tier — approval)
```
az acr create -g rg-ecohomely-staging -n <acr> --sku Basic
az acr build -r <acr> -t ecohomely-api:2.5e .
az containerapp env create -g rg-ecohomely-staging -n cae-ecohomely-staging -l centralindia --logs-workspace-id <id> --logs-workspace-key <key>
az containerapp create -g rg-ecohomely-staging -n ecohomely-api-staging --environment cae-ecohomely-staging \
  --image <acr>.azurecr.io/ecohomely-api:2.5e --user-assigned <identity resource id> --registry-identity <identity resource id> \
  --registry-server <acr>.azurecr.io --ingress external --target-port 8000 --min-replicas 0 --max-replicas 1 \
  --secrets database-url=<value> --env-vars DATABASE_URL=secretref:database-url <the variables of §1>
az containerapp exec -g rg-ecohomely-staging -n ecohomely-api-staging --command "python -m app.evidence.ops azure-smoke"
```
Expected `azure-smoke` output: `"credential": "managed_identity"`, `put_with_link_status` 201,
`overwrite_with_create_only_link_status` 409, `read_with_upload_link_status` 403,
`anonymous_read_status` 401/403/404/409, `read_link_status` 200, `deleted` true, `"ok": true`.
(The Container App also needs `AcrPull` for the identity; migrations as a job:
`alembic upgrade head`.)

## 5. Device test checklist

See the Worker App's `docs/phase2_5e_device_test_checklist.md` (Android and
iOS, staging backend from §4.3).

## 6. Missing code or configuration discovered (and status)

| Gap | Status |
| --- | --- |
| No container image | **Added** `Dockerfile`, `.dockerignore`; built and smoke-tested locally |
| No runnable cleanup / integrity / policy / MI-smoke commands | **Added** `app/evidence/ops.py` (+ tests) |
| Lifecycle rule name collided for two containers in one account | **Fixed**: `<container>-raw-uploads-backstop`; checker accepts several containers |
| No live Azure test | **Added** `tests/test_azure_evidence_live.py` (opt-in, skipped by default; rehearsed against the SDK fake: 10/10) |
| No provisioning script | **Added** `deploy/azure/provision_evidence_staging.sh` (dry run by default) |
| DB TLS not enforced by the app | Configuration: `?sslmode=require` in `DATABASE_URL` (documented) |
| Entra auth for PostgreSQL | Not implemented — password in a secret for staging |
| App-tier IaC (Bicep/Terraform), CI/CD | Not present — commands in §4.3 |
| Scheduling of `cleanup-raw` / `integrity-check` | Not scheduled (Container Apps Jobs proposed) |
| `/health` does not report storage | Not added (would call Azure on each probe); `azure-smoke` covers it |
| Soft delete keeps deleted RAW uploads (may contain GPS) 14 days | Configuration choice to confirm (shorter retention or accept) |
| Staff (Operations / Quality) photo viewer in the Management App | Not built (out of scope; API exists) |

## 7. Approvals and credentials needed from the project owner

1. **Approval to incur charges** for the storage-only setup (§2 items 1–7, ~$0–5/month estimated) and, separately, for the full staging tier (items 8–11, ~$25–45/month estimated).
2. A **non-production Azure subscription** id and an account with **Owner** or **Contributor + User Access Administrator** on the target resource group (role assignments are required).
3. The **region** and confirmation of the resource names (storage account names are global).
4. For staging: a **Firebase staging project** (Android + iOS app registrations, phone auth, test phone numbers) and the **Entra** tenant + staging API app registration (audience, scope) for staff tokens.
5. The **database password** handling decision (Container Apps secret vs Key Vault).
6. Real **Android and iOS devices** (or a device lab) and an iOS signing team for the staging build.
7. Decisions: soft-delete retention for raw uploads; whether staging runs `cleanup-raw` on a schedule.
