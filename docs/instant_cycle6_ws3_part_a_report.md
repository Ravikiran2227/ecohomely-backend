# Instant Cycle 6 – WS3 Part A: Backend Observability – Implementation Report

- **Date:** 2026-11-12
- **Repository:** `C:\Users\sathi\OneDrive\Desktop\instant\ecohomely_backend` (branch `main`, HEAD `b369f1b`, unchanged)
- **Plan:** `docs/instant_cycle6_ws3_audit_plan.md`
- **Owner decisions applied:** O-WS3-1 through O-WS3-7, as approved
- **Operator guide:** `docs/observability_logging.md`

## Status summary

| Item | Result |
|---|---|
| A. Request-ID middleware | **Done**, tested |
| B. Structured JSON logging, redaction, Uvicorn | **Done**, tested |
| C. Scheduler and job run-ID propagation | **Done**, tested |
| D. HSTS and X-Request-ID on HTTP 500 | **Done**, tested |
| Focused and affected test modules | **Pass** (details in §3) |
| Contract gate (clients enforced) | **Pass** |
| Migration head / drift / offline / config / constraints gates | **Pass** |
| **Full PostgreSQL suite** | **INCOMPLETE.** Claude Code's memory-pressure guard stopped it at about 21% (about 745 tests: 0 failed, 10 skipped). It was **not** restarted, per the rule. |
| **PostgreSQL coverage gate (`check_pg_coverage.py`)** | **NOT RUN.** It needs the JUnit XML of a complete suite run. |
| D4 staff audit | **Untouched** |

**Overall: Part A is implemented and verified at module level. Acceptance items 5 (full PostgreSQL suite) and 6 (coverage) remain open until the suite is run alone on a machine with enough free memory (command in §4).**

---

## 1. Files changed

**Source**

| File | Status before | Change |
|---|---|---|
| `app/core/request_context.py` | **new** | Context variables (`request_id`, `run_id`, `task`, `scheduler_instance`); `log_context`; a log-record factory installed at import; `is_valid_request_id` and `new_request_id`; the `with_run_id` decorator; the plain-ASGI `RequestIdMiddleware` with the `app.http` access line |
| `app/core/logging.py` | modified (uncommitted) | Rewritten: idempotent `configure_logging(level, log_format="text", *, service, environment, deployment)`, `TextFormatter`, `JsonFormatter`, `redact()`, a stderr handler with a safe `handleError`, and Uvicorn routing |
| `app/core/config.py` | modified (uncommitted) | `LOG_FORMAT` setting (`text` or `json`, default `text`, case- and space-insensitive) |
| `app/core/errors.py` | tracked | The unhandled-500 handler sets `X-Request-ID` and the configured HSTS header, and logs under the request ID. The body is unchanged. |
| `app/main.py` | modified (uncommitted) | `configure_logging(...)` with format, service, env and deployment; `app.state.hsts_header`; CORS `allow_headers` and `expose_headers` include `X-Request-ID`; `RequestIdMiddleware` added last |
| `app/scheduler/runner.py` | untracked | One `run_id` per task execution, bound with `task` and `scheduler_instance`; INFO start and finish lines; adapters pass the run ID; `run_offer_expiry` uses `with_run_id`; `main` uses `configure_logging` (`service="scheduler"`) |
| `app/autodispatch/ops.py`, `app/notifications/ops.py`, `app/payments/ops.py`, `app/evidence/ops.py` (two runs), `app/alerts/escalation.py` | untracked | `@with_run_id` on each lease-holding run, so the existing lease-holder ID **is** the run ID. CLI `main()` calls `configure_logging` (`service="cli"`). |

**Configuration, deployment and docs**

| File | Change |
|---|---|
| `.env.example` | `LOG_FORMAT=text` with a comment |
| `deploy/azure/scheduler/scheduler.containerapp.json` | Description text only: `LOG_FORMAT` named among the non-secret settings |
| `docs/observability_logging.md` | **new**: operator guide (headers, run IDs, formats, fields, redaction, KQL) |
| `docs/instant_cycle6_ws3_part_a_report.md` | **new**: this report |

**Tests (new)**
- `tests/test_request_id.py` (61 tests)
- `tests/test_logging_format.py` (33 tests)
- `tests/test_scheduler_run_ids.py` (8 tests)

