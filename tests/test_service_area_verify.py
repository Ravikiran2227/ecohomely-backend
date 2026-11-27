"""M6: the read-only Ops coverage report (`python -m app.service_area.verify`).

Facts from the existing coverage, eligibility and schedule records; a
verdict only against Owner-given thresholds (none by default); nothing
written. Synthetic test data only (`service_area_fixtures`)."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from app.db.session import Database
from app.jobs.models import Job
from app.service_area import verify
from app.service_area.config import load_service_area
from app.service_area.verify import NOT_EVALUATED, Thresholds, build_report
from app.territories.coverage import TerritoryCoverageService
from app.territories.models import ServiceTerritory, WorkerServiceTerritory
from tests.conftest import TEST_DATABASE_URL, make_settings, schedule_every_day
from tests.service_area_fixtures import PIN_A, PIN_B, PIN_OFF, TERRITORY_A, TERRITORY_B, write_config

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _coverage(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add_all([
            ServiceTerritory(id="t-test-sa-a", name="TEST A (synthetic)", code=TERRITORY_A, active=True),
            ServiceTerritory(id="t-test-sa-b", name="TEST B (synthetic)", code=TERRITORY_B, active=True),
        ])
        session.flush()
        session.add_all([
            WorkerServiceTerritory(id="wst-sa-1", worker_id="w-1001", territory_id="t-test-sa-a", active=True),
            WorkerServiceTerritory(id="wst-sa-2", worker_id="w-2002", territory_id="t-test-sa-a", active=True),
        ])
    schedule_every_day(seeded_database, "w-1001")


def _reports(db: Database, path: Path, thresholds: Thresholds = Thresholds()) -> dict[str, Any]:
    config = load_service_area(path, require_enabled=False)
    with db.session_factory() as session:
        reports = build_report(session, config, NOW, 7, thresholds)
        assert not session.new and not session.dirty and not session.deleted
        session.rollback()
    return {r.pincode: r for r in reports}


def test_facts_come_from_the_existing_coverage_records(seeded_database: Database, tmp_path: Path) -> None:
    reports = _reports(seeded_database, write_config(tmp_path))
    a, b, off = reports[PIN_A], reports[PIN_B], reports[PIN_OFF]

    assert (a.territory, a.territory_name, a.covering_workers, a.employees, a.vendor_workers) == (
        "active", "TEST A (synthetic)", 2, 1, 1)
    with seeded_database.session_factory() as session:
        expected = TerritoryCoverageService(session).territory_coverage("t-test-sa-a").service_workers
    assert a.service_workers == {service: len(ids) for service, ids in expected.items()}
    assert (a.scheduled_days, a.days_checked) == (7, 7)  # only w-1001 has a schedule

    assert (b.territory, b.covering_workers, b.scheduled_days) == ("active", 0, 0)
    assert set(b.service_workers.values()) == {0}
    assert (off.enabled, off.territory, off.covering_workers) == (False, "not_set", 0)
    assert {r.verdict for r in reports.values()} == {NOT_EVALUATED}  # no Owner thresholds given


def test_missing_and_inactive_territories(seeded_database: Database, tmp_path: Path) -> None:
    def codes(document: dict[str, Any]) -> None:
        document["pincodes"][0]["territory_code"] = "TEST-NOPE"
        document["pincodes"][2]["territory_code"] = TERRITORY_B
    with seeded_database.session_factory() as session, session.begin():
        session.get(ServiceTerritory, "t-test-sa-b").active = False  # type: ignore[union-attr]
    reports = _reports(seeded_database, write_config(tmp_path, edit_config=codes))
    assert reports[PIN_A].territory == "missing"
    assert reports[PIN_B].territory == reports[PIN_OFF].territory == "inactive"
    assert reports[PIN_B].covering_workers == 0


def test_verdicts_only_against_given_thresholds(seeded_database: Database, tmp_path: Path) -> None:
    reports = _reports(seeded_database, write_config(tmp_path),
                       Thresholds(min_workers=2, min_scheduled_days=7))
    assert (reports[PIN_A].verdict, reports[PIN_A].failures) == ("PASS", [])
    assert reports[PIN_B].verdict == "FAIL"
    assert reports[PIN_B].failures == ["0 covering worker(s) < 2", "0 scheduled day(s) < 7"]
    assert reports[PIN_OFF].failures[0] == "territory not_set"

    strict = _reports(seeded_database, write_config(tmp_path / "x"), Thresholds(min_workers=3))
    assert strict[PIN_A].failures == ["2 covering worker(s) < 3"]


def test_required_services(seeded_database: Database, tmp_path: Path) -> None:
    reports = _reports(seeded_database, write_config(tmp_path), Thresholds(require_services=("cleaning",)))
    covered = reports[PIN_A].service_workers["cleaning"] > 0
    assert reports[PIN_A].verdict == ("PASS" if covered else "FAIL")
    assert "no eligible covering worker for cleaning" in reports[PIN_B].failures
    with pytest.raises(ValueError, match="unknown service"):
        _reports(seeded_database, write_config(tmp_path / "y"), Thresholds(require_services=("nope",)))


def test_command_is_read_only_and_never_prints_the_database_url(
        seeded_database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("app.core.config.get_settings", lambda: make_settings())
    monkeypatch.setattr("app.db.session.Database", lambda url: seeded_database)

    def counts() -> tuple[int, int, int]:
        with seeded_database.session_factory() as session:
            return tuple(session.scalar(select(func.count()).select_from(m)) or 0  # type: ignore[return-value]
                         for m in (Job, ServiceTerritory, WorkerServiceTerritory))

    before = counts()
    assert verify.main(["--config", str(write_config(tmp_path)), "--min-workers", "1"]) == 0
    out = capsys.readouterr().out
    document = json.loads(out)
    assert document["report"] == "service-area coverage (read-only)"
    assert [p["pincode"] for p in document["pincodes"]] == [PIN_A, PIN_B, PIN_OFF]
    assert document["thresholds"]["min_workers"] == 1
    assert TEST_DATABASE_URL not in out and "test:test" not in out
    assert counts() == before


def test_command_rejects_bad_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert verify.main(["--config", str(tmp_path / "absent.json")]) == 2
    assert "Invalid service-area configuration" in capsys.readouterr().err
    assert verify.main(["--config", str(write_config(tmp_path)), "--days", "0"]) == 2
