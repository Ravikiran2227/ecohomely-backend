# Instant Cycle 6 – WS3 Backend Observability and Staff Audit: Audit and Implementation Plan

- **Date:** 2026-11-12
- **Repository:** `C:\Users\sathi\OneDrive\Desktop\instant\ecohomely_backend` (branch `main`, HEAD `b369f1b`)
- **Status:** **AUDIT AND PLANNING ONLY.** No source, schema, dependency or migration change was made. This document is the only file added.
- **Basis:** `docs/instant_cycle6_readiness_plan.md` §WS3 (lines 373–402), D4 (lines 150–161), and the gap table (lines 302–303).
- **Stack (constraints.txt):** FastAPI 0.142.2, Starlette 1.7.0, Uvicorn 0.54.0, Python 3.12, SQLAlchemy plus Alembic. Current migration head: `0026_instant_cycle4`.

---

## 1. Current architecture and findings

| # | Area | Finding | Evidence |
|---|---|---|---|
| F1 | Logging setup | One function, `configure_logging(level)`, calls `logging.basicConfig(level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")`. There is no handler management, no context fields and no format option. | `app/core/logging.py` |
| F2 | Where it is called | Only from `create_app()`. The scheduler calls its **own** `logging.basicConfig(level=settings.log_level)`, which uses the default `%(levelname)s:%(name)s:%(message)s` format. The ops CLIs (`app/{autodispatch,evidence,notifications,payments}/ops.py`) and `app/staff/cli.py` **never configure logging**, so Python's last-resort handler prints WARNING and above as bare messages. | `app/main.py:200`, `app/scheduler/runner.py:291` |
| F3 | Uvicorn logs | Uvicorn installs its own `uvicorn`, `uvicorn.error` and `uvicorn.access` handlers and text formatters, separate from the root logger. The access line contains the **client IP and the full path including the query string**. | `Dockerfile:85` (`uvicorn … --proxy-headers`), `app/__main__.py` |
| F4 | Request or correlation ID | **None anywhere** in `app/`, tests, deploy files or the three client apps. Nothing reads or returns `X-Request-ID`. | grep of all four repositories |
| F5 | Middleware | (a) An optional HSTS `@app.middleware("http")` (BaseHTTPMiddleware). (b) An optional `CORSMiddleware` with `allow_headers=["Authorization","Content-Type","Idempotency-Key"]` and **no `expose_headers`**. | `app/main.py:270–284` |
| F6 | Error handling | The error body shape is `{"error":{"code","message","details"}}`. There are four handlers: `ApiError`, `RequestValidationError`, `StarletteHTTPException` and `Exception` (500, which logs `logger.exception("Unhandled error")` with the full traceback). | `app/core/errors.py` |
| F7 | 500 responses bypass user middleware | Starlette routes the `Exception` handler through `ServerErrorMiddleware`, the **outermost** layer. A header added by any user middleware, including today's HSTS, is therefore **not** on unhandled-500 responses. The HSTS test only covers 200, 401 and 404. A request-ID header must be set inside the 500 handler as well. | `tests/test_m9a_production_hardening.py:70–74` |
| F8 | Logger inventory | 18 log call sites in total, so the change is contained. See §2. | grep `logger.*(` |
| F9 | Job run IDs exist but are not logged | Every lease-based job already makes `run_id = new_holder()` (`run-<uuid4 hex>`). This value is used as the lease holder, in the printed JSON report and in `dispatch_attempts.run_id` (and `maintenance_cursors.last_run_id`). **No log line carries it.** | `app/maintenance/lock.py:19`; `autodispatch/ops.py:36`, `notifications/ops.py:40`, `evidence/ops.py:137,175`, `alerts/escalation.py:95`, `scheduler/runner.py:56` |
| F10 | Scheduler | `Scheduler(instance_id="sch-<hex12>")` runs four tasks with heartbeats in `scheduler_heartbeats` and backoff `min(interval×2^failures, 900)`. The scheduler run has **no per-run id**. The task's own `run_id` is created inside each `run_*` function and is not visible to the scheduler's logs. | `app/scheduler/runner.py` |
| F11 | Staff grants | `grant_role` inserts a `staff_role_grants` row. `granted_by` is free text, and the CLI `--by` is required. `revoke_role` **hard-deletes** the grant (`db.delete(grant)`), and the CLI `revoke` takes **no** `--by` or reason. `activate`/`deactivate` flip `staff_members.active` with no record. `upsert_staff_member` silently renames `display_name`. After a revoke, **nothing** shows who held the role, who removed it, or when. | `app/staff/service.py:51–68`, `app/staff/cli.py` |
| F12 | Audit pattern available | 0023 added the `ecohomely_refuse_audit_change()` PostgreSQL trigger function and SQLite BEFORE UPDATE/DELETE triggers. 0026 reused them for `worker_status_events` (actor_id, reason, created_at, `CHECK` that a deactivation has a reason) and refuses a downgrade while rows exist or when offline. | `alembic/versions/0023_*.py`, `0026_*.py`, `app/activation/models.py` |
| F13 | Contract fixtures | 226 JSON fixtures, including 19 `error.*` responses, record **bodies only, not headers**. They are mirrored into the Customer, Worker and Admin repositories (`tests/contract/export.py`). An extra key in an error body fails the shape check, so the fixtures would have to be regenerated and copied into all three client repositories. | `tests/contract/test_api_contract_fixtures.py` |
| F14 | Client parsing | Worker and Customer Dart clients read `body['error']['code'/'message'/'details']` by key, so an extra key is tolerated at runtime. Only the fixture shape tests would fail. | `worker_api_client.dart:179`, `customer_api_client.dart` |
| F15 | Personal data already in logs today | (a) `app.auth.access` "Role denied: principal=staff:<id>" (an internal id, acceptable). (b) `app.evidence.access` "Signed read denied: actor=…" (internal ids). (c) `workers/operations_router.py:118,130` logs worker id and operator subject. (d) `service_area/check.py:79` logs a **pincode** (quasi-location). (e) `logger.exception(...)` tracebacks include the **exception message**, which may hold personal data or token fragments. `notifications/ops.py:66` deliberately keeps only the type in its report, but its `logger.exception` still logs the message. (f) The Uvicorn access log has the client IP and query string. | as cited |
| F16 | Settings | `Settings` is pydantic-settings (`.env`, `hide_input_in_errors=True`). `log_level` is `Literal` and upper-cased. There is no `log_format`. `.env.example:15` has `LOG_LEVEL=INFO`. | `app/core/config.py:31,281` |
| F17 | Uncommitted work | The repository has 234 uncommitted or untracked status entries. All WS3 files listed in §7 must be edited in place, preserving those changes. | `git status` |