No existing test file was modified.

**No dependency, schema, migration or staff change.** `requirements*.txt`, `constraints.txt`, `alembic/` and `app/staff/` are byte-identical to the Cycle 6 backup.

## 2. Implementation details

### A. Request ID
- **Plain ASGI middleware**, added last in `create_app`, so it is the outermost user middleware. It handles HTTP scopes only; lifespan and websocket scopes pass through.
- **Accepted values:** the first `X-Request-ID` header is kept if it matches `^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$`. That covers UUIDs, 32-hex IDs, Envoy/Azure IDs and W3C trace IDs.
- **Missing or malformed values** are replaced with `uuid4().hex`. A malformed value is never logged or echoed; only a DEBUG note without the value is written.
- **Storage:** the ID is stored in `scope["state"]["request_id"]` (read as `request.state.request_id`) and in a `ContextVar`, which is reset in `finally`. Context variables are per task, so concurrent requests are isolated. Synchronous endpoints inherit the context through the thread pool.
- **Response header:** `X-Request-ID` is set (overwritten) on `http.response.start`.
- **Unhandled exceptions** are answered by Starlette's ServerErrorMiddleware, outside every user middleware. The 500 handler therefore reads `request.state.request_id`, adds the header itself and logs `Unhandled error` under that ID.
- **CORS:** `allow_headers` now also includes `X-Request-ID`, and `expose_headers=["X-Request-ID"]`. This only applies when `CORS_ALLOWED_ORIGINS` is set.
- **Bodies unchanged (O-WS3-1):** error bodies are still `{"error":{"code","message","details"}}`.

### B. Logging
- **Context on every record:** a log-record factory, installed once when `app.core.request_context` is imported, attaches `request_id`, `run_id`, `task` and `scheduler_instance` to every record when it is created. Every handler (Uvicorn's, pytest's, ours) therefore sees them, whether or not `configure_logging` ran.
- **Idempotent handler:** `configure_logging` removes only the handler it installed earlier (marked), installs one handler that resolves `sys.stderr` at emit time, and sets the root level. Repeated `create_app` calls never duplicate lines.
- **`text` (default):** the format string is unchanged (`%(asctime)s %(levelname)s %(name)s: %(message)s`). Lines without context are byte-identical to before. With context, the suffix ` [request_id=… run_id=… task=… scheduler_instance=…]` is appended (O-WS3-2).
- **`json`:** standard library only. Each line is `json.dumps(..., ensure_ascii=True, separators=(",",":"))` with:

  | Field | Content |
  |---|---|
  | `time` | UTC ISO 8601 with milliseconds and `Z` |
  | `level`, `logger`, `message` | |
  | context IDs | when bound |
  | `service` | `api`, `scheduler` or `cli` |
  | `env` | `APP_ENV` |
  | `deployment` | `DEPLOYMENT_ENV`, when set |
  | `module`, `function`, `line`, `process`, `thread` | |
  | structured extras | (`fields`), never overriding reserved keys |
  | `exception` | `{type, stack: [file:line in function]}` |

  A redacted exception `message` is included **only outside production** (O-WS3-4).
- **Uvicorn in JSON mode (O-WS3-3):** `uvicorn` and `uvicorn.error` go through our handler (`propagate=False`). `uvicorn.access` is disabled. The middleware's `app.http` line carries `http_method`, the `http_route` **template** (or `<unmatched>`), `http_status`, `duration_ms` and `request_id`, with no client address, raw path or query string. Text mode leaves Uvicorn untouched, and switching back to text restores Uvicorn's own handlers.
- **Redaction (both formats, in the formatter; records are never modified):**
  - URL and bare-path query strings
  - `Authorization` values (any scheme) and bearer tokens
  - JWTs
  - values of credential-like keys: password, secret, token variants, otp, pepper, signature/sig, razorpay_signature, idempotency key, api_key, account key, SAS
  - IPv4 addresses with optional port
  - phone numbers (`+` and 10–13 digits, or a bare run of 10–13 digits)

  Tracebacks are redacted too.
- **Hardening found during testing:**
  - Python's default `Handler.handleError` prints a failing record's raw arguments, unredacted, to stderr. Our handler overrides it to print only `--- Logging error in <logger> (message omitted) ---`.
  - The text formatter keeps a line with a broken format string but drops its arguments.

