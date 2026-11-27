"""Logging configuration (Instant Cycle 6 WS3 Part A; docs/instant_cycle6_ws3_audit_plan.md §4).

`LOG_FORMAT=text` (the default) keeps the existing line format
`%(asctime)s %(levelname)s %(name)s: %(message)s`, byte for byte, when no
context is bound. A bound request or run context is appended as
` [request_id=… run_id=… task=… scheduler_instance=…]` (O-WS3-2).

`LOG_FORMAT=json` writes one JSON object per line (standard library only) for
Azure Log Analytics (`parse_json(Log_s)`): time (UTC), level, logger,
message, the context ids, service, env and the source location. Uvicorn's
own loggers are routed through it and its access log (client address, raw
path and query string) is replaced by the `app.http` access line of
`RequestIdMiddleware` (O-WS3-3). With APP_ENV=production an exception is
logged as its type and stack frames only, never its message (O-WS3-4).

Both formats redact secrets (bearer tokens, JWTs, Authorization values,
signed-URL signatures and other credential parameters, OTP / password /
token values, query strings, IP addresses, phone numbers) from the message
and from tracebacks. Redaction happens in the formatter: a log record itself
is never modified.

`configure_logging` is idempotent: it replaces only the handler it installed
before, so creating the app repeatedly never duplicates log lines.
"""

import json
import logging
import re
import sys
import traceback
from datetime import UTC, datetime
from typing import Any

from app.core.request_context import CONTEXT_FIELDS, install_record_factory

TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_FORMATS = ("text", "json")
_HANDLER_MARK = "_ecohomely_handler"
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error")
_UVICORN_ACCESS = "uvicorn.access"

# --- Redaction -------------------------------------------------------------------------------------------------

REDACTED = "[REDACTED]"
_SECRET_KEYS = (r"password|passwd|pwd|secret|client_secret|token|access_token|id_token|refresh_token|api_key|apikey"
                r"|otp|otp_code|pepper|signature|sig|razorpay_signature|x-razorpay-signature|idempotency[-_]key"
                r"|code_verifier|account_key|accountkey|sharedaccesssignature")
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    # A URL's query string (signed URLs carry `sig=`; any query may carry personal data).
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s?#\"'<>]+)\?[^\s\"'<>]*", re.IGNORECASE), r"\1?" + REDACTED),
    # ... and a bare path's query string (`/api/v1/x?phone=…`).
    (re.compile(r"((?:^|(?<=[\s\"'(]))/[^\s?#\"'<>]*)\?[^\s\"'<>]+"), r"\1?" + REDACTED),
    # Authorization header values, whatever the scheme.
    (re.compile(r"(\bauthorization[\"']?\s*[:=]\s*[\"']?)(?:bearer\s+|basic\s+)?[^\s\"',;}]+", re.IGNORECASE),
     r"\1" + REDACTED),
    (re.compile(r"\b(bearer)\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), r"\1 " + REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*"), REDACTED),
    # key=value / "key": "value" for credential-like keys.
    (re.compile(rf"(?<![A-Za-z0-9])([\"']?(?:{_SECRET_KEYS})[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,;}}]+", re.IGNORECASE),
     r"\1" + REDACTED),
    # IPv4 addresses (with an optional port).
    (re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?![\w.])"), REDACTED),
    # Phone numbers: +<country><number> or a bare 10-13 digit run.
    (re.compile(r"(?<![\w+])\+?\d{10,13}(?!\w)"), REDACTED),
)


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


# --- Context on every record -----------------------------------------------------------------------------------


def _context_of(record: logging.LogRecord) -> dict[str, str]:
    return {name: value for name in CONTEXT_FIELDS if (value := getattr(record, name, None))}


# --- Formatters ------------------------------------------------------------------------------------------------


class TextFormatter(logging.Formatter):
    """The existing text format; the context suffix only when context is bound."""

    def __init__(self) -> None:
        super().__init__(TEXT_FORMAT)

    def formatMessage(self, record: logging.LogRecord) -> str:  # noqa: N802 - logging API
        line = super().formatMessage(record)
        context = _context_of(record)
        if context:
            line += " [" + " ".join(f"{k}={v}" for k, v in context.items()) + "]"
        return line

    def format(self, record: logging.LogRecord) -> str:
        try:
            return redact(super().format(record))
        except Exception:  # noqa: BLE001 - a bad format string: keep the line, never its arguments
            return redact(f"{self.formatTime(record)} {record.levelname} {record.name}: {record.msg} "
                          "[unformattable arguments omitted]")