## 2. Existing logging behaviour

| Process | Configured by | Format | Destination |
|---|---|---|---|
| API (`uvicorn app.main:create_app --factory`) | `configure_logging` → `basicConfig` | `%(asctime)s %(levelname)s %(name)s: %(message)s` | stderr (root handler) |
| API access lines | Uvicorn's own config | `INFO:     <ip>:<port> - "GET /path?query HTTP/1.1" 200` | stdout |
| Scheduler (`python -m app.scheduler run`) | `basicConfig(level)` in `runner.main` | `LEVEL:name:message` | stderr. The report and status `print()` lines go to stdout. |
| Ops CLIs, staff CLI | nothing | last-resort handler, WARNING and above, bare message | stderr. JSON reports are `print(json.dumps(..., indent=2))` to stdout. |

The 18 call sites are:
- `main.py` (3)
- `errors.py` (1, exception)
- `db/session.py` (1)
- `evidence/service.py` (4, two of them on the access logger)
- `auth/dev_actors.py` (1, access logger)
- `notifications/ops.py` (1, exception)
- `scheduler/runner.py` (2)
- `service_area/check.py` (2)
- `workers/operations_router.py` (2)

None logs headers, tokens, request bodies or `Authorization`. Existing code already follows "type only" for errors in reports and heartbeats (`last_error_type`).

## 3. Request ID implementation design (A)

**Component:** a new `app/core/request_context.py` holding:
- `request_id_var: ContextVar[str | None]`
- `REQUEST_ID_HEADER = "X-Request-ID"`
- `is_valid_request_id(value) -> bool`
- `new_request_id() -> str` (`uuid4().hex`, 32 lowercase hex characters)
- a **pure ASGI** class `RequestIdMiddleware`. It is not `BaseHTTPMiddleware`, which in Starlette mishandles contextvars and streaming.

