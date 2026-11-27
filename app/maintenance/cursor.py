"""Phase 2.7.1: the stored position of a resumable maintenance pass.

Only the holder of the command's lease (`app.maintenance.lock`) reads and
moves a cursor, so two runs never race on it. Each call is its own short
transaction."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.maintenance.models import MaintenanceCursor


@dataclass(frozen=True)
class CursorState:
    position: str | None  # the last item fully processed; None: the start of a pass
    pass_started_at: datetime | None
    last_pass_completed_at: datetime | None


def read(engine: Engine, name: str) -> CursorState:
    with Session(engine) as session:
        row = session.get(MaintenanceCursor, name)
        if row is None:
            return CursorState(None, None, None)
        return CursorState(row.position, row.pass_started_at, row.last_pass_completed_at)


def save(engine: Engine, name: str, state: CursorState, *, now: datetime, run_id: str) -> None:
    with Session(engine) as session, session.begin():
        row = session.get(MaintenanceCursor, name)
        if row is None:
            row = MaintenanceCursor(name=name, updated_at=now)
            session.add(row)
        row.position = state.position
        row.pass_started_at = state.pass_started_at
        row.last_pass_completed_at = state.last_pass_completed_at
        row.updated_at = now
        row.last_run_id = run_id
