import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.db.base import Base
from app.db.session import Database
from app.dev import seed as seed_module
from app.jobs.models import Job
from app.workers.models import Worker
from tests.conftest import PRODUCTION_SETTINGS


def test_seed_creates_one_employee_one_vendor_and_their_jobs(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'seed.db'}")
    Base.metadata.create_all(database.engine)
    for _ in range(2):  # idempotent
        with database.session_factory() as session, session.begin():
            seed_module.seed(session, now=datetime.now(UTC))

    with database.session_factory() as session:
        workforce = sorted(session.scalars(select(Worker.workforce_type)).all())
        assert workforce == ["employee", "vendor_worker"]
        assert session.scalar(select(func.count()).select_from(Job)) == 5
        # Only job-1005, which is waiting for dispatch (Module 25).
        assert session.scalars(select(Job.id).where(Job.assigned_worker_id.is_(None))).all() == ["job-1005"]


def test_seed_stores_local_wall_clock_times_as_utc(tmp_path: Path) -> None:
    # Regression: local-zone datetimes lost their offset on SQLite and were
    # then served 5h30 off. Times must be stored as UTC.
    ist = timezone(timedelta(hours=5, minutes=30))
    now = datetime(2026, 10, 7, 9, 0, tzinfo=ist)
    database = Database(f"sqlite:///{tmp_path / 'tz.db'}")
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session, session.begin():
        seed_module.seed(session, now=now)
    with database.session_factory() as session:
        stored = session.get(Job, "job-1001").scheduled_at  # type: ignore[union-attr]
    assert stored.replace(tzinfo=UTC) == datetime(2026, 10, 7, 11, 0, tzinfo=ist)


def test_seed_refuses_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/none")
    # A valid production configuration (Module 55E-1), so the seed's own guard is what refuses.
    # Phase 2.9A: the complete production configuration (worker/staff identity, real evidence storage).
    for name, value in PRODUCTION_SETTINGS.items():
        monkeypatch.setenv(name.upper(), str(value).lower() if isinstance(value, bool) else str(value))
    # Production never allows dev auth; set it so a developer's local .env cannot leak it in.
    monkeypatch.setenv("ENABLE_DEV_AUTH", "false")
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit, match="Refusing to seed development data"):
            seed_module.main()
    finally:
        get_settings.cache_clear()


# A FRESH interpreter that imports only what `python -m app.dev.seed` imports
# (tests/conftest.py registers every model, which would hide a gap here).
_FRESH_SEED_SCRIPT = """
import json, sys
from datetime import UTC, datetime
from app.dev import seed as seed_module
from app.db.base import Base
from app.db.session import Database
tables = sorted(Base.metadata.tables)
database = Database("sqlite:///" + sys.argv[1])
Base.metadata.create_all(database.engine)
with database.session_factory() as session, session.begin():
    seed_module.seed(session, now=datetime.now(UTC))
with database.session_factory() as session:
    from sqlalchemy import func, select
    from app.jobs.models import Job
    jobs = session.scalar(select(func.count()).select_from(Job))
database.dispose()
print(json.dumps({"tables": tables, "jobs": jobs}))
"""


def test_seed_command_registers_every_model(tmp_path: Path) -> None:
    # Regression: `python -m app.dev.seed` on a fresh database failed with
    # NoReferencedTableError (jobs.territory_id -> service_territories): the
    # seed's imports never loaded the territory models.
    result = subprocess.run([sys.executable, "-c", _FRESH_SEED_SCRIPT, str(tmp_path / "fresh.db")],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    fresh = json.loads(result.stdout.strip().splitlines()[-1])
    assert "service_territories" in fresh["tables"]
    assert fresh["tables"] == sorted(Base.metadata.tables)  # conftest registered every model
    assert fresh["jobs"] == 5