**Behaviour:**
1. For `http` scopes only, read the incoming `x-request-id`. If it is valid, keep it. If it is missing, generate one. If it is invalid, **replace it with a generated id** rather than rejecting the request, so no client can be broken. The replacement is counted at DEBUG level without logging the supplied value.
2. Validation: `^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$`. This means 8 to 128 printable characters with no spaces, CR/LF, quotes, `%`, `/` or unicode. That blocks header and log injection, and still accepts UUIDs (with or without hyphens), Azure/Envoy ids and W3C trace-id hex. If several header values arrive, use the first.
3. Store the id in `scope["state"]["request_id"]`, so handlers can read it as `request.state.request_id`, and set `request_id_var` for the duration of the call. Reset it in `finally`.
4. Wrap `send`. On `http.response.start`, **set** `x-request-id`, overwriting any value a route might have set.
5. Register it as the **last** `add_middleware` call in `create_app`, making it the outermost user middleware, so CORS preflights, HSTS and every handled error carry the header.
6. **F7 gap:** in `_unhandled_handler`, read `request.state.request_id` and add the header to the 500 `JSONResponse` explicitly. Recommended, in the same change: also add the HSTS header there, to close the existing HSTS-on-500 gap. This needs an Owner nod, because it touches M9a behaviour (decision O-WS3-7).
7. **CORS:** add `expose_headers=["X-Request-ID"]` so the Management SPA can read it, and add `"X-Request-ID"` to `allow_headers` so browser clients may send one. This only applies when `CORS_ORIGINS` is set.
8. **Logs:** a `RequestContextFilter` on the handler injects `record.request_id` (and `run_id`, `task`, `scheduler_instance` from §5) from the contextvars into **every** record, without changing the 18 call sites.
9. **Access line:** optionally, the middleware emits one `app.http` INFO line per request with method, the **route template** (for example `/api/v1/worker/jobs/{job_id}`, not the raw path with ids or query string), status, `duration_ms` and request_id. This is decision O-WS3-3.
10. **Error bodies:** **header only by default.** A `request_id` key inside `error{}` would change all 19 `error.*` fixture shapes, and the fixtures and all three client repositories would have to be regenerated. That is listed as Owner decision O-WS3-1, and it is not needed for traceability, because the header is present on every error response.

**Not in scope:** W3C `traceparent` and OpenTelemetry. The design leaves room to add them later.

## 4. JSON logging implementation design (B)

1. **Setting:** `log_format: Literal["text","json"] = "text"`, read from env `LOG_FORMAT`, lower-cased by a `field_validator` like `_upper_log_level`. An unknown value fails startup. The default is unchanged, and it is added to `.env.example` and to the scheduler deploy parameter description.
2. **`configure_logging(level, fmt="text")`** (backward-compatible signature):
   - **Idempotent:** it removes only the handler it installed earlier, marked with an attribute, then installs one `StreamHandler(sys.stderr)` on the root logger with `RequestContextFilter` and `RedactionFilter`. Today, `create_app` is called many times in tests and `basicConfig` is silently a no-op after the first call. The new version must not stack handlers.
   - **text:** exactly today's format. The context fields are appended **only when present**: `… name: message [request_id=… run_id=…]`. With no context, the output is byte-identical to today's. Whether to append them at all is decision O-WS3-2 (recommended: yes).
   - **json:** a `JsonFormatter` built only on the standard library (no new dependency; `python-json-logger` is **not** introduced). It writes one object per line via `json.dumps(..., ensure_ascii=True, default=str, separators=(",",":"))`.
3. **JSON fields:**

   | Field | Content |
   |---|---|
   | `time` | ISO 8601 UTC with ms and `Z` |
   | `level` | level name |
   | `logger` | logger name |
   | `message` | `record.getMessage()` |
   | `request_id`, `run_id`, `task`, `scheduler_instance` | only when set |
   | `module`, `function`, `line` | source location |
   | `process`, `thread` | |
   | `service` | `api`, `scheduler` or `cli`, passed by the caller |
   | `env` | `APP_ENV` |
   | `exception` | `{"type": ..., "stack": [...]}`. Frames and type only; the exception **message** is subject to O-WS3-4. |

   Reserved keys are never overwritten by `extra=`. `extra` values that can't be serialised are converted with `str`.
