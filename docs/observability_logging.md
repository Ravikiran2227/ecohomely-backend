# Observability: request IDs, run IDs and log formats

Instant Cycle 6 WS3 Part A. The plan is in `docs/instant_cycle6_ws3_audit_plan.md` and the delivery report is in `docs/instant_cycle6_ws3_part_a_report.md`.

## Request IDs (`X-Request-ID`)
- **Every HTTP response carries `X-Request-ID`.** That includes CORS preflights, 401/403/404/405/409/422 and unhandled 500 errors.
- **Supplied IDs:** a client or proxy may send its own ID. It is kept when it is 8–128 characters of `A-Z a-z 0-9 . _ : -` starting with a letter or digit. Otherwise a new 32-hex ID replaces it. A malformed value is never logged and never echoed.
- **In the logs:** every log line written while the request is handled carries the same `request_id`.
- **Error bodies are unchanged:** `{"error": {"code", "message", "details"}}`. The ID is only in the header.
- **Browsers:** with `CORS_ALLOWED_ORIGINS` set, browsers may send the header and read it (`Access-Control-Expose-Headers`).
- **Support:** ask the user or client for the `X-Request-ID` of a failing call and search the logs for it.

## Run IDs (scheduler and maintenance commands)
- **Lease-holding runs:** auto-dispatch, notification delivery, offer expiry, alert escalation, payment expiry, evidence cleanup and integrity. Each run has one `run_id` (`run-<32 hex>`).
- **The same value appears in:**
  - the lease (`maintenance_locks`)
  - the printed JSON report (`run_id`)
  - `dispatch_attempts.run_id`
  - every log line of the run
- **Under the scheduler (`python -m app.scheduler run`):**
  - Each task execution gets a new `run_id`. The log lines also carry `task` and `scheduler_instance` (the `sch-…` id printed at startup).
  - Two INFO lines are written per execution: `scheduler task <name> started` and `scheduler task <name> finished: <status> in <ms>ms; next run in <s>s`.
- **Standalone commands** (`python -m app.autodispatch.ops run`, …) generate their own `run_id`.

## `LOG_FORMAT`
| Value | Output |
|---|---|
| `text` (default) | `2026-11-12 10:00:00,123 INFO app.module: message` (the previous format, unchanged), followed by ` [request_id=… run_id=… task=… scheduler_instance=…]` when a context is bound. Uvicorn's own access log stays as it was. |
| `json` | One JSON object per line on stderr. Uvicorn's loggers use it too, and its access log is replaced (see below). |

**JSON fields:**

| Field | Content |
|---|---|
| `time` | UTC, ISO 8601, milliseconds, `Z` |
| `level`, `logger`, `message` | as named |
| `request_id`, `run_id`, `task`, `scheduler_instance` | only when bound |
| `service` | `api`, `scheduler` or `cli` |
| `env` | `APP_ENV` |
| `deployment` | `DEPLOYMENT_ENV`, when set |
| `module`, `function`, `line`, `process`, `thread` | source location |
| `exception` | `{"type", "stack": ["file:line in function", …]}`. Outside production it also has a redacted `message`. **With `APP_ENV=production` an exception message is never logged.** |

- **Access line** (`logger: "app.http"`, JSON mode only): `http_method`, `http_route` (the route **template**, e.g. `/api/v1/worker/jobs/{job_id}`, or `<unmatched>`), `http_status`, `duration_ms` and `request_id`.
- **Never in the access line:** the client address, the raw path or the query string.
- **Scheduler lines** add `event`, `status`, `duration_ms`, `consecutive_failures`, `next_run_in_seconds` and `error_type`.

## Redaction (both formats)
Messages and tracebacks are scrubbed in the formatter. The log record itself is never changed. The scrubber removes:
- `Authorization` values, bearer tokens and JWTs
- the query string of any URL or path (signed-URL `sig=`, `sv=`, …)
- values of credential-like keys: `password`, `secret`, `token`, `otp`, `pepper`, `signature`/`sig`, `razorpay_signature`, `idempotency-key`, `api_key`, …
- IPv4 addresses
- phone numbers (`+` followed by 10–13 digits, or a bare run of 10–13 digits)

Redaction is a safety net. Code must still never log request bodies, headers or tokens.

## Azure Log Analytics (Container Apps)
Console output lands in `ContainerAppConsoleLogs_CL`:

```kusto
ContainerAppConsoleLogs_CL
| where ContainerAppName_s == "<api app>" and Log_s startswith "{"
| extend j = parse_json(Log_s)
| where tostring(j.request_id) == "<X-Request-ID>"
| project TimeGenerated, level = tostring(j.level), logger = tostring(j.logger), message = tostring(j.message)
| order by TimeGenerated asc
```

```kusto
ContainerAppConsoleLogs_CL
| extend j = parse_json(Log_s)
| where tostring(j.run_id) == "<run-…>"          // one scheduler task execution, end to end
```

Verifying this against a real workspace needs the staging environment, which is outside WS3 Part A.
