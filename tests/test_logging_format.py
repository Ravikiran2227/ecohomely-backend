"""Instant Cycle 6 WS3 Part A (B): LOG_FORMAT=text|json, redaction, Uvicorn.

- `text` (the default) is byte-identical to the old format without context;
  with context it gains a ` [request_id=… run_id=…]` suffix (O-WS3-2).
- `json`: every line parses; UTC time, level, logger, message, ids, service,
  env, location; Uvicorn's loggers go through it and its access log is
  replaced by the `app.http` line (route template, status, duration, request
  id; never client address or query string) (O-WS3-3).
- Production JSON never contains an exception message (O-WS3-4).
- Secrets are redacted in both formats; repeated app creation never
  duplicates handlers."""

import json
import logging
import re
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core import logging as app_logging
from app.core.logging import TEXT_FORMAT, configure_logging, redact
from app.core.request_context import REQUEST_ID_HEADER, log_context
from app.main import create_app
from tests.conftest import StubDatabase, make_settings

LOG = logging.getLogger("tests.logging_format")

# Canary values that must never reach a log line.
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ3LTEwMDEifQ.c2lnbmF0dXJlLXNlY3JldA"
BEARER = "Bearer canary-bearer-token-0123456789"
SAS = "https://acct.blob.core.windows.net/evidence/raw/u-1.jpg?sv=2024-05-04&se=2026&sp=cw&sig=canarySASsignature%3D"
PHONE = "+919800000099"  # H12 (REVIEW_S1): synthetic numbers from the +91980000xxxx test range (G7)
OTP_LINE = "otp=482913"


@pytest.fixture(autouse=True)
def _restore_text_logging() -> Iterator[None]:
    """Isolation: an earlier in-process Alembic run (`alembic/env.py` →
    `fileConfig`) leaves a plain StreamHandler bound to an old, closed test
    stream on the root logger. Set such foreign stream handlers aside while
    these tests assert on stderr; restore them afterwards."""
    root = logging.getLogger()
    foreign = [h for h in root.handlers if type(h) is logging.StreamHandler]
    for handler in foreign:
        root.removeHandler(handler)
    yield
    configure_logging("INFO", "text")
    for handler in foreign:
        root.addHandler(handler)


def _ours() -> list[logging.Handler]:
    return [h for h in logging.getLogger().handlers if getattr(h, app_logging._HANDLER_MARK, False)]


def _json_lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# --- Settings --------------------------------------------------------------------------------------------------


def test_log_format_defaults_to_text_and_is_case_insensitive() -> None:
    assert make_settings().log_format == "text"
    assert make_settings(log_format="JSON").log_format == "json"
    assert make_settings(log_format=" Text ").log_format == "text"


def test_an_unknown_log_format_refuses_to_start() -> None:
    with pytest.raises(ValidationError):
        make_settings(log_format="xml")
    with pytest.raises(ValueError):
        configure_logging("INFO", "yaml")


# --- Text ------------------------------------------------------------------------------------------------------


def test_text_without_context_is_byte_identical_to_the_previous_format(capsys: pytest.CaptureFixture[str]) -> None:
    handler = configure_logging("INFO", "text")
    LOG.warning("plain %s line", "old")
    record = logging.LogRecord("tests.logging_format", logging.WARNING, __file__, 1, "plain %s line", ("old",), None)
    expected = logging.Formatter(TEXT_FORMAT).format(record)
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1
    # Same layout; only the timestamp differs between the two records.
    strip = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} ")
    assert strip.sub("", err[0]) == strip.sub("", expected) == "WARNING tests.logging_format: plain old line"
    assert handler.formatter is not None


def test_text_with_context_gets_the_suffix(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "text")
    with log_context(request_id="req-0001-abcd"):
        LOG.info("in a request")
    with log_context(run_id="run-abc", task="deliver", scheduler_instance="sch-1"):
        LOG.info("in a run")
    lines = capsys.readouterr().err.splitlines()
    assert lines[0].endswith("tests.logging_format: in a request [request_id=req-0001-abcd]")
    assert lines[1].endswith("tests.logging_format: in a run [run_id=run-abc task=deliver scheduler_instance=sch-1]")


def test_repeated_configuration_and_app_creation_never_duplicate_handlers(
        capsys: pytest.CaptureFixture[str]) -> None:
    for fmt in ("text", "json", "text", "json"):
        create_app(make_settings(log_format=fmt), database=StubDatabase())
        create_app(make_settings(log_format=fmt), database=StubDatabase())
    assert len(_ours()) == 1
    LOG.warning("exactly once")
    assert capsys.readouterr().err.count("exactly once") == 1
    configure_logging("INFO", "text")
    configure_logging("INFO", "text")
    assert len(_ours()) == 1


# --- JSON ------------------------------------------------------------------------------------------------------