4. **Uvicorn:** in JSON mode, `configure_logging` re-points `uvicorn` and `uvicorn.error` to the same handler (`propagate=False`), so the stream stays valid JSON. `uvicorn.access` is **disabled** in JSON mode and replaced by the `app.http` line from §3.9, which drops the client IP and query string. In text mode Uvicorn stays untouched. This is decision O-WS3-3.
5. **Azure Log Analytics:**
   - Container Apps collects stdout and stderr into `ContainerAppConsoleLogs_CL` (`Log_s`).
   - One JSON object per line, with no embedded raw newlines (`json.dumps` escapes them), parses with `parse_json(Log_s)` in KQL.
   - Field names are flat snake_case, so they don't collide with Log Analytics' own columns.
   - The plan includes sample KQL for the runbook: `| where Log_s startswith "{" | extend j=parse_json(Log_s) | where j.request_id == "<id>"`.
   - Verification on a real workspace needs staging (G-staging), so local tests only prove that every line parses.
6. **Other processes:** `app/scheduler/runner.py` replaces its `basicConfig` with `configure_logging(settings.log_level, settings.log_format, service="scheduler")`. The four ops CLIs and the staff CLI call it in `main()` with `service="cli"`. Their stdout JSON reports stay unchanged, and logs keep going to stderr.

## 5. Scheduler and job run ID design (C)

**Goal:** every log line of one task execution carries **one** `run_id`, and that value equals the lease holder, the printed report `run_id` and `dispatch_attempts.run_id`. Intervals, backoff, leases, heartbeats and exit codes are unchanged.

1. `request_context.py` also defines the contextvars `run_id_var`, `task_var` and `scheduler_instance_var`, and a context manager `log_context(**fields)` that sets and resets them.
2. The `run_*` functions (`run_offer_expiry`, `run_auto_dispatch`, `run_deliver`, `run_escalation`, `run_cleanup_raw`, `run_integrity_check`, and the payments ops run) gain an **optional keyword** `run_id: str | None = None`. The default is `new_holder()`, so a standalone CLI behaves exactly as today. The body is wrapped in `with log_context(run_id=run_id)`.
3. `Scheduler.run_task` generates `run_id = new_holder()` (same `run-<hex>` format), wraps the call in `with log_context(run_id=run_id, task=task.name, scheduler_instance=self.instance_id)`, and passes `run_id` to the task.
   - The `TaskRun` signature becomes `(database, settings, clock, run_id)`.
   - The four `_offer_expiry`/`_auto_dispatch`/`_deliver`/`_alert_escalation` adapters forward it. Test registries with custom `Task`s are updated.
   - It logs one INFO `scheduler task started` line and one `scheduler task finished status=<…> duration_ms=<…> next_run_in=<s>` line. Both are new INFO lines, so the default INFO output grows by two lines per task run (decision O-WS3-5).
4. `run_forever` binds `scheduler_instance` for the tick-failure line. `instance_id` is also printed in the existing startup `print()`.
5. **No schema change:** heartbeats keep their columns. Optionally storing `last_run_id` on `scheduler_heartbeats` would need a migration and is **not** proposed.
6. `dispatch_attempts.run_id` (`String(64)`) already fits `run-` plus 32 hex characters (36 characters).

## 6. Staff audit design (D, PLANNING ONLY; requires Owner approval D4)

> **Nothing in this section is implemented.** There is no migration 0027 and no change to `app/staff/*` or the schema, as instructed.

**Current gaps:** see F11.
- Revocation leaves no record at all.
- A grant's `granted_by` is free text, and the row disappears on revocation.
- activate/deactivate (the kill switch) and display-name changes are unrecorded.
- The CLI cannot identify the operator for `revoke`, `activate` or `deactivate`.

**Proposed table `staff_access_events`** (append-only, migration `0027_staff_access_audit`):

