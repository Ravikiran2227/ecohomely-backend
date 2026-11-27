"""Phase 2.5B: migration 0017 (evidence storage core). Additive only.

Upgrade keeps existing evidence untouched (legacy `mock://` references stay,
unlinked); the constraints (linked reference format, one verified copy of
the same content per job, complete verified rows, legal-hold scope);
downgrade, re-upgrade, the downgrade's refusal while evidence data exists
(it changes nothing) and the refusal of an offline downgrade. Runs on a
temporary SQLite file, and on PostgreSQL when `ECOHOMELY_TEST_POSTGRES_URL`
points at a DISPOSABLE database (its schema is dropped first). No shared or
live database."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.session import Database
from tests.disposable_db import assert_disposable, disposable_postgres_url

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PREVIOUS = "0016_re_clean_follow_up"
HEAD = "0017_evidence_storage"
PG_URL = disposable_postgres_url()
SHA_A, SHA_B = "a" * 64, "b" * 64


def _config(url: str) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    config.attributes["configure_logger"] = False
    return config


@pytest.fixture(params=["sqlite", "postgres"])
def url(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'migrate.db'}"
        return
    if not PG_URL:
        pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
    database = Database(PG_URL)
    assert_disposable(database.engine)

    def reset() -> None:
        Base.metadata.drop_all(database.engine)
        with database.engine.begin() as connection:
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))

    reset()
    yield PG_URL
    reset()
    database.dispose()


def _seed_job(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO workers (id, workforce_type, name, phone, service_category, active) "
            "VALUES ('w-1', 'employee', 'Ravi', '+919000000001', 'Cleaning', TRUE)"))
        connection.execute(text(
            "INSERT INTO jobs (id, customer_name, service_category, package_name, address, area, latitude, longitude, "
            "scheduled_at, estimated_duration_minutes, priority, status, assigned_worker_id) "
            "VALUES ('job-1', 'C', 'Cleaning', 'P', 'A', 'Area', 1.0, 2.0, '2030-01-03 04:30:00+00', 60, "
            "'normal', 'in_progress', 'w-1')"))


def _legacy_evidence(evidence_id: str = "evd-old", reference: str = "mock://before-1") -> str:
    return ("INSERT INTO job_evidence (id, job_id, worker_id, evidence_type, reference, captured_at) "
            f"VALUES ('{evidence_id}', 'job-1', 'w-1', 'before', '{reference}', '2030-01-03 05:00:00+00')")


def _upload(upload_id: str, *, status: str = "verified", sha: str | None = SHA_A, cid: str | None = None,
            reason: str = "NULL", complete: bool = True) -> str:
    stored = (f"'evidence/job-1/{upload_id}.jpg', 'image/jpeg', 1234, 640, 480, " +
              (f"'{sha}'" if sha else "NULL") + f", '{SHA_B}', '2030-01-03 05:00:00+00'") if complete else \
        "NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL"
    return ("INSERT INTO evidence_uploads (id, job_id, worker_id, evidence_type, client_upload_id, status, "
            "declared_content_type, declared_size_bytes, incoming_key, storage_key, content_type, size_bytes, "
            "width_px, height_px, sha256, source_sha256, verified_at, rejected_reason, expires_at) "
            f"VALUES ('{upload_id}', 'job-1', 'w-1', 'after', '{cid or 'c-' + upload_id}', '{status}', 'image/jpeg', "
            f"1000, 'incoming/job-1/{upload_id}', {stored}, {reason}, '2030-01-03 06:00:00+00')")


def test_upgrade_keeps_existing_evidence_unlinked_and_is_reversible(url: str) -> None:
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    engine = create_engine(url)
    _seed_job(engine)
    with engine.begin() as connection:
        connection.execute(text(_legacy_evidence()))
    command.upgrade(config, HEAD)

    tables = set(inspect(engine).get_table_names())
    assert {"evidence_uploads", "evidence_access_log", "evidence_legal_holds"} <= tables
    columns = {c["name"]: c for c in inspect(engine).get_columns("job_evidence")}
    assert columns["evidence_upload_id"]["nullable"]
    indexes = {i["name"]: i for i in inspect(engine).get_indexes("evidence_uploads")}
    assert indexes["uq_evidence_uploads_client_upload_id"]["unique"]
    assert indexes["uq_evidence_uploads_job_id_sha256"]["unique"]
    with engine.connect() as connection:  # nothing backfilled or rewritten
        assert connection.execute(text("SELECT reference, evidence_upload_id FROM job_evidence")).one() == (
            "mock://before-1", None)

    command.downgrade(config, PREVIOUS)  # only legacy, unlinked evidence: allowed
    assert "evidence_uploads" not in set(inspect(engine).get_table_names())
    assert "evidence_upload_id" not in {c["name"] for c in inspect(engine).get_columns("job_evidence")}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT reference FROM job_evidence")).scalar_one() == "mock://before-1"
    command.upgrade(config, HEAD)
    assert "evidence_legal_holds" in set(inspect(engine).get_table_names())
    engine.dispose()


def test_constraints_protect_verified_evidence(url: str) -> None:
    command.upgrade(_config(url), HEAD)
    engine = create_engine(url)
    _seed_job(engine)
    with engine.begin() as connection:
        connection.execute(text(_upload("eup-1")))
        connection.execute(text(_upload("eup-2", status="pending", sha=None, complete=False)))
        connection.execute(text(
            "INSERT INTO job_evidence (id, job_id, worker_id, evidence_type, reference, evidence_upload_id, "
            "captured_at) VALUES ('evd-1', 'job-1', 'w-1', 'after', 'evidence:eup-1', 'eup-1', "
            "'2030-01-03 05:00:00+00')"))
    bad = [
        _upload("eup-3"),                                                      # same content verified twice (U3)
        _upload("eup-4", status="verified", complete=False),                   # verified without server fields
        _upload("eup-5", status="rejected", sha=None, complete=False),         # rejected without a reason
        _upload("eup-6", status="pending", sha=None, complete=False, cid="c-eup-2"),  # client id reused
        _upload("eup-7", status="approved", sha=SHA_B),                         # unknown status
        ("INSERT INTO job_evidence (id, job_id, worker_id, evidence_type, reference, evidence_upload_id, "
         "captured_at) VALUES ('evd-2', 'job-1', 'w-1', 'after', 'mock://after', 'eup-2', "
         "'2030-01-03 05:00:00+00')"),                                          # linked item with a mock reference
        ("INSERT INTO job_evidence (id, job_id, worker_id, evidence_type, reference, evidence_upload_id, "
         "captured_at) VALUES ('evd-3', 'job-1', 'w-1', 'after', 'evidence:eup-1', 'eup-1', "
         "'2030-01-03 05:00:00+00')"),                                          # one upload backs two items
        ("INSERT INTO evidence_legal_holds (id, job_id, customer_id, reason, placed_by_staff_id, placed_at) "
         "VALUES ('hold-1', NULL, NULL, 'x', 'staff-1', '2030-01-03 05:00:00+00')"),  # no scope
        ("INSERT INTO evidence_access_log (job_id, action, actor_type, actor_id) "
         "VALUES ('job-1', 'signed_read_issued', 'worker', NULL)"),             # unidentified actor
    ]
    for statement in bad:
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(statement))
    with engine.begin() as connection:  # a different photo, and a rejected copy of the same one, are fine
        connection.execute(text(_upload("eup-8", sha=SHA_B)))
        connection.execute(text(_upload("eup-9", status="rejected", sha=None, complete=False,
                                        reason="'duplicate_content'")))
    engine.dispose()


@pytest.mark.parametrize("data", ["upload", "hold"])
def test_downgrade_refuses_while_evidence_data_exists_and_changes_nothing(url: str, data: str) -> None:
    config = _config(url)
    command.upgrade(config, HEAD)
    engine = create_engine(url)
    _seed_job(engine)
    with engine.begin() as connection:
        if data == "upload":
            connection.execute(text(_upload("eup-1")))
        else:
            connection.execute(text(
                "INSERT INTO evidence_legal_holds (id, job_id, reason, placed_by_staff_id, placed_at) "
                "VALUES ('hold-1', 'job-1', 'dispute', 'staff-1', '2030-01-03 05:00:00+00')"))
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0017"):
        command.downgrade(config, PREVIOUS)
    assert "evidence_uploads" in set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == HEAD
        assert connection.execute(text("SELECT COUNT(*) FROM evidence_uploads")).scalar_one() == (
            1 if data == "upload" else 0)
    engine.dispose()


def test_an_offline_downgrade_is_refused() -> None:
    with pytest.raises(RuntimeError, match="Offline downgrade of 0017"):
        command.downgrade(_config("postgresql+psycopg://u:p@127.0.0.1:1/none"), f"{HEAD}:{PREVIOUS}", sql=True)
