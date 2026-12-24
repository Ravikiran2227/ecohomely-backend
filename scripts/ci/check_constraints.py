"""M9c.3.2: dependency consistency check for CI (and local runs).

    python scripts/ci/check_constraints.py

Read-only. Verifies, for the active Python environment, that:

1. every `name==version` pin in constraints.txt satisfies the version
   specifiers that requirements.txt / requirements-dev.txt declare for it,
   and every declared requirement has a pin;
2. every installed distribution (except the installer tooling pip,
   setuptools, wheel) is pinned in constraints.txt at exactly the installed
   version — nothing unpinned or drifted slipped in;
3. every pin is installed at exactly that version, except pins that only
   apply on another platform (PLATFORM_ONLY).

`pip check` (run separately) verifies the installed set is mutually
compatible; this script verifies it is the frozen set the suite passed with.
Exit 0 when consistent, 1 otherwise. Never installs or changes anything.
"""

import sys
from importlib.metadata import distributions
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

BACKEND_ROOT = Path(__file__).resolve().parents[2]
CONSTRAINTS = BACKEND_ROOT / "constraints.txt"
REQUIREMENT_FILES = (BACKEND_ROOT / "requirements.txt", BACKEND_ROOT / "requirements-dev.txt")
# Installer tooling: present in every environment, never part of the app's set.
TOOLING = frozenset({"pip", "setuptools", "wheel"})
# Pins that only install on one platform (pulled in through a marker, e.g.
# pytest -> colorama, psycopg -> tzdata on Windows). sys.platform values they apply to.
PLATFORM_ONLY = {"colorama": ("win32",), "tzdata": ("win32",)}


def _lines(path: Path) -> list[str]:
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def read_pins(path: Path | None = None) -> tuple[dict[str, Version], list[str]]:
    pins: dict[str, Version] = {}
    errors: list[str] = []
    for line in _lines(path or CONSTRAINTS):
        req = Requirement(line)
        specs = list(req.specifier)
        if len(specs) == 1 and specs[0].operator == "==" and "*" not in specs[0].version:
            name = canonicalize_name(req.name)
            if name in pins:
                errors.append(f"constraints.txt pins {req.name} more than once")
            pins[name] = Version(specs[0].version)
        # Non-exact lines (e.g. `fastapi>=0.121,<1`) are extra bounds, checked below.
    return pins, errors


def read_requirements(paths: tuple[Path, ...] = REQUIREMENT_FILES) -> list[tuple[str, Requirement]]:
    reqs = []
    for path in paths:
        for line in _lines(path):
            if line.startswith(("-r", "-c", "--")):
                continue  # includes are listed in REQUIREMENT_FILES already
            reqs.append((path.name, Requirement(line)))
    return reqs


def check() -> list[str]:
    pins, errors = read_pins()
    # Extra (non-exact) bounds written into constraints.txt itself.
    bounds = [("constraints.txt", Requirement(line)) for line in _lines(CONSTRAINTS)
              if not (len(Requirement(line).specifier) == 1
                      and next(iter(Requirement(line).specifier)).operator == "==")]

    for source, req in [*read_requirements(), *bounds]:
        name = canonicalize_name(req.name)
        if req.marker is not None and not req.marker.evaluate():
            continue
        pin = pins.get(name)
        if pin is None:
            errors.append(f"{source}: {req.name} has no exact pin in constraints.txt")
        elif not req.specifier.contains(pin, prereleases=True):
            errors.append(f"{source}: {req.name}{req.specifier} is not satisfied by the pin =={pin}")

    installed: dict[str, Version] = {}
    for dist in distributions():
        name = canonicalize_name(dist.metadata["Name"])
        installed[name] = Version(dist.version)

    for name, version in sorted(installed.items()):
        if name in TOOLING:
            continue
        pin = pins.get(name)
        if pin is None:
            errors.append(f"installed {name}=={version} is not pinned in constraints.txt")
        elif version != pin:
            errors.append(f"installed {name}=={version} differs from the pin =={pin}")

    for name, pin in sorted(pins.items()):
        if name in installed:
            continue
        platforms = PLATFORM_ONLY.get(name)
        if platforms is not None and sys.platform not in platforms:
            continue
        errors.append(f"pinned {name}=={pin} is not installed")
    return errors


def main() -> int:
    errors = check()
    pins, _ = read_pins()
    print(f"constraints.txt: {len(pins)} exact pins; Python {sys.version.split()[0]} on {sys.platform}")
    for error in errors:
        print(f"ERROR: {error}")
    print("RESULT: CONSISTENT" if not errors else f"RESULT: {len(errors)} INCONSISTENCIES")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