| Column | Type | Rule |
|---|---|---|
| `id` | Integer PK autoincrement | |
| `staff_id` | String(64), FK `staff_members.id` **ON DELETE RESTRICT** | Keeps the audit even if a member delete is ever added. Note that `staff_role_grants` cascades. |
| `event_type` | String(24) | CHECK in (`role_granted`, `role_revoked`, plus, if approved, `member_created`, `member_activated`, `member_deactivated`, `member_renamed`) |
| `role` | String(32) NULL | CHECK role valid. NOT NULL for `role_*` events. |
| `actor` | String(200) NOT NULL | Who performed it (see O-D4-2) |
| `reason` | Text NULL | CHECK NOT NULL for `role_revoked` and `member_deactivated` (O-D4-3) |
| `source` | String(16) NOT NULL default `cli` | Future-proofing (HTTP admin routes are not planned) |
| `created_at` | DateTime(tz) NOT NULL | Server clock at write time |

- Index on `(staff_id, id)`.
- Append-only enforcement reuses the 0023 PostgreSQL function `ecohomely_refuse_audit_change()` (row trigger plus TRUNCATE trigger) and the SQLite BEFORE UPDATE/DELETE triggers, exactly as 0026 does.
- **Downgrade** is refused while the table has rows, and always offline (the 0026 pattern).

**Service and CLI changes (later, after approval):**
- `grant_role(db, member, role, granted_by, *, reason=None)` adds a `role_granted` event **only when a grant is created**. `revoke_role(db, member, role, *, actor, reason)` adds a `role_revoked` event **only when a grant is deleted**. No-ops write nothing, so both stay idempotent and keep returning `bool` as today.
- The event is written in the same transaction as the grant change (the CLI already uses `session.begin()`), so either both happen or neither does.
- CLI: `revoke` gains required `--by` and `--reason`; `grant` gains `--reason` (O-D4-3). If approved, `activate`/`deactivate` gain `--by`/`--reason` and write member events.
- `list` could show the last event per grant. That is optional.
- The hard delete of `staff_role_grants` stays, so `resolve_staff` is unchanged. Current state lives in the grants table; history lives in the event table. The alternative, a soft delete with `revoked_at`, would change every role lookup and is not recommended.
- **Backfill** (O-D4-4): one `role_granted` event per existing grant (`actor=granted_by`, `created_at=grant.created_at`, `reason='backfilled by 0027'`), so history is complete from day one.
- A log line `staff access changed` is written at INFO with staff_id, event and role only. It contains no tenant or object id and no display name.

**Required records:** the actor (who), the action (event_type plus role), the target (staff_id), the timestamp (created_at, server UTC), and the reason (mandatory for revocation and deactivation if O-D4-3 is approved).

## 7. Exact files expected to change

**A–C (observability).** No migration, no dependency.

| File | Change |
|---|---|
| `app/core/request_context.py` | **new**: contextvars, `log_context`, request-id validation and generation, `RequestIdMiddleware` |
| `app/core/logging.py` | idempotent `configure_logging(level, fmt="text", service="api")`, `RequestContextFilter`, `RedactionFilter`, `JsonFormatter`, Uvicorn wiring |
| `app/core/config.py` | `log_format` setting and validator |
| `app/core/errors.py` | the 500 handler sets `X-Request-ID` (and HSTS, if O-WS3-7) from `request.state` |
| `app/main.py` | pass `log_format`; add `RequestIdMiddleware` last; CORS `expose_headers`/`allow_headers` |
| `app/scheduler/runner.py` | `configure_logging`; per-execution run_id; `log_context`; `TaskRun` gains run_id; start/finish lines |
| `app/autodispatch/ops.py`, `app/notifications/ops.py`, `app/evidence/ops.py`, `app/payments/ops.py`, `app/alerts/escalation.py` | optional `run_id=` kwarg; `log_context`; `configure_logging` in each `main()` |
| `app/staff/cli.py` | **only** the `configure_logging` call. If D4 is not approved, even this is deferred, because the D4 restriction forbids touching the CLI. Recommended: defer. |
| `.env.example` | `LOG_FORMAT=text` |
| `deploy/azure/scheduler/scheduler.containerapp.json` | description text only (mention `LOG_FORMAT`) |
| `docs/` | runbook section with KQL examples and the header contract note. The clients' `worker_api_contract.md` lives in other repositories and is not changed. |
| tests | new `tests/test_request_id.py`, `tests/test_logging_format.py`, `tests/test_scheduler_run_ids.py`; edits to `tests/test_instant_cycle4.py` (custom Task registries), `tests/test_cors.py` (expose header), `tests/test_m9a_production_hardening.py` (500 path) |

