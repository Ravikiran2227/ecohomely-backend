"""Liveness (`/health`) and readiness (`/ready`), Phase 2.9A.

- `/health` — liveness: 200 whenever the process can answer. Restarting the
  container would not fix a database outage, so connectivity is only
  reported in the body. Point liveness probes / Docker HEALTHCHECK here.
- `/ready` — readiness: 200 only when this instance can serve traffic, 503
  otherwise. Point readiness / startup probes and load-balancer health here.
  Checks: the database answers; its schema is at the deployed migration
  head (`alembic upgrade head` has run); and, with APP_ENV=production, the
  essential configuration is in place (worker and staff identity, real
  evidence storage with a verifier, EVIDENCE_STORAGE_REQUIRED).

Both are unauthenticated and report check names and `ok`/failure words only:
never a URL, host, version, revision id, setting value or error text.
"""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from app.db.session import Database, get_database

router = APIRouter(tags=["health"])

ALEMBIC_DIR = Path(__file__).resolve().parents[2] / "alembic"


class HealthResponse(BaseModel):
    status: Literal["ok"]
    database: Literal["ok", "unavailable"]


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    # Check name -> "ok" or why not: database `unavailable`; schema
    # `not_migrated` / `unknown`; production configuration `missing`.
    checks: dict[str, str]


@lru_cache
def migration_heads() -> frozenset[str]:
    """The head revision(s) of the migrations shipped with this code; empty
    when they cannot be read (then the schema is never reported ready)."""
    try:
        from alembic.script import ScriptDirectory

        return frozenset(ScriptDirectory(str(ALEMBIC_DIR)).get_heads())
    except Exception:  # noqa: BLE001 - unreadable migrations mean "unknown", never "ready"
        return frozenset()


def _schema_state(database: Database, heads: frozenset[str]) -> str:
    if not heads:
        return "unknown"
    try:
        with database.engine.connect() as connection:
            applied = {row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version"))}
    except Exception:  # noqa: BLE001 - no version table: never migrated
        return "not_migrated"
    return "ok" if applied == set(heads) else "not_migrated"


def _production_configuration(request: Request) -> dict[str, str]:
    state = request.app.state
    settings = getattr(state, "settings", None)
    storage = getattr(state, "evidence_storage", None)
    verifier = getattr(state, "evidence_verifier", None)

    def ok(present: bool) -> str:
        return "ok" if present else "missing"

    return {
        "worker_auth": ok(getattr(state, "worker_identity_provider", None) is not None),
        "staff_auth": ok(getattr(state, "staff_verifier", None) is not None),
        "evidence_storage": ok(storage is not None and bool(getattr(storage, "is_real", False))
                               and bool(getattr(verifier, "verifies_real_evidence", False))),
        "evidence_required": ok(bool(getattr(settings, "evidence_storage_required", False))),
    }


@router.get("/health", response_model=HealthResponse)
def health(database: Annotated[Database, Depends(get_database)]) -> HealthResponse:
    """Liveness: always 200 while the API runs; `database` reports connectivity."""
    return HealthResponse(status="ok", database="ok" if database.is_reachable() else "unavailable")


@router.get("/ready", response_model=ReadinessResponse,
            responses={503: {"model": ReadinessResponse, "description": "Not ready to serve traffic"}})
def ready(request: Request, database: Annotated[Database, Depends(get_database)]) -> JSONResponse:
    """Readiness: 200 only when every check is `ok`; 503 otherwise."""
    reachable = database.is_reachable()
    checks = {"database": "ok" if reachable else "unavailable",
              "schema": _schema_state(database, getattr(request.app.state, "schema_heads", frozenset()))
              if reachable else "unknown"}
    settings = getattr(request.app.state, "settings", None)
    if getattr(settings, "app_env", None) == "production":
        checks.update(_production_configuration(request))
    is_ready = all(value == "ok" for value in checks.values())
    body = ReadinessResponse(status="ready" if is_ready else "not_ready", checks=checks)
    return JSONResponse(body.model_dump(), status_code=200 if is_ready else 503)
