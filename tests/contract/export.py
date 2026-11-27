"""Writes the contract fixtures from one recorded run of the scenario.

    python -m tests.contract.export                 # backend copy only
    python -m tests.contract.export --clients DIR   # also each client's copy

Runs on a throwaway SQLite file; no other database is touched. `--clients`
takes the directory holding the repositories laid out as on the development
machine (`instant/customer/...`, `instant/worker/...`,
`dashbord/ecohomely-admin`) and writes each client only its own fixtures
(`CLIENT_PREFIXES`).
"""

import argparse
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from app.db.session import Database
from tests.contract.scenario import CLIENT_PREFIXES, FIXTURES, record

# Relative to the directory passed with --clients.
CLIENT_FIXTURE_DIRS: dict[str, Path] = {
    "customer": Path("instant/customer/ecohomely_customer/test/contract/fixtures"),
    "worker": Path("instant/worker/ecohomely_worker/test/contract/fixtures"),
    "admin": Path("dashbord/ecohomely-admin/tests/contract/fixtures"),
}


def dumps(payload: Any) -> str:
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _write(directory: Path, payloads: dict[str, Any]) -> None:
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    for name, payload in sorted(payloads.items()):
        (directory / f"{name}.json").write_text(dumps(payload), encoding="utf-8", newline="\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=Path, help="directory holding the client repositories")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        database = Database(f"sqlite:///{Path(tmp) / 'contract.db'}")
        try:
            payloads = record(database)
        finally:
            database.dispose()
    _write(FIXTURES, payloads)
    print(f"{len(payloads)} fixtures -> {FIXTURES}")
    if args.clients:
        for client, relative in CLIENT_FIXTURE_DIRS.items():
            selected = {n: p for n, p in payloads.items() if n.startswith(CLIENT_PREFIXES[client])}
            _write(args.clients / relative, selected)
            print(f"{len(selected)} fixtures -> {args.clients / relative}")


if __name__ == "__main__":
    main()
