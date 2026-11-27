"""Instant Cycle 6 WS3 Part A: request and run context for logs
(docs/instant_cycle6_ws3_audit_plan.md §3, §5).

- `RequestIdMiddleware` (plain ASGI): every HTTP response carries
  `X-Request-ID`. A well-formed supplied id is kept; a missing or malformed
  one is replaced by a fresh id. A malformed value is never logged and never
  echoed. Response BODIES are unchanged (O-WS3-1).
- Context variables (`request_id`, `run_id`, `task`, `scheduler_instance`)
  are attached to every log record when it is created (`app/core/logging.py`),
  so each request's / run's log lines share one id. Context variables are per
  task, so concurrent requests never see each other's id.
- `with_run_id`: the scheduled / maintenance runs reuse their existing lease
  holder id (`run-<hex>`, `app.maintenance.lock.new_holder`) as THE run id —
  the same value in the lease, the JSON report, `dispatch_attempts.run_id`
  and the log lines. Under the scheduler it is the scheduler's run id.
"""

import functools
import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar
from uuid import uuid4

REQUEST_ID_HEADER = "X-Request-ID"
_HEADER_KEY = b"x-request-id"
# 8-128 characters, a letter or digit first, then letters, digits and . _ : -
# (UUIDs with or without hyphens, Envoy / Azure ids, W3C trace ids). No
# spaces, CR/LF, quotes, `%` or `/`: nothing that could inject a header or a
# log line.
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")

request_id_var: ContextVar[str | None] = ContextVar("ecohomely_request_id", default=None)
run_id_var: ContextVar[str | None] = ContextVar("ecohomely_run_id", default=None)
task_var: ContextVar[str | None] = ContextVar("ecohomely_task", default=None)
scheduler_instance_var: ContextVar[str | None] = ContextVar("ecohomely_scheduler_instance", default=None)

CONTEXT_VARS: dict[str, ContextVar[str | None]] = {
    "request_id": request_id_var,
    "run_id": run_id_var,
    "task": task_var,
    "scheduler_instance": scheduler_instance_var,
}
CONTEXT_FIELDS = tuple(CONTEXT_VARS)

access_logger = logging.getLogger("app.http")
logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])


def is_valid_request_id(value: object) -> bool:
    return isinstance(value, str) and _VALID_REQUEST_ID.fullmatch(value) is not None


def new_request_id() -> str:
    return uuid4().hex


def current_context() -> dict[str, str]:
    """The context fields set right now (only those with a value)."""
    return {name: value for name, var in CONTEXT_VARS.items() if (value := var.get())}


@contextmanager
def log_context(**fields: str | None) -> Iterator[None]:
    """Bind context fields (`request_id`, `run_id`, `task`, `scheduler_instance`)
    for the duration of the block; the previous values come back afterwards."""
    unknown = set(fields) - set(CONTEXT_VARS)
    if unknown:
        raise ValueError(f"unknown log context field(s): {', '.join(sorted(unknown))}")
    tokens = [(CONTEXT_VARS[name], CONTEXT_VARS[name].set(value)) for name, value in fields.items()]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def with_run_id(function: F) -> F:
    """Decorate a lease-holding run function `f(..., run_id: str, ...)`.

    The caller may pass `run_id=` (the scheduler does); otherwise the run id
    already bound in the log context is used, and only a standalone run
    generates its own (`new_holder()`, the existing `run-<hex>` format).
    The whole run executes with that run id in the log context."""

    @functools.wraps(function)
    def wrapper(*args: Any, run_id: str | None = None, **kwargs: Any) -> Any:
        from app.maintenance.lock import new_holder

        resolved = run_id or run_id_var.get() or new_holder()
        with log_context(run_id=resolved):
            return function(*args, run_id=resolved, **kwargs)

    return wrapper  # type: ignore[return-value]


_previous_factory: Any = None


def install_record_factory() -> None:
    """Attach the bound context ids to every log record when it is CREATED,
    so every handler (Uvicorn's, test capture, ours) sees them, whether or
    not `configure_logging` ran in this process. Installed once, at import."""
    global _previous_factory
    if _previous_factory is not None:
        return
    previous = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record: logging.LogRecord = previous(*args, **kwargs)
        for name, var in CONTEXT_VARS.items():
            setattr(record, name, var.get())
        return record

    _previous_factory = previous
    logging.setLogRecordFactory(factory)


install_record_factory()


def _first_header(scope: dict[str, Any], key: bytes) -> str | None:
    for name, value in scope.get("headers") or ():
        if name.lower() == key:
            try:
                return value.decode("latin-1")
            except Exception:  # noqa: BLE001 - malformed: treated as absent
                return None
    return None


def _route_template(scope: dict[str, Any]) -> str:
    """The matched route's path TEMPLATE (e.g. `/api/v1/worker/jobs/{job_id}`),
    never the raw path with ids, never the query string."""
    route = scope.get("route")
    template = getattr(route, "path_format", None) or getattr(route, "path", None)
    return template if isinstance(template, str) else "<unmatched>"


class RequestIdMiddleware:
    """Plain ASGI middleware (not BaseHTTPMiddleware). Add it LAST in
    `create_app` so it is the outermost user middleware: CORS preflights,
    HSTS responses and every handled error pass through it. Unhandled
    exceptions are answered by Starlette's ServerErrorMiddleware outside all
    user middleware; that handler (`app/core/errors.py`) reads the id from
    `request.state.request_id`, which this middleware stores in the scope."""

    def __init__(self, app: Any, *, access_log: bool = False) -> None:
        self.app = app
        self.access_log = access_log

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        supplied = _first_header(scope, _HEADER_KEY)
        request_id = supplied if is_valid_request_id(supplied) else new_request_id()
        if supplied is not None and supplied != request_id:
            logger.debug("Replaced a malformed X-Request-ID header.")  # never the value itself
        scope.setdefault("state", {})["request_id"] = request_id
        status: list[int] = []
        started = time.perf_counter()

        async def send_with_id(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                from starlette.datastructures import MutableHeaders

                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
                status.append(int(message.get("status", 0)))
            await send(message)

        token = request_id_var.set(request_id)
        try:
            await self.app(scope, receive, send_with_id)
        except BaseException:
            if self.access_log and not status:
                self._log_access(scope, 500, started)
            raise
        else:
            if self.access_log:
                self._log_access(scope, status[0] if status else 0, started)
        finally:
            request_id_var.reset(token)

    @staticmethod
    def _log_access(scope: dict[str, Any], status: int, started: float) -> None:
        """O-WS3-3: the access line that replaces Uvicorn's in JSON mode —
        method, route template, status, duration and (via the context) the
        request id. No client address, no raw path, no query string."""
        method = str(scope.get("method", ""))
        route = _route_template(scope)
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        access_logger.info("%s %s %s %.1fms", method, route, status, duration_ms,
                           extra={"fields": {"http_method": method, "http_route": route, "http_status": status,
                                             "duration_ms": duration_ms}})
