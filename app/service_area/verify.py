"""Read-only Ops coverage report for the service-area config (M6).

    python -m app.service_area.verify --config <path> [--days 7]
        [--min-workers N] [--min-scheduled-days N] [--require-services a,b]

For every LISTED pincode (enabled or not), from the existing records only
(Module 31 coverage: active worker + active assignment + active territory;
Module 27 eligibility; Module 34/35 work schedules):

  territory           exists / active, by the entry's territory_code
  covering workers    total, employees, vendor workers
  service coverage    covering workers eligible for each catalog service
  scheduled days      local dates in the next N days on which at least one
                      covering worker has a working block

The thresholds are Owner decisions and have NO defaults. Without any, the
verdict is NOT_EVALUATED (facts only); with them, PASS or FAIL. The
report is JSON on stdout, to attach as a pincode's `evidence_ref`.

Nothing is written: the session is read-only (PostgreSQL `SET TRANSACTION
READ ONLY`) and always rolled back. The database URL is never printed."""

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.auth.identity import WorkforceType
from app.eligibility.catalog import SERVICES
from app.schedule.service import SCHEDULE_TIMEZONE
from app.schedule.service import _working_blocks as working_blocks  # read-only helper, same codebase
from app.service_area.config import ServiceAreaConfig, ServiceAreaConfigError, load_service_area
from app.territories.coverage import TerritoryCoverageService
from app.territories.models import ServiceTerritory

NOT_EVALUATED = "NOT_EVALUATED"


@dataclass(frozen=True)
class Thresholds:
    """Owner-decided minimums; None = not given."""

    min_workers: int | None = None
    min_scheduled_days: int | None = None
    require_services: tuple[str, ...] = ()

    @property
    def given(self) -> bool:
        return self.min_workers is not None or self.min_scheduled_days is not None or bool(self.require_services)


@dataclass
class PincodeReport:
    pincode: str
    enabled: bool
    territory_code: str
    territory: str  # "active", "inactive", "missing" or "not_set"
    territory_name: str | None = None
    covering_workers: int = 0
    employees: int = 0
    vendor_workers: int = 0
    service_workers: dict[str, int] = field(default_factory=dict)
    scheduled_days: int = 0
    days_checked: int = 0
    verdict: str = NOT_EVALUATED
    failures: list[str] = field(default_factory=list)


def _scheduled_days(db: Session, worker_ids: list[str], now: datetime, days: int) -> int:
    today = now.astimezone(SCHEDULE_TIMEZONE).date()
    return sum(1 for offset in range(days)
               if any(working_blocks(db, worker_id, today + timedelta(days=offset)) for worker_id in worker_ids))


def _verdict(report: PincodeReport, thresholds: Thresholds) -> None:
    if not thresholds.given:
        return
    if report.territory != "active":
        report.failures.append(f"territory {report.territory}")
    if thresholds.min_workers is not None and report.covering_workers < thresholds.min_workers:
        report.failures.append(f"{report.covering_workers} covering worker(s) < {thresholds.min_workers}")
    if thresholds.min_scheduled_days is not None and report.scheduled_days < thresholds.min_scheduled_days:
        report.failures.append(f"{report.scheduled_days} scheduled day(s) < {thresholds.min_scheduled_days}")
    for service_id in thresholds.require_services:
        if not report.service_workers.get(service_id):
            report.failures.append(f"no eligible covering worker for {service_id}")
    report.verdict = "FAIL" if report.failures else "PASS"


def build_report(db: Session, config: ServiceAreaConfig, now: datetime, days: int,
                 thresholds: Thresholds = Thresholds()) -> list[PincodeReport]:
    unknown = [s for s in thresholds.require_services if s not in SERVICES]
    if unknown:
        raise ValueError(f"unknown service id(s): {', '.join(unknown)}")
    coverage = TerritoryCoverageService(db)
    reports = []
    for entry in config.entries:
        report = PincodeReport(pincode=entry.pincode, enabled=entry.enabled, territory_code=entry.territory_code,
                               territory="not_set", days_checked=days)
        territory = (db.scalar(select(ServiceTerritory).where(ServiceTerritory.code == entry.territory_code))
                     if entry.territory_code else None)
        if entry.territory_code and territory is None:
            report.territory = "missing"
        elif territory is not None:
            report.territory = "active" if territory.active else "inactive"
            report.territory_name = territory.name
            covered = coverage.territory_coverage(territory.id)
            workers = covered.workers
            report.covering_workers = len(workers)
            report.employees = sum(1 for w in workers if w.workforce_type == WorkforceType.EMPLOYEE.value)
            report.vendor_workers = sum(1 for w in workers if w.workforce_type == WorkforceType.VENDOR_WORKER.value)
            report.service_workers = {s: len(ids) for s, ids in covered.service_workers.items()}
            report.scheduled_days = _scheduled_days(db, [w.id for w in workers], now, days)
        _verdict(report, thresholds)
        reports.append(report)
    return reports


def report_document(config: ServiceAreaConfig, reports: list[PincodeReport], now: datetime, days: int,
                    thresholds: Thresholds) -> dict[str, Any]:
    return {
        "report": "service-area coverage (read-only)",
        "generated_at": now.isoformat(),
        "city": config.city,
        "config_sha256": config.config_sha256,
        "boundary_sha256": config.boundary_sha256,
        "boundary_source": config.boundary_source,
        "boundary_licence": config.boundary_licence,
        "days_checked": days,
        "thresholds": asdict(thresholds) if thresholds.given else "not given (Owner decision): verdicts NOT_EVALUATED",
        "pincodes": [asdict(r) for r in reports],
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.service_area.verify", description=__doc__.split("\n")[0])
    parser.add_argument("--config", required=True, help="path to the service-area config JSON")
    parser.add_argument("--days", type=int, default=7, help="days ahead to check schedules (1-60, default 7)")
    parser.add_argument("--min-workers", type=int, default=None)
    parser.add_argument("--min-scheduled-days", type=int, default=None)
    parser.add_argument("--require-services", default="", help="comma-separated catalog service ids")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not 1 <= args.days <= 60:
        print("--days must be 1-60", file=sys.stderr)
        return 2
    thresholds = Thresholds(args.min_workers, args.min_scheduled_days,
                            tuple(s.strip() for s in args.require_services.split(",") if s.strip()))
    try:
        config = load_service_area(args.config, require_enabled=False)
    except ServiceAreaConfigError as exc:
        print(f"Invalid service-area configuration: {exc}", file=sys.stderr)
        return 2

    from app.core.config import get_settings
    from app.db.session import Database

    database = Database(get_settings().database_url)
    now = datetime.now(UTC)
    try:
        with database.session_factory() as session:
            try:
                if session.bind is not None and session.bind.dialect.name == "postgresql":
                    session.execute(text("SET TRANSACTION READ ONLY"))
                reports = build_report(session, config, now, args.days, thresholds)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            finally:
                session.rollback()
    finally:
        database.dispose()
    print(json.dumps(report_document(config, reports, now, args.days, thresholds), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