class JsonFormatter(logging.Formatter):
    _RESERVED = frozenset({"time", "level", "logger", "message", "service", "env", "deployment", "module",
                           "function", "line", "process", "thread", "exception", "stack", *CONTEXT_FIELDS})

    def __init__(self, *, service: str, environment: str | None, deployment: str | None = None) -> None:
        super().__init__()
        self.service, self.environment, self.deployment = service, environment, deployment

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds").replace(
                "+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(self._message(record)),
        }
        entry.update(_context_of(record))
        entry["service"] = self.service
        entry["env"] = self.environment
        if self.deployment:
            entry["deployment"] = self.deployment
        entry.update(module=record.module, function=record.funcName, line=record.lineno, process=record.process,
                     thread=record.threadName)
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            for key, value in fields.items():
                if isinstance(key, str) and key not in self._RESERVED:
                    entry[key] = redact(value) if isinstance(value, str) else value
        if record.exc_info and record.exc_info[0] is not None:
            entry["exception"] = self._exception(record.exc_info)
        if record.stack_info:
            entry["stack"] = redact(record.stack_info)
        return json.dumps(entry, ensure_ascii=True, default=str, separators=(",", ":"))

    @staticmethod
    def _message(record: logging.LogRecord) -> str:
        try:
            return record.getMessage()
        except Exception:  # noqa: BLE001 - a bad format string must not lose the line
            return str(record.msg)

    def _exception(self, exc_info: Any) -> dict[str, Any]:
        exc_type, exc, tb = exc_info
        frames = [f"{frame.filename}:{frame.lineno} in {frame.name}" for frame in traceback.extract_tb(tb)]
        info: dict[str, Any] = {"type": exc_type.__name__, "stack": frames}
        if self.environment != "production":
            # O-WS3-4: never in production; elsewhere redacted like every message.
            info["message"] = redact(str(exc))
        return info


# --- Handler ---------------------------------------------------------------------------------------------------


class _StderrHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Writes to the CURRENT sys.stderr at emit time (like logging.lastResort),
    so a replaced stderr (tests, embedding) never leaves a stale stream."""

    @property  # type: ignore[override]
    def stream(self) -> Any:
        return sys.stderr

    @stream.setter
    def stream(self, value: Any) -> None:
        pass

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802 - logging API
        """The standard handleError prints the record's raw message and
        ARGUMENTS (unredacted) to stderr; never do that here."""
        try:
            sys.stderr.write(f"--- Logging error in {record.name} (message omitted) ---\n")
        except Exception:  # noqa: BLE001 - nothing more can be done
            pass


_saved_uvicorn: dict[str, tuple[list[logging.Handler], bool, bool]] = {}


def _route_uvicorn(handler: logging.Handler | None) -> None:
    """JSON mode: Uvicorn's loggers through our handler, its access log off
    (replaced by `app.http`). Text mode (handler None): Uvicorn as it was."""
    names = (*_UVICORN_LOGGERS, _UVICORN_ACCESS)
    if handler is None:
        for name in names:
            if name in _saved_uvicorn:
                handlers, propagate, disabled = _saved_uvicorn.pop(name)
                target = logging.getLogger(name)
                target.handlers, target.propagate, target.disabled = handlers, propagate, disabled
        return
    for name in names:
        target = logging.getLogger(name)
        _saved_uvicorn.setdefault(name, (list(target.handlers), target.propagate, target.disabled))
        if name == _UVICORN_ACCESS:
            target.handlers, target.propagate, target.disabled = [], False, True
        else:
            target.handlers, target.propagate, target.disabled = [handler], False, False


def configure_logging(level: str, log_format: str = "text", *, service: str = "api",
                      environment: str | None = None, deployment: str | None = None) -> logging.Handler:
    """Install (or replace) the one ECOHOMELY handler on the root logger."""
    fmt = log_format.lower()
    if fmt not in LOG_FORMATS:
        raise ValueError(f"LOG_FORMAT must be one of {', '.join(LOG_FORMATS)}")
    install_record_factory()
    root = logging.getLogger()
    for existing in [h for h in root.handlers if getattr(h, _HANDLER_MARK, False)]:
        root.removeHandler(existing)
    handler = _StderrHandler()
    setattr(handler, _HANDLER_MARK, True)
    handler.setFormatter(JsonFormatter(service=service, environment=environment, deployment=deployment)
                         if fmt == "json" else TextFormatter())
    root.addHandler(handler)
    root.setLevel(level.upper())
    _route_uvicorn(handler if fmt == "json" else None)
    return handler
