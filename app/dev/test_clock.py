"""T-I (E2E proof; development only, `TEST_CLOCK_ENABLED=true`, refused in production): the movable test clock and a way to run
the scheduler tasks on it.

    GET  /dev/test-clock                     {now, real_now, offset_seconds}
    POST /dev/test-clock                     {advance_seconds?: int >= 0, reset?: true}
    POST /dev/test-clock/run/{task}          one scheduler task (offer_expiry, auto_dispatch, payment_expiry,
                                             no_partner_cancel, deliver, alert_escalation, service_area_alert) or sos_escalation /
                                             payout_week_close (T2's CLI runs) on the test clock

The routes are `/dev/` routes: they need the development operator token and are never mounted in production.

REVIEW_S1 H11 (defence in depth; moving the clock fires the money deadlines: offer expiry, the auto-cancel with refund,
payment expiry, the payout week close):
- `Settings` refuse TEST_CLOCK_ENABLED unless APP_ENV is development or test AND API_HOST is a loopback address;
- `python -m app.core.config_check` refuses it outside DEPLOYMENT_ENV=development, off loopback, or with a remote database;
- every route here answers loopback clients addressing a loopback `Host` only (403 `loopback_only` / `host_not_allowed`,
  as the local staff sign-in, finding F4), and re-checks the flag and APP_ENV of the running app."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.auth.dev_actors import OperationsActor
from app.core import clock
from app.core.errors import ApiError, ErrorCode
from app.core.request_context import run_id_var
from app.scheduler.runner import TASKS
from app.staff.local_login import LOOPBACK_CLIENTS, loopback_host_header
from app.workers.dependencies import DbSession


def _local_only(request: Request) -> None:
    """H11: the running app must be a development/test app with the flag on, and the caller a loopback client that
    addressed a loopback name (a re-pointed DNS name reaches loopback but keeps its own `Host`)."""
    settings = request.app.state.settings
    if not getattr(settings, "test_clock_enabled", False) or getattr(settings, "app_env", "") not in (
            "development", "test"):
        raise ApiError(ErrorCode.NOT_FOUND, "Not found.")
    if (request.client.host if request.client else "") not in LOOPBACK_CLIENTS:
        raise ApiError(ErrorCode.FORBIDDEN, "The test clock answers loopback clients only.",
                       details={"reason": "loopback_only"})
    if not loopback_host_header(request):
        raise ApiError(ErrorCode.FORBIDDEN, "The test clock answers requests for a loopback host only.",
                       details={"reason": "host_not_allowed"})


router = APIRouter(prefix="/dev/test-clock", tags=["dev test clock"], dependencies=[Depends(_local_only)])


class ClockBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    advance_seconds: Annotated[int, Field(strict=True, ge=0, le=60 * 60 * 24 * 400)] | None = None
    reset: bool = False


def _state() -> dict[str, Any]:
    offset = clock.clock_offset()
    return {"now": clock.get_now().isoformat(), "real_now": datetime.now(UTC).isoformat(),
            "offset_seconds": int(offset.total_seconds())}


@router.get("")
def read_clock(_: OperationsActor) -> dict[str, Any]:
    return _state()


@router.post("")
def move_clock(body: ClockBody, _: OperationsActor) -> dict[str, Any]:
    if body.reset:
        clock.set_clock_offset(timedelta(0))
    if body.advance_seconds:
        clock.set_clock_offset(clock.clock_offset() + timedelta(seconds=body.advance_seconds))
    return _state()


def _sos_escalation(database: Any, settings: Any, clock_fn: Any) -> tuple[int, Any]:
    """Session T2's SOS escalation (CLI `python -m app.sos.ops escalate`) on the test clock."""
    from app.sos.ops import run_escalate

    return run_escalate(database, settings, clock_fn)


def _payout_week_close(database: Any, settings: Any, clock_fn: Any) -> tuple[int, Any]:
    """Session T2's week close (CLI `python -m app.payouts.ops close-week`, every ended week) on the test clock."""
    import argparse

    from app.payouts.ops import run as payouts_run

    return payouts_run(database, settings, "close-week", argparse.Namespace(week=None, by="test-clock"), clock_fn)


EXTRA_TASKS = {"sos_escalation": (lambda s: bool(s.instant_sos_enabled), _sos_escalation),
               "payout_week_close": (lambda s: bool(s.instant_payouts_enabled), _payout_week_close)}


@router.post("/run/{task}")
def run_task(task: str, request: Request, _: OperationsActor, db: DbSession) -> dict[str, Any]:
    wanted = next((t for t in TASKS if t.name == task), None)
    settings = request.app.state.settings
    if wanted is None and task in EXTRA_TASKS:
        enabled, runner = EXTRA_TASKS[task]
        if not enabled(settings):
            raise ApiError(ErrorCode.CONFLICT, "This task is not enabled.", details={"reason": "task_disabled"})
        db.commit()
        token = run_id_var.set(f"test-clock-{task}")
        try:
            code, report = runner(request.app.state.database, settings, clock.get_now)
        finally:
            run_id_var.reset(token)
        return {"task": task, "exit_code": code, "report": report, "now": clock.get_now().isoformat()}
    if wanted is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Unknown task.", details={
            "reason": "task_unknown", "tasks": [t.name for t in TASKS] + list(EXTRA_TASKS)})
    if not wanted.enabled(settings):
        raise ApiError(ErrorCode.CONFLICT, "This task is not enabled.", details={"reason": "task_disabled"})
    db.commit()  # the task opens its own sessions: nothing of this request may stay open
    token = run_id_var.set(f"test-clock-{task}")  # the lease holder of the run (as in the scheduler)
    try:
        code, report = wanted.run(request.app.state.database, settings, clock.get_now)
    finally:
        run_id_var.reset(token)
    return {"task": task, "exit_code": code, "report": report, "now": clock.get_now().isoformat()}