**D (only after D4 approval):** `app/staff/models.py`, `app/staff/service.py`, `app/staff/cli.py`, `app/db/models.py` (model registration, if needed), `alembic/versions/0027_staff_access_audit.py`, `tests/test_database.py:105–106` and `tests/test_readiness.py:49` (head becomes 0027), `tests/test_worker_staff_identity_migration.py` (CLI flags), plus new `tests/test_staff_access_audit.py` and `tests/test_migration_0027_staff_audit.py`.

## 8. Database migration proposal

- **A–C: none.**
- **D: `0027_staff_access_audit`** (revises `0026_instant_cycle4`) as in §6.
  - It is additive: one new table, its index and triggers. No existing column or row changes, apart from the optional backfill INSERTs.
  - The downgrade is guarded (the 0026 pattern).
  - It must pass the existing drift test (`tests/test_schema_migration.py`), offline SQL generation, and up/down on SQLite and the disposable PostgreSQL (:55432 only).
  - It is **not created** in this task.

## 9. API contract compatibility risks

| Risk | Impact | Mitigation |
|---|---|---|
| New response header `X-Request-ID` | None for the Dart and React clients, which ignore unknown headers. Fixtures don't record headers. | none needed |
| `request_id` inside error bodies | Breaks the shape of 19 `error.*` fixtures, and the fixtures plus all three client copies would need regenerating | **Don't do it by default** (O-WS3-1). The header gives the same traceability. |
| Supplied invalid id is replaced, not rejected | No new 4xx can occur | by design |
| CORS `expose_headers` / `allow_headers` | Additive. A preflight carrying `X-Request-ID` would be refused today. | add to the list; `test_cors.py` asserts it |
| Middleware order | Starlette applies the last added middleware first. A wrong order would miss preflight or HSTS responses. | Tests on 200, 401, 404, 422, 500, the CORS preflight and the HSTS path |
| 500 handler bypasses middleware (F7) | The header would be missing on unhandled errors | set it in the handler. Test with `raise_server_exceptions=False`. |
| Text log format change | Any log-scraping that depends on the exact text format | context suffix only when present (O-WS3-2) |
| Uvicorn access log disabled in JSON mode | Dashboards built on Uvicorn access lines | JSON mode only; replaced by `app.http` |
| `TaskRun` signature | Custom test registries | update the tests. Production adapters are internal. |
| `run_id` kwarg on `run_*` | none, because it is optional | |
| Staff CLI new required flags (D) | Admin runbooks and scripts must pass `--by`/`--reason` | docs plus a clear argparse error |

## 10. Security and privacy considerations

1. **Never logged:** the `Authorization` header, bearer tokens, Firebase or Entra tokens, OTPs or OTP pepper, payment secrets or signatures, signed upload or read URLs, request or response bodies, the client IP (in JSON mode) and query strings.
2. **`RedactionFilter`** (defence in depth, both formats) masks, in `msg` and string args: `Bearer <…>`, JWT-shaped strings (`eyJ…\.…\.…`), `sig=`/`signature=`/`sv=…&sig` SAS fragments, `Idempotency-Key` values, and 10–13-digit phone-number patterns. It runs after `getMessage()` and before formatting. It is tested with `caplog`.
3. **Request ids** are opaque random values (uuid4) or validated client values. They are never derived from user data, and a supplied invalid value is never logged.
4. **Exception messages** may carry personal data. JSON mode logs the exception type and stack frames, and whether to keep the message is O-WS3-4 (recommended: keep the type and frames, drop the message in production). Text mode is unchanged.
5. **Existing quasi-personal fields:** the pincode in `service_area/check.py` and the operator subject in `workers/operations_router.py` stay as they are (out of scope) and are listed for the Owner (O-WS3-6).
6. **Header and log injection** are prevented by the strict id charset. JSON escaping prevents line injection.
7. **Staff audit (D):** the actor is free text today, so it is non-repudiable only to the degree the operator's identity is controlled. O-D4-2 asks whether to require the admin's own Entra object id instead.

## 11. Detailed test plan

