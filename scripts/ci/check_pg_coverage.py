"""M9c.3.2: fail CI when PostgreSQL tests were silently skipped.

    python scripts/ci/check_pg_coverage.py JUNIT_XML [--min-tests N]

The PostgreSQL suites skip themselves when `ECOHOMELY_TEST_POSTGRES_URL` is
not set (their skip reason names that variable), so a broken service
container would otherwise turn them into a green run. This reads pytest's
JUnit XML and fails when:

- any test was skipped with a reason that mentions ECOHOMELY_TEST_POSTGRES_URL;
- any test failed or errored (belt and braces; pytest already exits non-zero);
- fewer than --min-tests tests ran (an empty/partial collection).

Other skips (e.g. the opt-in live Azure suite, SQLite-only parametrisations
documented as "PostgreSQL only") are listed but allowed. Read-only.
"""

import argparse
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

PG_SKIP_MARKER = "ECOHOMELY_TEST_POSTGRES_URL"


def summarize(path: Path) -> dict[str, object]:
    root = ET.parse(path).getroot()
    cases = list(root.iter("testcase"))
    skipped: Counter[str] = Counter()
    pg_skipped: list[str] = []
    failed: list[str] = []
    for case in cases:
        test_id = f"{case.get('classname')}::{case.get('name')}"
        for child in case:
            if child.tag == "skipped":
                reason = (child.get("message") or child.text or "").strip()
                skipped[reason] += 1
                if PG_SKIP_MARKER in reason:
                    pg_skipped.append(test_id)
            elif child.tag in ("failure", "error"):
                failed.append(test_id)
    total = len(cases)
    n_skipped = sum(skipped.values())
    return {"total": total, "skipped": skipped, "n_skipped": n_skipped, "pg_skipped": pg_skipped,
            "failed": failed, "passed": total - n_skipped - len(failed)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("junit_xml", type=Path)
    parser.add_argument("--min-tests", type=int, default=1)
    args = parser.parse_args(argv)

    s = summarize(args.junit_xml)
    print(f"tests: {s['total']}  passed: {s['passed']}  skipped: {s['n_skipped']}  failed/errored: "
          f"{len(s['failed'])}")
    for reason, count in sorted(s["skipped"].items(), key=lambda kv: -kv[1]):
        print(f"  skipped x{count}: {reason}")
    errors = []
    if s["pg_skipped"]:
        errors.append(f"{len(s['pg_skipped'])} PostgreSQL tests were skipped because "
                      f"{PG_SKIP_MARKER} was unavailable, e.g. {s['pg_skipped'][0]}")
    if s["failed"]:
        errors.append(f"{len(s['failed'])} tests failed or errored, e.g. {s['failed'][0]}")
    if s["total"] < args.min_tests:
        errors.append(f"only {s['total']} tests in the report, expected at least {args.min_tests}")
    for error in errors:
        print(f"ERROR: {error}")
    print("RESULT: OK" if not errors else "RESULT: FAILED")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
