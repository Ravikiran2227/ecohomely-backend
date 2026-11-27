"""M9c.3.2: offline Alembic validation for CI (and local runs).

    python scripts/ci/check_migrations_offline.py --sql-out PATH

Never connects to a database. Verifies that:

1. the migration history has exactly ONE head and is linear (no branch
   points, no merge revisions), from a single base;
2. every file in alembic/versions is a revision in that history;
3. `alembic upgrade head --sql` renders the full history as PostgreSQL DDL,
   ending with the head recorded in alembic_version.

The rendered SQL is written to PATH (a CI report). The URL used for
rendering points at an unreachable loopback port and is never connected to.
Exit 0 when valid, 1 otherwise. Never writes to alembic/ or any database.
"""

import argparse
import io
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_DIR = BACKEND_ROOT / "alembic"
# Offline rendering only needs a dialect; port 1 on loopback is never contacted.
RENDER_URL = "postgresql+psycopg://offline:offline@127.0.0.1:1/ecohomely_offline_render"


def _config(output: io.StringIO | None = None) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"), output_buffer=output)
    config.set_main_option("script_location", str(ALEMBIC_DIR))
    config.set_main_option("sqlalchemy.url", RENDER_URL)
    config.attributes["configure_logger"] = False
    return config


def check_history() -> tuple[list[str], str | None, int]:
    errors: list[str] = []
    script = ScriptDirectory.from_config(_config())
    heads = script.get_heads()
    bases = script.get_bases()
    revisions = list(script.walk_revisions())
    if len(heads) != 1:
        errors.append(f"expected exactly one migration head, found {len(heads)}: {', '.join(sorted(heads))}")
    if len(bases) != 1:
        errors.append(f"expected exactly one base revision, found {len(bases)}: {', '.join(sorted(bases))}")
    for rev in revisions:
        if rev.is_merge_point:
            errors.append(f"{rev.revision} is a merge revision (history must be linear)")
        if rev.is_branch_point:
            errors.append(f"{rev.revision} is a branch point (history must be linear)")
    files = sorted(p.name for p in (ALEMBIC_DIR / "versions").glob("*.py") if p.name != "__init__.py")
    known = {Path(rev.path).name for rev in revisions}
    for name in files:
        if name not in known:
            errors.append(f"alembic/versions/{name} is not part of the revision history")
    return errors, heads[0] if len(heads) == 1 else None, len(revisions)


def render_sql() -> str:
    buffer = io.StringIO()
    command.upgrade(_config(buffer), "head", sql=True)
    return buffer.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--sql-out", required=True, type=Path, help="file to write the rendered SQL to")
    args = parser.parse_args(argv)

    errors, head, count = check_history()
    print(f"revisions: {count}")
    print(f"head: {head or 'NOT UNIQUE'}")

    sql = ""
    try:
        sql = render_sql()
    except Exception as exc:  # noqa: BLE001 - report and fail
        errors.append(f"offline rendering failed: {type(exc).__name__}: {exc}")
    if sql:
        args.sql_out.parent.mkdir(parents=True, exist_ok=True)
        args.sql_out.write_text(sql, encoding="utf-8")
        print(f"offline SQL: {len(sql.splitlines())} lines -> {args.sql_out}")
        if "CREATE TABLE alembic_version" not in sql:
            errors.append("rendered SQL does not create alembic_version")
        if head and f"version_num='{head}'" not in sql.replace(" = ", "=").replace("= ", "="):
            errors.append(f"rendered SQL does not record the head {head} in alembic_version")
    elif not errors:
        errors.append("offline rendering produced no SQL")

    for error in errors:
        print(f"ERROR: {error}")
    print("RESULT: OK" if not errors else "RESULT: FAILED")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