### C. Run IDs
- **`with_run_id`** wraps every lease-holding run function: `run_offer_expiry`, `run_auto_dispatch`, `run_deliver`, `run_escalation`, `run_expire_unpaid`, `run_cleanup_raw` and `run_integrity_check`. The run ID is resolved in this order:
  1. an explicit `run_id=` argument
  2. the run ID already bound in the log context
  3. otherwise `new_holder()` (the existing `run-<32 hex>` format)

  The run executes with that ID bound. The function body uses the same value, as before, for the lease (`maintenance_locks`), the JSON report `run_id`, `dispatch_attempts.run_id` and the integrity cursor's `last_run_id`.
- **`Scheduler.run_task`** creates one ID per execution with `new_holder()` and binds it with `task=<name>` and `scheduler_instance=<sch-…>`. It logs INFO `scheduler task <name> started` and `scheduler task <name> finished: <status> in <ms>ms; next run in <s>s`, with structured fields `event`, `status`, `duration_ms`, `consecutive_failures`, `next_run_in_seconds` and `error_type`. The four task adapters pass the bound ID explicitly.
- **Unchanged** (verified by tests):
  - the `TaskRun` signature (so existing custom registries still work)
  - intervals, backoff (`min(interval × 2^failures, 900)`), heartbeat columns and values, statuses
  - `--once` exit codes, standalone CLI report keys and exit codes
- **Tick failures** log with `scheduler_instance`, by exception type only, as before.
- **No schema change.**

### D. HTTP 500 and HSTS (O-WS3-7)
- `create_app` stores `app.state.hsts_header` (`max-age=<n>` or `None`). The 500 handler adds it next to `X-Request-ID`.
- The existing HSTS middleware and the `HSTS_MAX_AGE_SECONDS` validation are unchanged.
- Tested: 200, 401, 404, 422 and 500 under a production app with HSTS (all carry both headers), and no HSTS on a 500 when HSTS isn't configured.

## 3. Test commands and results

All runs used `.venv/Scripts/python -m pytest -q -p no:cacheprovider` (with `PYTHONDONTWRITEBYTECODE=1`), on SQLite unless PostgreSQL is noted.