**A. Request id** (`tests/test_request_id.py`, SQLite, plus PostgreSQL where the app fixture already parametrises)
- A generated id is present on 200 (`/health`), 401, 403, 404, 405, 422 (validation), `ApiError` 409, and an unhandled 500 (a test route that raises, with `raise_server_exceptions=False`).
- A valid supplied id is echoed exactly: UUID with and without hyphens, a 128-character value, Envoy-style values.
- Invalid supplied ids are replaced by a fresh 32-hex id. Cases: empty, 7 characters, 129 characters, spaces, CR/LF, unicode, `%0d%0a`, quotes, two header values. In each case the supplied value never appears in the logs.
- Each request gets a distinct id. Concurrent requests (threads or anyio) don't leak ids into each other.
- With CORS on, the preflight carries the id and `access-control-expose-headers` includes `X-Request-ID`. A preflight requesting `X-Request-ID` is allowed.
- HSTS still appears on every response (plus 500, if O-WS3-7).
- `caplog`: every record emitted during a request (including `app.auth.access` "Role denied" and the 500 traceback) has `request_id` equal to the response header. Records outside requests have none.
- Error bodies are unchanged. The contract fixture suite passes with **no regeneration**.

**B. JSON logging** (`tests/test_logging_format.py`)
- The default `text` output is byte-identical to today's format for a record without context.
- With `LOG_FORMAT=json`, each line is one `json.loads`-able object with the required keys. Exceptions produce an `exception` object. Unicode, newlines and quotes stay on one line.
- An invalid `LOG_FORMAT` makes `Settings` raise. The value is case-insensitive.
- Idempotency: calling `create_app` three times leaves exactly one handler and no duplicate lines.
- Uvicorn loggers produce JSON in JSON mode, and the access logger is silenced.
- **Secrets never appear:** requests with `Authorization: Bearer <canary>`, a JWT canary, a SAS `sig=` canary and a phone canary, in headers, the query string and a logged exception message. The canaries are asserted absent from all captured text and JSON output.

**C. Run ids** (`tests/test_scheduler_run_ids.py`, plus updates to `test_instant_cycle4.py`)
- `Scheduler.run_task` uses one run_id per execution. Every log record during the task (including a `logger.exception` from a failing task) carries it, along with `task` and `scheduler_instance`. That run_id equals the task report's `run_id`, the lease holder (observe `maintenance_locks` during the run with a fake task) and `dispatch_attempts.run_id` (auto-dispatch, SQLite and PostgreSQL).
- Two executions get different ids. The context is cleared after the task.
- Intervals, backoff, `next_run_at`, heartbeat columns, exit codes and `--once` output are unchanged, so the existing Cycle 4 scheduler tests pass untouched apart from registry signatures.
- Standalone ops CLIs still print the same report keys, with a new run_id per run.

**D (after approval only):** service and CLI unit tests on SQLite and PostgreSQL.
- A grant writes exactly one event; a repeat grant writes none. A revoke writes one event with actor and reason; a repeat revoke writes none.
- A missing `--reason` or `--by` is an argparse error with exit code 2.
- UPDATE, DELETE and TRUNCATE on events are refused (PostgreSQL), and UPDATE and DELETE (SQLite).
- The grant and its event are atomic (inject a failure and expect no grant and no event).
- Migration up/down, the downgrade refused with rows, an offline downgrade refused, drift, and the head tests.

**Gates (the same as previous cycles):**
- `ruff`/`mypy` as configured, and the full suite **alone** on the disposable PostgreSQL :55432 (25–30 min, logged to a file).
- The coverage gate.
- The contract fixtures with `ECOHOMELY_REQUIRE_CONTRACT_CLIENTS=1`. They must be unchanged.
- `python -m app.core.config_check` and the deploy template tests (`test_deploy_scheduler_config.py`).

## 12. Execution sequence

1. **G2-B instruction for A–C** (this plan approved) and decisions O-WS3-1…7.
2. Record a baseline: `git status`, plus hashes of the files to be touched.
3. A1: `request_context.py` plus the middleware, its tests, and wiring in `main.py`/`errors.py`/CORS.
4. B1: `log_format` setting, `configure_logging` rewrite (text first, byte-identical), filters, JSON formatter, Uvicorn wiring, tests.
5. C1: contextvars in the scheduler and ops, `run_id` pass-through, scheduler tests.
6. Docs: runbook, KQL and `.env.example`.
7. Full gates (§11). Report `docs/instant_cycle6_ws3_report.md`.
8. **Separately, after Owner approval of D4:** migration 0027, staff service and CLI, D tests, migration gates, a head bump in `test_database`/`test_readiness`, and its own report.
9. Staging verification (outside WS3): KQL query by request_id against the real Log Analytics workspace.

