"""Phase 2: migration 0015 (worker identity link, staff and role grants), and
the staff administrator CLI. Temporary SQLite files and offline DDL only — no
shared or live database."""

from argparse import Namespace
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.session import Database
from app.staff import cli
from app.staff.models import StaffMember, StaffRoleGrant
from app.staff.service import resolve_staff
from app.auth.entra import StaffIdentity

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PREVIOUS = "0014_job_package_fields"
HEAD = "0015_worker_and_staff_identity"


def _config(url: str, **x: str) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    config.attributes["configure_logger"] = False
    if x:
        config.cmd_opts = Namespace(x=[f"{key}={value}" for key, value in x.items()])  # type: ignore[assignment]
    return config


@pytest.fixture
def sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'migrate.db'}"


def _worker_sql(worker_id: str, subject: str | None = None) -> str:
    provider = "'firebase'" if subject else "NULL"
    subject_sql = f"'{subject}'" if subject else "NULL"
    return (f"INSERT INTO workers (id, workforce_type, name, phone, service_category, active, auth_provider, "
            f"auth_subject) VALUES ('{worker_id}', 'employee', 'W', '+91{worker_id[-4:]}', 'Cleaning', true, "
            f"{provider}, {subject_sql})")


def test_upgrade_keeps_existing_workers_unlinked(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, PREVIOUS)
    with create_engine(sqlite_url).begin() as connection:
        connection.execute(text("INSERT INTO workers (id, workforce_type, name, phone, service_category, active) "
                                "VALUES ('w-1001', 'employee', 'W', '+911001', 'Cleaning', true)"))
    command.upgrade(config, "head")
    inspector = inspect(create_engine(sqlite_url))
    assert {"auth_provider", "auth_subject"} <= {c["name"] for c in inspector.get_columns("workers")}
    assert {"staff_members", "staff_role_grants"} <= set(inspector.get_table_names())
    with create_engine(sqlite_url).connect() as connection:
        assert connection.execute(text("SELECT id, auth_provider, auth_subject FROM workers")).all() == [
            ("w-1001", None, None)]  # no identity invented, no phone-based link


def test_constraints_enforce_complete_unique_links_and_valid_roles(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    engine = create_engine(sqlite_url)
    with engine.begin() as connection:
        connection.execute(text(_worker_sql("w-0001", "uid-1")))
    for bad in (_worker_sql("w-0002", "uid-1"),  # the same UID twice
                "INSERT INTO workers (id, workforce_type, name, phone, service_category, active, auth_provider) "
                "VALUES ('w-0003', 'employee', 'W', '+910003', 'Cleaning', true, 'firebase')",  # provider, no subject
                "INSERT INTO workers (id, workforce_type, name, phone, service_category, active, auth_provider, "
                "auth_subject) VALUES ('w-0004', 'employee', 'W', '+910004', 'Cleaning', true, 'phone', 'x')"):
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(bad))
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO staff_members (id, entra_tenant_id, entra_object_id, display_name, "
                                "active) VALUES ('stf-1', 't', 'o', 'S', true)"))
    for bad in ("INSERT INTO staff_members (id, entra_tenant_id, entra_object_id, display_name, active) "
                "VALUES ('stf-2', 't', 'o', 'S2', true)",  # the same Entra identity twice
                "INSERT INTO staff_role_grants (id, staff_id, role, granted_by) VALUES ('g1', 'stf-1', 'admin', 'x')"):
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(bad))


def test_downgrade_refuses_to_drop_links_and_staff_without_the_flag(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    with create_engine(sqlite_url).begin() as connection:
        connection.execute(text(_worker_sql("w-0001", "uid-1")))
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0015"):
        command.downgrade(_config(sqlite_url), PREVIOUS)
    assert "staff_members" in inspect(create_engine(sqlite_url)).get_table_names()  # a refusal changes nothing
    command.downgrade(_config(sqlite_url, discard_worker_and_staff_identity="true"), PREVIOUS)
    inspector = inspect(create_engine(sqlite_url))
    assert "staff_members" not in inspector.get_table_names()
    assert "auth_subject" not in {c["name"] for c in inspector.get_columns("workers")}
    with create_engine(sqlite_url).connect() as connection:
        assert connection.execute(text("SELECT id FROM workers")).scalars().all() == ["w-0001"]  # worker kept
    command.upgrade(_config(sqlite_url), "head")


def test_offline_ddl_renders_and_offline_downgrade_needs_the_flag(capsys: pytest.CaptureFixture[str]) -> None:
    url = "postgresql+psycopg://u:p@127.0.0.1:1/none"
    command.upgrade(_config(url), f"{PREVIOUS}:{HEAD}", sql=True)
    ddl = capsys.readouterr().out
    for expected in ("ALTER TABLE workers ADD COLUMN auth_subject VARCHAR(128)", "CREATE TABLE staff_members",
                     "CREATE TABLE staff_role_grants", "uq_workers_auth_provider_auth_subject",
                     "uq_staff_members_entra_identity", "ck_staff_role_grants_role_valid"):
        assert expected in ddl, expected
    with pytest.raises(RuntimeError, match="discard_worker_and_staff_identity"):
        command.downgrade(_config(url), f"{HEAD}:{PREVIOUS}", sql=True)


# --- The administrator CLI -------------------------------------------------------------------------------------

def test_cli_grants_revokes_and_deactivates_explicitly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    database = Database(f"sqlite:///{tmp_path / 'cli.db'}")
    Base.metadata.create_all(database.engine)
    member = ["--tenant", "tenant-1", "--object-id", "oid-1"]
    assert cli.main(["grant", *member, "--name", "Priya", "--role", "operations", "--by", "admin"],
                    database=database) == 0
    assert cli.main(["grant", *member, "--name", "Priya", "--role", "operations", "--by", "admin"],
                    database=database) == 0  # idempotent
    with database.session_factory() as session:
        principal = resolve_staff(session, StaffIdentity("tenant-1", "oid-1"))
        assert principal is not None and {r.value for r in principal.roles} == {"operations"}  # no quality implied
        assert session.query(StaffRoleGrant).count() == 1
    assert cli.main(["grant", *member, "--name", "Priya", "--role", "quality_reviewer", "--by", "admin"],
                    database=database) == 0
    assert cli.main(["revoke", *member, "--role", "operations"], database=database) == 0
    assert cli.main(["deactivate", *member], database=database) == 0
    with database.session_factory() as session:
        principal = resolve_staff(session, StaffIdentity("tenant-1", "oid-1"))
        assert principal is not None and not principal.active
        assert {r.value for r in principal.roles} == {"quality_reviewer"}
        assert resolve_staff(session, StaffIdentity("tenant-2", "oid-1")) is None  # tenant-scoped
        assert session.query(StaffMember).count() == 1
    assert cli.main(["revoke", "--tenant", "x", "--object-id", "y", "--role", "operations"], database=database) == 1
    assert cli.main(["list"], database=database) == 0
    assert "INACTIVE" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["grant", *member, "--name", "P", "--role", "admin", "--by", "a"], database=database)
    database.dispose()
