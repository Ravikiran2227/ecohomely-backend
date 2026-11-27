# Instant scheduler and maintenance jobs on Azure Container Apps (Cycle 5 / D7)

**Prepared only.** No Azure resource was created, no command below was run, and nothing
was deployed. Deploying costs money and requires the Owner's go-ahead. The staging
prerequisites are listed in `docs/instant_cycle5_report.md` §8:
- Container Apps environment
- managed identity
- Key Vault
- registry
- database
- budget alert

## What the Owner approved (D7, 2026-11-12)

| Requirement | Where |
|---|---|
| **One** scheduler application | `scheduler/scheduler.containerapp.json`: a single `Microsoft.App/containerApps` with `activeRevisionsMode: Single`. |
| Min replicas 1, max replicas 1 | `template.scale` is `minReplicas: 1`, `maxReplicas: 1`, with no scale rules. |
| No ingress | `configuration` has no `ingress` block, so the app has no endpoint and no attack surface. |
| Existing intervals unchanged | No `SCHEDULER_*` variable is set, so the defaults stay: dispatch 60 s, offer expiry 60 s, deliver 30 s, escalation 60 s (`app/core/config.py`). |
| Crash lease stays 15 minutes | The code is unchanged: a 5 min task budget plus `LEASE_MARGIN` of 10 min (`app/scheduler/runner.py`). `terminationGracePeriodSeconds: 330` lets SIGTERM finish the current task (≤ 5 min) before the replica stops. |
| Other maintenance tasks remain separate scheduled jobs | `maintenance/maintenance.jobs.json` holds three `Microsoft.App/jobs`; none of them runs inside the scheduler. |

## Scheduler app (`scheduler/scheduler.containerapp.json`)

- **Command:** `python -m app.scheduler run`.
- **Image:** the same image and digest as the API. Both run the same code, and the API's `/ready` and the migration job pin the same Alembic head.
- **How the scheduler is enabled.** The deployment parameter `instantSchedulerEnabled` is the **only** switch:
  - `"false"` (the default) creates **nothing**: the resource has `condition: equals(instantSchedulerEnabled, 'true')`. The flag stays off until the Owner turns it on.
  - `"true"` creates the app. The template itself appends `INSTANT_SCHEDULER_ENABLED=true` to the container's environment. Before that, it removes any `INSTANT_SCHEDULER_ENABLED` entry from `settings` and `keyVaultSecrets`, in any letter case, because pydantic settings read env names case-insensitively. A copied API setting such as `INSTANT_SCHEDULER_ENABLED=false` can therefore never reach the scheduler.

  So whenever the app exists, its process starts with the flag on. It never takes the `exit 2` ("not enabled") path, which a min-1 app would otherwise turn into a permanent restart loop. `tests/test_deploy_scheduler_config.py` evaluates the template's env expression for exactly that.
- **Turning it off.** ARM deployments are incremental, so redeploying with `"false"` does **not** remove an existing app. Stop the scheduler by deleting the app (`az containerapp delete`; not run). Do **not** set the flag to false on the app: the process would exit 2 and restart in a loop. Stopping is safe at any time: SIGTERM finishes the current task, and the leases protect the next start.
- **The API's own flag.** The API sets `INSTANT_SCHEDULER_ENABLED=true` separately, in its own settings, when the Owner wants the staff status route `GET /operations/scheduler` mounted. The scheduler app does not depend on it.
- **Task flags** come from `settings`, identical to the API's:
  - `INSTANT_AUTO_DISPATCH_ENABLED`
  - `INSTANT_NOTIFICATIONS_ENABLED`
  - `INSTANT_ALERT_ESCALATION_ENABLED`

  The template turns none of them on.