## 13. Rollback approach

- **A–C:** code only, no schema. Rollback means reverting the listed files to their pre-WS3 content, using the baseline hashes or a pre-change copy, because there are no commits. `LOG_FORMAT` defaults to `text`, so leaving it unset is the instant operational fallback. Request-id header removal is harmless to clients.
- **D:** `alembic downgrade 0026_instant_cycle4` is **refused by design** once audit rows exist. Rolling back after real use means keeping the table and reverting only the code. Before any audit rows exist, the guarded downgrade drops the triggers and the table. Production rollback follows the existing Phase 2.9 migration runbook.

## 14. Owner decisions required

| Id | Decision | Recommendation |
|---|---|---|
| **O-WS3-1** | Add `request_id` to error **bodies**? Doing so needs fixture regeneration and copies into the Customer, Worker and Admin repositories. | **No.** Header only. |
| **O-WS3-2** | Append `[request_id=… run_id=…]` to the default **text** format when present? | **Yes.** Output without context stays byte-identical. |
| **O-WS3-3** | JSON mode: replace the Uvicorn access log (IP and query string) with an app access line (route template, status, duration, request_id)? Should text mode keep the Uvicorn access log? | **Yes**, and keep text unchanged |
| **O-WS3-4** | JSON mode: log exception **messages**, or type and stack only? | Type and stack only in production; the message only in development and test |
| **O-WS3-5** | New INFO scheduler start/finish lines per task run (log volume about 2 lines per task interval) | Yes |
| **O-WS3-6** | Existing quasi-personal fields in logs: the pincode (`service_area/check.py:79`) and the operator subject (`workers/operations_router.py:118,130`). Change them or keep them? | Keep (out of scope); review in a later privacy pass |
| **O-WS3-7** | Also add the HSTS header on unhandled 500 responses (closes the latent M9a gap F7)? | Yes |
| **D4 / O-D4-1** | Approve the staff access audit (table, migration 0027, service and CLI changes) | Yes (Cycle 5 recommendation) |
| **O-D4-2** | Actor identity: free text (as `--by` today), or the administrator's own Entra object id, or the OS user? | Required free text now; Entra oid when an admin UI exists |
| **O-D4-3** | Reason mandatory for revoke (and deactivate)? Optional for grant? | Mandatory for revoke and deactivate; optional for grant |
| **O-D4-4** | Backfill one `role_granted` event per existing grant? | Yes |
| **O-D4-5** | Also audit activate/deactivate and display-name changes? | Yes (same table, same migration) |
| **O-D4-6** | Keep the hard delete of grant rows plus an event log (recommended), or switch to soft delete? | Keep the hard delete |

## 15. Estimated implementation complexity

| Item | Size | Main effort / risk |
|---|---|---|
| A Request id | **S–M** (about 150 lines plus about 250 lines of tests) | Middleware order and the 500 path (F7). Contextvar isolation tests. |
| B JSON logging | **M** (about 200 lines plus about 250 lines of tests) | Idempotent handler management under repeated `create_app`; Uvicorn logger wiring; redaction canaries |
| C Run ids | **S–M** (about 100 lines across 6 modules plus tests) | `TaskRun` signature ripple into the Cycle 4 tests |
| D Staff audit (after approval) | **M** (model, migration with triggers and guarded downgrade, service, CLI, about 300 lines of tests) | Append-only triggers on both dialects, backfill, head bump |
| Gates | about 1 hour of wall time | Full PostgreSQL suite (25–30 min, run alone) plus the contract check with all clients |

A–C can be delivered together in one session. D is a separate change set after D4.

---

### Audit confirmation
- Files read only. The **only** file created is `docs/instant_cycle6_ws3_audit_plan.md`.
- No source, test, schema, dependency or migration change. No database was touched; nothing connected to the shared :5432 or the disposable :55432.
- No git commits, pushes, branches, stash, reset, restore or clean. No deployments. The other repositories were read for client-compatibility checks only and were not modified.