| Run | Result |
|---|---|
| New: `tests/test_request_id.py tests/test_logging_format.py tests/test_scheduler_run_ids.py` | **102 passed** |
| Affected existing modules, first pass (errors/auth, CORS, M9a, Cycle 3, Cycle 4, maintenance runs, health/routing, config, evidence ops, deploy scheduler, service-area verify, HTTP integration) | **166 passed, 22 skipped** |
| Broad set: every module importing the changed modules, plus request-ID, CORS, M9a, expire-unpaid, Cycle 2 owner decisions, integrity resume, HTTP integration, `test_database`, `test_schema_migration` (includes the in-process Alembic tests) | **601 passed, 73 skipped, 2 failed.** The 2 failures were in the new handleError regression test itself (pytest's capture handler re-raises); the test was fixed and re-run below. |
| New modules after that fix | **102 passed** |
| `tests/contract` with `ECOHOMELY_TEST_POSTGRES_URL`, `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`, `ECOHOMELY_CONTRACT_CLIENTS=C:/Users/sathi/OneDrive/Desktop` | **11 passed** (SQLite and PostgreSQL; client copies identical) |

**Regressions found and fixed during testing (no test weakened):**
1. **`test_expire_unpaid_concurrency::test_the_flag_reaches_the_run`** passes a minimal stub settings object. The new CLI logging helper read `log_level` directly. Fixed in code: the helper falls back to defaults with `getattr`.
2. **Alembic's `fileConfig`** (run in-process by migration tests) leaves a root `StreamHandler` bound to a closed capture stream. My new stderr-asserting tests were sensitive to it. Fixed with an isolating fixture in `test_logging_format.py`. The same investigation found the unredacted `handleError` path, which is now fixed in code (§2B).

**Coverage of the acceptance tests:**

1. **Request ID:**
   - 200, 401, 404, 405, 409, 422 and 500
   - 6 valid and 13 invalid formats; echo of supplied IDs; 8 malformed values replaced and never logged; first-of-several headers
   - 40 concurrent async requests: no sharing or leakage, and the log records match
   - CORS preflight with `x-request-id`, plus the expose header
   - HSTS on 500, and none when not configured
   - unchanged error bodies; log records carry the ID, including the 500 traceback line and the `app.auth.access` "Role denied" line
2. **JSON logging:**
   - every line parses; required fields; newlines and quotes stay on one line
   - text output byte-identical without context, suffix with context
   - repeated `create_app` in both formats leaves exactly one handler
   - a **real Uvicorn server** (factory mode, as in the Dockerfile) in JSON mode: Uvicorn lines are JSON; no `uvicorn.access`; `app.http` shows the route template, status, duration and request ID; no query canaries, phone, `127.0.0.1`, raw path ID or bearer canary in server output
   - 16 redaction cases, both formats including tracebacks
   - production JSON (direct, and via a production app's 500) has the exception type and stack but no message
   - a broken log call never prints raw arguments
3. **Scheduler:**
   - one run ID per execution, the same in the scheduler log lines, the lease holder, the report and `dispatch_attempts.run_id` (real auto-dispatch)
   - the same for offer_expiry, deliver and alert_escalation
   - a failing task's lines (including the exception line) share the ID
   - a new ID per execution; the interval and `next_run_at` unchanged
   - standalone runs make their own distinct IDs; an explicit or bound ID is reused
   - the tick-failure line names the instance; `main --once` exit codes 0/1/2 unchanged
   - the existing Cycle 4 scheduler tests pass untouched

## 4. PostgreSQL suite results

- **Command:**

  ```
  ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e \
  ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1 ECOHOMELY_CONTRACT_CLIENTS=C:/Users/sathi/OneDrive/Desktop \
  python -m pytest -q -p no:cacheprovider -rs --junitxml=<scratch>/pytest-junit.xml -o junit_family=xunit2
  ```

- It ran **alone**. Before starting, I stopped the idle Gradle daemon left by the WS2 worker build (`gradlew --stop`). Free memory at the start was about 4.9 GB of 31.7 GB.
- **Result:** started 17:37. Claude Code's memory-pressure guard stopped it while the session was idle, at **about 21% (about 745 tests), with 0 failures and 10 PostgreSQL-only skips** up to that point. No JUnit file was written and no test process was left behind. The disposable server keeps only `ecohomely_e2e` (no leftover databases).
- **Per the rule, it was not restarted.**
- **To finish (Owner/operator):** close memory-heavy applications, run the command above **alone**, then:

  ```
  python scripts/ci/check_pg_coverage.py <scratch>/pytest-junit.xml --min-tests 2700
  ```

## 5. Coverage results

`scripts/ci/check_pg_coverage.py` was **not run**: it needs the JUnit XML of a complete suite run (§4). **Open.**

## 6. Contract compatibility results

- `tests/contract` with the client check **enforced**: **11 passed** on SQLite and PostgreSQL. All 226 fixtures keep their shape, and the Customer, Worker and Admin copies are byte-identical, so **no fixture regeneration and no client change** was needed.
- `test_error_bodies_are_unchanged` asserts the exact error bodies for the 500, 404 and 409 cases and the key set for 422.
- The request ID is a header only. The fixtures record bodies only.

## 7. Migration and schema verification

| Check | Result |
|---|---|
| `scripts/ci/check_migrations_offline.py` | **OK**: 26 revisions, single head `0026_instant_cycle4`, 1,345 lines of offline SQL |
| Script heads | `['0026_instant_cycle4']`; no `0027` file exists |
| `scripts/ci/check_migration_drift.py --expect-major 16` (its own throwaway database on `:55432`, dropped afterwards) | **NO DRIFT**: upgrade head → 0 differences; downgrade base → 0 application tables; upgrade again → 0 differences |
| `scripts/ci/check_config_profiles.py` | **OK** (development and staging accepted; the two staging misconfigurations refused, as expected) |
| `scripts/ci/check_constraints.py` | **CONSISTENT**: 72 pins, Python 3.12.4 |
| Deployment template | `tests/test_deploy_scheduler_config.py` passes; the template JSON parses |

## 8. Security and redaction evidence

- **Never logged** (each asserted by a test):
  - `Authorization` values and bearer tokens
  - JWTs
  - OTP values (`otp=`, `"otp":`)
  - passwords and the pepper
  - Razorpay signatures and idempotency keys
  - signed-URL signatures and the whole query string (SAS `sv=`/`sig=`)
  - query strings on bare paths
  - IPv4 addresses with port
  - phone numbers
- **The real Uvicorn server in JSON mode** was sent a query string containing a phone number and a `token=` canary, plus an `Authorization: Bearer` canary. None of them, nor the client address or the raw path ID, appears in the server's log output.
- **Malformed request IDs** (including CR/LF and `%0d%0a` injection attempts) are never echoed or logged.
- **Production JSON exceptions** carry the type and stack frames only: no message, and none from chained exceptions.
- **Error-path safety:** the handler's `handleError` never prints record arguments, and the text formatter drops the arguments of a broken format string.
- **Request bodies** are never logged by the new code. The access line has no body, headers, IP, raw path or query.
- **Kept temporarily (O-WS3-6):** the pincode in `service_area/check.py` and the operator subject in `workers/operations_router.py`.

## 9. Remaining risks

1. **Full PostgreSQL suite and coverage gate not completed** (§4, §5). They are the open acceptance items. All module-level and gate evidence is green, but the complete suite is the release gate.
2. **Text mode keeps Uvicorn's own access log** (O-WS3-3 applies to JSON mode). In text mode the client IP and the raw path with its query string are still logged by Uvicorn, as before. Production should use `LOG_FORMAT=json`, or run Uvicorn with `--no-access-log`.
3. **Redaction is pattern-based**, a safety net. It doesn't cover IPv6, emails, names or free-text personal data, and a 10–13-digit non-phone number (for example a Unix timestamp) is masked as well. Code must still never log personal data.
4. **Text-mode exception messages** are still logged (redacted) in every environment. O-WS3-4 covers JSON. Production should use JSON.
5. **In-process Alembic** (`alembic/env.py` → `fileConfig`) replaces the root handlers. A process that ran migrations in-process after `configure_logging` would lose our handler. Production runs migrations as a separate command, so this is not affected today.
6. **Outbound `httpx` calls** (the Razorpay provider) log `HTTP Request: <method> <url>` at INFO. Query strings are redacted, but paths (for example order IDs) remain.
7. **Log Analytics parsing** (`parse_json(Log_s)`) and Envoy's `x-request-id` on Azure Container Apps are verified only locally (format and real Uvicorn). Staging verification is outside Part A.
8. **Log volume:** two INFO lines per scheduler task execution (O-WS3-5), plus one `app.http` line per request in JSON mode.

## 10. D4 / staff audit untouched

There is no `staff_access_events` table, no migration `0027`, and no change to `app/staff/` (models, service, CLI, router) or to staff activation/deactivation. A full-tree hash comparison against `C:\ECOHOMELY_CYCLE6_BACKUP\backend` shows `app/staff/*`, `alembic/**` and `tests/test_worker_staff_identity_migration.py` byte-identical. The staff CLI was deliberately **not** given `configure_logging`, because the D4 restriction covers the CLI. D4 still requires separate Owner approval.

## 11. Repository safety and confirmation

- **Pre-existing uncommitted work is preserved.** A full-tree comparison with the Cycle 6 backup lists only:
  - the 11 edited files (§1)
  - the new `app/core/request_context.py`
  - the 3 new test files
  - the 2 new docs (plus the previously delivered `docs/instant_cycle6_ws3_audit_plan.md`)
- **Root files:** `requirements.txt`, `requirements-dev.txt`, `constraints.txt`, `Dockerfile` and `alembic.ini` are unchanged. `.env.example` changed (documentation line only).
- **No other repository was modified.** The client repositories were read only by the contract comparison. The only other action was stopping my own idle WS2 Gradle daemon (`gradlew --stop`).
- **No git commits, pushes, branches, stash, reset, restore, clean or GitHub setup.** HEAD is still `b369f1b` and the stash list is empty.
- **No dependency change, schema change or migration.**
- **No staging or production deployment.** Databases touched: only the disposable `:55432` (test databases and the drift check's own throwaway database). The shared `:5432` was never used.
- **Stopped after Part A.** Part B (D4) and WS4 were not started.