def test_json_lines_parse_and_carry_the_required_fields(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG", "json", service="api", environment="test", deployment="staging")
    LOG.info("first")
    with log_context(request_id="req-0002-abcd", run_id="run-xyz", task="deliver", scheduler_instance="sch-9"):
        LOG.warning("tricky \"quotes\"\nnew line\ttab ü %s", "arg", extra={"fields": {"duration_ms": 1.5,
                                                                                      "level": "spoofed"}})
    lines = _json_lines(capsys.readouterr().err)
    assert len(lines) == 2  # the newline stayed inside one JSON line
    first, second = lines
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", first["time"])
    assert first["level"] == "INFO" and first["logger"] == "tests.logging_format" and first["message"] == "first"
    assert (first["service"], first["env"], first["deployment"]) == ("api", "test", "staging")
    assert first["module"] == "test_logging_format" and first["function"].startswith("test_json")
    assert isinstance(first["line"], int)
    assert "request_id" not in first and "run_id" not in first
    assert second["message"] == "tricky \"quotes\"\nnew line\ttab ü arg"
    assert (second["request_id"], second["run_id"], second["task"], second["scheduler_instance"]) == (
        "req-0002-abcd", "run-xyz", "deliver", "sch-9")
    assert second["duration_ms"] == 1.5 and second["level"] == "WARNING"  # extras never override reserved keys


def test_json_exception_has_type_and_stack_and_a_redacted_message_outside_production(
        capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json", environment="development")
    try:
        raise ValueError(f"lookup failed for {PHONE} with {BEARER}")
    except ValueError:
        LOG.exception("failed")
    entry = _json_lines(capsys.readouterr().err)[0]
    assert entry["exception"]["type"] == "ValueError"
    assert any("test_logging_format.py" in frame for frame in entry["exception"]["stack"])
    assert "lookup failed for" in entry["exception"]["message"]
    assert PHONE not in json.dumps(entry) and "canary-bearer-token" not in json.dumps(entry)


def test_production_json_never_contains_exception_messages(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json", environment="production")
    try:
        try:
            raise KeyError("customer phone 98765 secret-detail-xyz")
        except KeyError as inner:
            raise RuntimeError("outer secret-detail-abc") from inner
    except RuntimeError:
        LOG.exception("delivery failed: %s", "ntf-1")
    out = capsys.readouterr().err
    entry = _json_lines(out)[0]
    assert entry["exception"]["type"] == "RuntimeError" and entry["exception"]["stack"]
    assert "message" not in entry["exception"]
    assert "secret-detail" not in out and "98765" not in out
    assert entry["message"] == "delivery failed: ntf-1"


def test_production_app_500_logs_type_and_stack_only(capsys: pytest.CaptureFixture[str]) -> None:
    from tests.production_auth import create_production_app

    app = create_production_app(StubDatabase(), settings={"log_format": "json"})

    @app.get("/__test/boom")
    def boom() -> None:
        raise RuntimeError("internal secret-detail-500")

    capsys.readouterr()
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/__test/boom", headers={REQUEST_ID_HEADER: "prod-0500-trace"})
    assert response.status_code == 500
    out = capsys.readouterr().err
    assert "secret-detail-500" not in out
    entries = _json_lines(out)
    unhandled = [e for e in entries if e["message"] == "Unhandled error"]
    assert unhandled and unhandled[0]["request_id"] == "prod-0500-trace"
    assert unhandled[0]["exception"]["type"] == "RuntimeError" and "message" not in unhandled[0]["exception"]
    assert unhandled[0]["env"] == "production"


# --- Redaction (both formats) ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "secret"), [
    (f"token {JWT}", JWT),
    (f"Authorization: {BEARER}", "canary-bearer-token"),
    ("headers={'authorization': 'Basic dXNlcjpwYXNz'}", "dXNlcjpwYXNz"),
    (f"bearer {BEARER.split()[1]}", "canary-bearer-token"),
    (f"upload to {SAS}", "canarySASsignature"),
    (f"upload to {SAS}", "sv=2024-05-04"),
    ("GET /api/v1/customer/jobs?phone=9800000097&name=Asha", "Asha"),
    (f"phone {PHONE}", PHONE),
    ("phone 9800000098 called", "9800000098"),
    (OTP_LINE, "482913"),
    ('{"otp": "771122"}', "771122"),
    ("password=hunter2-canary", "hunter2-canary"),
    ("razorpay_signature=abc123canary", "abc123canary"),
    ("Idempotency-Key: idem-canary-77", "idem-canary-77"),
    ("client 203.0.113.77:51234 connected", "203.0.113.77"),
    ("instant_otp_pepper=pepper-canary", "pepper-canary"),
])
def test_redaction_removes_secrets(raw: str, secret: str) -> None:
    assert secret not in redact(raw)


def test_redaction_keeps_ordinary_operational_text() -> None:
    line = "scheduler task deliver finished: ok in 12.5ms; next run in 60s (job-1005, w-1001, run-ab12)"
    assert redact(line) == line
    assert redact("2026-11-12 10:00:00,123 INFO app: started") == "2026-11-12 10:00:00,123 INFO app: started"


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_both_formats_redact_messages_and_tracebacks(fmt: str, capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", fmt, environment="development")
    LOG.warning("Authorization: %s from 198.51.100.4 jwt=%s otp=%s", BEARER, JWT, "556677")
    try:
        raise PermissionError(f"signed url {SAS} for {PHONE}")
    except PermissionError:
        LOG.exception("upload failed")
    out = capsys.readouterr().err
    for secret in ("canary-bearer-token", JWT, "556677", "198.51.100.4", "canarySASsignature", PHONE):
        assert secret not in out, (fmt, secret)
    if fmt == "json":
        assert all(isinstance(e, dict) for e in _json_lines(out))


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_a_broken_log_call_never_prints_its_raw_arguments(fmt: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Python's default handleError dumps a failing record's arguments, unredacted, to stderr."""
    handler = configure_logging("INFO", fmt)
    # A formatting error (two placeholders, one argument), straight to our handler (pytest's own
    # capture handler deliberately re-raises such errors, so the logger is not used here).
    bad = logging.LogRecord("tests.logging_format", logging.WARNING, __file__, 1,
                            "two placeholders %s %s but one argument", (BEARER,), None)
    handler.handle(bad)
    record = logging.LogRecord("tests.logging_format", logging.WARNING, __file__, 1, "msg %s", (BEARER,), None)
    handler.handleError(record)  # what a failing stream write would trigger
    err = capsys.readouterr().err
    assert "canary-bearer-token" not in err
    assert "two placeholders" in err and "Logging error in tests.logging_format (message omitted)" in err


def test_redaction_never_modifies_the_log_record(caplog: pytest.LogCaptureFixture) -> None:
    configure_logging("INFO", "text")
    caplog.set_level(logging.INFO)
    LOG.info("Authorization: %s", BEARER)
    assert caplog.records[-1].getMessage() == f"Authorization: {BEARER}"  # other handlers see the original


# --- Uvicorn (a real server) -----------------------------------------------------------------------------------


def _serve(factory: Any) -> Iterator[str]:
    """Like the Dockerfile: uvicorn configures its logging FIRST, then calls
    the app factory (which then configures ours)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(factory, factory=True, lifespan="on", log_level="info",
                                           access_log=True))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        sock.close()


def _factory(log_format: str) -> Any:
    def build() -> Any:
        app = create_app(make_settings(log_format=log_format), database=StubDatabase())

        @app.get("/__test/items/{item_id}")
        def item(item_id: str) -> dict[str, str]:
            return {"item": item_id}

        return app
    return build


def test_json_mode_routes_uvicorn_and_replaces_its_access_log(capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()
    serving = _serve(_factory("json"))
    base = next(serving)
    try:
        with httpx.Client(base_url=base) as http:
            ok = http.get("/__test/items/item-4711?phone=9800000097&token=query-canary",
                          headers={REQUEST_ID_HEADER: "uvicorn-trace-01", "Authorization": BEARER})
            missing = http.get("/nothing/here?secret=query-canary-2")
    finally:
        next(serving, None)
    captured = capsys.readouterr()
    out = captured.err + captured.out
    assert ok.status_code == 200 and ok.headers[REQUEST_ID_HEADER] == "uvicorn-trace-01"
    assert missing.status_code == 404
    entries = _json_lines(captured.err)  # every stderr line is JSON
    assert any(e["logger"].startswith("uvicorn") for e in entries)  # uvicorn.error went through our formatter
    access = [e for e in entries if e["logger"] == "app.http"]
    assert [(e["http_method"], e["http_route"], e["http_status"]) for e in access] == [
        ("GET", "/__test/items/{item_id}", 200), ("GET", "<unmatched>", 404)]
    assert access[0]["request_id"] == "uvicorn-trace-01" and isinstance(access[0]["duration_ms"], float)
    assert not any(e["logger"] == "uvicorn.access" for e in entries)
    # The server's lines only: this test's own HTTP client (logger `httpx`) logs its request URLs.
    server = "\n".join(json.dumps(e) for e in entries if not e["logger"].startswith(("httpx", "httpcore")))
    server += captured.out
    for secret in ("query-canary", "9800000097", "127.0.0.1", "item-4711", "canary-bearer-token", "phone="):
        assert secret not in server, secret
    # Even the client's own URL lines had their query strings redacted.
    assert "query-canary" not in out and "9800000097" not in out


def test_text_mode_leaves_uvicorn_logging_unchanged() -> None:
    configure_logging("INFO", "json")
    configure_logging("INFO", "text")
    access = logging.getLogger("uvicorn.access")
    assert not access.disabled
    assert all(not getattr(h, app_logging._HANDLER_MARK, False)
               for name in ("uvicorn", "uvicorn.error", "uvicorn.access") for h in logging.getLogger(name).handlers)