- **Production config:** a process with `APP_ENV=production` refuses an incomplete production configuration, exactly like the API. So `settings` and `keyVaultSecrets` must be the API's.
- **Secrets** are Key Vault references only, read through the user-assigned identity (`keyVaultSecrets`: `[{env, secret, keyVaultUrl}]`). No value appears in the template or the parameters.
- **FCM:** with `NOTIFICATION_PROVIDER=fcm`, set `fcmCredentialsKeyVaultUrl`. The service-account JSON is then mounted read-only at `/mnt/fcm/fcm-service-account.json`, and `FCM_CREDENTIALS_FILE` points to it.
- **Probes:** none. The app has no ingress. Liveness is monitored through `scheduler_heartbeats`, read by staff at `GET /operations/scheduler` on the API, which flags a task as `stale`. That route is mounted only when the **API** also has `INSTANT_SCHEDULER_ENABLED=true`.
- **Resources:** 0.25 vCPU and 0.5 GiB by default.

## Maintenance jobs (`maintenance/maintenance.jobs.json`)

Every job has parallelism 1, completion count 1 and retry 0: the next scheduled run is the retry. Each job's own lease prevents overlap; exit 3 means the lease was held.

| Job | Cron (UTC) | Command | replicaTimeout | Deployed when |
|---|---|---|---|---|
| evidence cleanup-raw | `0 * * * *` | `python -m app.evidence.ops cleanup-raw --confirm --batch 500 --max-minutes 15` | 1800 s | `deployEvidenceJobs=true` (default false) |
| evidence integrity-check | `30 21 * * *` (03:00 IST) | `python -m app.evidence.ops integrity-check --resume --limit 5000 --max-minutes 30` | 3600 s | `deployEvidenceJobs=true` (default false) |
| payments expire-unpaid | `expireUnpaidCron`, default `* * * * *` (every minute, Owner-confirmed) | `python -m app.payments.ops expire-unpaid --batch 200 --max-minutes 5 --in-progress-skip-ok` | 900 s (5 min budget + 10 min lease margin) | `deployExpireUnpaid=true` (default false; only with payments on) |

**expire-unpaid every minute.** Starts overlap whenever a run lasts longer than a minute. The lease (unchanged: budget + 10 min) means a second run never processes anything: it reports `status: skipped_locked`, with `lock_state` saying why.

| `lock_state` | Meaning | Exit with `--in-progress-skip-ok` | Execution status |
|---|---|---|---|
| `in_progress` | The holder is within its own 5 min budget. | 0 | Succeeded (normal skip) |
| `released` | The holder finished while this run was looking. | 0 | Succeeded |
| `overdue` | The holder is past its budget but its lease has not expired yet, so it crashed or is stuck. | **3** | **Failed** (genuine) |

All other failures still exit non-zero: 1 for problems or an exception, 2 for payments off. A crashed run is therefore visible as failed executions within 5 minutes. After the lease expires, at most 15 min after the crash, the next run takes the lease over. Without the flag, every skip exits 3, which is the unchanged Cycle 2 behaviour for manual runs.

The values for the two evidence jobs come from `docs/phase2_7_maintenance_operations.md`. The expire-unpaid values come from `docs/instant_cycle2_batch_a_contract.md`.

## Commands (NOT run, need approval and `az login` on the non-production subscription)

```sh
# Preview only (no change):
az deployment group what-if -g <resource-group> \
  --template-file deploy/azure/scheduler/scheduler.containerapp.json \
  --parameters @<your-parameters.json>
az deployment group what-if -g <resource-group> \
  --template-file deploy/azure/maintenance/maintenance.jobs.json \
  --parameters @<your-parameters.json>
# Deploy (creates billable resources; Owner approval and a verified budget alert first):
az deployment group create -g <resource-group> --template-file ... --parameters @...
```

Start from `scheduler/scheduler.parameters.example.json`. Keep real parameter files out of the repository, and never put a secret value in them: only Key Vault URLs belong there.

`tests/test_deploy_scheduler_config.py` checks the templates. It does not check Azure's own template validation (`what-if`), which needs a subscription and was not run.
