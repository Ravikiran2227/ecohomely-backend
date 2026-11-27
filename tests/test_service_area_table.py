"""T-B1: loading the per-pincode table from the owner's area list
(`app/service_area/table.py`): the SHA-256 check, the mapping rules and the
audited one-time seed. Synthetic files for every refusal; the real list is
`tests/data/VIZAG_SERVICE_AREAS_v1.csv` (byte-identical to the one in
`00_PROJECT_DOCUMENTATION`, checked below when that folder is present)."""

import hashlib
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

import app.db.models  # noqa: F401
from app.core.errors import ApiError, ErrorCode
from app.db.base import Base
from app.db.session import Database
from app.service_area.status_models import ServiceAreaAuditEvent, ServiceAreaPincode
from app.service_area.table import (
    INSTANT_PROMOTION_BLOCKED, VIZAG_SERVICE_AREAS_V1_SHA256, ServiceAreaTableError, load_service_area_table,
    seed_service_area_table,
)

CSV = Path(__file__).parent / "data" / "VIZAG_SERVICE_AREAS_v1.csv"
ORIGINAL = Path(__file__).resolve().parents[3] / "00_PROJECT_DOCUMENTATION" / "VIZAG_SERVICE_AREAS_v1.csv"
HEADER = "area,proposed_zone,pincode,regular_status,instant_wave,notes\n"
T0 = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
WAVE1 = {"530001", "530002", "530003", "530004", "530013", "530016", "530017", "530020", "530022"}
WAVE2 = {"530007", "530008", "530009", "530011", "530012", "530018", "530026", "530027", "530028", "530040",
         "530041", "530045", "530048", "530051", "530056", "530057", "531173"}
WAVE3 = {"530031", "530032", "530046", "530049", "530052", "530053", "530055", "531019", "531163"}


def write(tmp_path: Path, body: str, name: str = "areas.csv") -> tuple[Path, str]:
    path = tmp_path / name
    data = body.encode("utf-8")
    path.write_bytes(data)
    return path, hashlib.sha256(data).hexdigest()


def refused(tmp_path: Path, body: str, match: str) -> None:
    path, sha = write(tmp_path, body)
    with pytest.raises(ServiceAreaTableError, match=match):
        load_service_area_table(path, sha)


# --- the real list --------------------------------------------------------------------------------------------------------


def test_the_expected_hash_is_the_one_recorded_for_the_owner_list() -> None:
    assert VIZAG_SERVICE_AREAS_V1_SHA256.upper().startswith("32FA88F2")
    assert hashlib.sha256(CSV.read_bytes()).hexdigest() == VIZAG_SERVICE_AREAS_V1_SHA256


@pytest.mark.skipif(not ORIGINAL.exists(), reason="00_PROJECT_DOCUMENTATION is not beside this repository")
def test_the_test_copy_is_byte_identical_to_the_project_documentation_file() -> None:
    assert ORIGINAL.read_bytes() == CSV.read_bytes()


def test_the_real_list_has_57_areas_and_35_pincodes() -> None:
    table = load_service_area_table(CSV)
    assert (table.area_count, len(table.rows)) == (57, 35)
    assert table.sha256 == VIZAG_SERVICE_AREAS_V1_SHA256


def test_regular_is_live_everywhere() -> None:
    assert {r.regular_status.value for r in load_service_area_table(CSV).rows} == {"live"}


def test_instant_wave_1_is_pilot_and_the_other_waves_are_not_served() -> None:
    by_pin = {r.pincode: r for r in load_service_area_table(CSV).rows}
    assert {p for p, r in by_pin.items() if r.instant_status.value == "pilot"} == WAVE1
    assert {p for p, r in by_pin.items() if r.instant_status.value == "not_served"} == WAVE2 | WAVE3
    assert len(WAVE1) + len(WAVE2) + len(WAVE3) == 35 and not (WAVE1 & WAVE2 or WAVE2 & WAVE3 or WAVE1 & WAVE3)


def test_the_three_unconfirmed_pincodes_are_blocked_from_instant_promotion_and_only_those() -> None:
    assert INSTANT_PROMOTION_BLOCKED == {"531173", "530011", "531019"}
    rows = load_service_area_table(CSV).rows
    assert {r.pincode for r in rows if r.instant_promotion_blocked} == {"531173", "530011", "531019"}
    assert all(r.regular_status.value == "live" and r.instant_status.value == "not_served"
               for r in rows if r.instant_promotion_blocked)
    # Ganapuram's mark is on its area->pincode mapping only: 530004 is not blocked.
    assert not next(r for r in rows if r.pincode == "530004").instant_promotion_blocked


def test_one_zone_per_pincode_by_majority() -> None:
    zones = {r.pincode: r.zone for r in load_service_area_table(CSV).rows}
    assert zones["530003"] == "Central"        # Chinna Waltair keeps its own label, not the pincode's
    assert zones["530013"] == "North-Central"
    assert zones["530017"] == "Beach & East"


def test_an_area_with_two_pincodes_counts_for_both() -> None:
    by_pin = {r.pincode: r for r in load_service_area_table(CSV).rows}
    assert "Railway New Colony" in by_pin["530016"].areas and "Railway New Colony" in by_pin["530004"].areas
    assert "Duvada" in by_pin["530049"].areas and "Duvada" in by_pin["530055"].areas
    assert Counter(a for r in by_pin.values() for a in r.areas)["Duvada"] == 2


# --- refusals ---------------------------------------------------------------------------------------------------------------


def test_a_changed_file_is_refused_before_parsing(tmp_path: Path) -> None:
    body = CSV.read_text(encoding="utf-8").replace("530002,Live,Wave 1", "530002,Live,Wave 2", 1)
    path, _ = write(tmp_path, body)
    with pytest.raises(ServiceAreaTableError, match="SHA-256 does not match"):
        load_service_area_table(path)  # against the recorded hash


def test_a_hash_in_upper_case_is_accepted() -> None:
    assert load_service_area_table(CSV, VIZAG_SERVICE_AREAS_V1_SHA256.upper()).area_count == 57


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ServiceAreaTableError, match="cannot be read"):
        load_service_area_table(tmp_path / "nope.csv")


def test_the_header_must_be_exact(tmp_path: Path) -> None:
    refused(tmp_path, "area,zone,pincode,regular_status,instant_wave,notes\nA,Z,530001,Live,Wave 1,\n", "header")


def test_an_empty_list_is_refused(tmp_path: Path) -> None:
    refused(tmp_path, HEADER, "no areas")


@pytest.mark.parametrize("row, match", [
    ("A,Z,53001,Live,Wave 1,", "pincode"),
    ("A,Z,030001,Live,Wave 1,", "pincode"),
    ("A,Z,53000a,Live,Wave 1,", "pincode"),
    ("A,Z,530001 / 530001,Live,Wave 1,", "distinct"),
    ("A,Z,,Live,Wave 1,", "pincode"),
    ("A,Z,530001,Open,Wave 1,", "regular_status"),
    ("A,Z,530001,Live,Wave 4,", "instant_wave"),
    ("A,,530001,Live,Wave 1,", "required"),
    (",Z,530001,Live,Wave 1,", "required"),
    ("A,Z,530001,Live,Wave 1", "columns"),
])
def test_a_bad_row_is_refused(tmp_path: Path, row: str, match: str) -> None:
    refused(tmp_path, HEADER + row + "\n", match)


def test_a_zone_tie_is_refused_not_guessed(tmp_path: Path) -> None:
    refused(tmp_path, HEADER + "A,North,530001,Live,Wave 1,\nB,South,530001,Live,Wave 1,\n", "tie between zones")


def test_a_pincode_with_two_waves_or_two_regular_statuses_is_refused(tmp_path: Path) -> None:
    refused(tmp_path, HEADER + "A,Z,530001,Live,Wave 1,\nB,Z,530001,Live,Wave 2,\n", "different Instant waves")
    refused(tmp_path, HEADER + "A,Z,530001,Live,Wave 1,\nB,Z,530001,Pilot,Wave 1,\n", "different Regular statuses")


def test_a_blocked_pincode_must_exist_and_must_not_launch_as_instant(tmp_path: Path) -> None:
    refused(tmp_path, HEADER + "A,Z,530001,Live,Wave 1,\n", "blocked pincode.*not in the area list")
    rows = "".join(f"A{p},Z,{p},Live,Wave 2,\n" for p in ("530011", "531019"))
    refused(tmp_path, HEADER + rows + "B,Z,531173,Live,Wave 1,\n", "blocked from Instant promotion but would launch")


def test_a_file_that_is_not_utf8_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "latin.csv"
    path.write_bytes(HEADER.encode() + b"\xe9,Z,530001,Live,Wave 1,\n")
    with pytest.raises(ServiceAreaTableError, match="UTF-8"):
        load_service_area_table(path, hashlib.sha256(path.read_bytes()).hexdigest())


# --- the audited seed -----------------------------------------------------------------------------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Database:
    db = Database(f"sqlite:///{tmp_path / 'seed.db'}")
    Base.metadata.create_all(db.engine)
    return db


def test_seeding_loads_every_pincode_and_audits_each_product(database: Database) -> None:
    table = load_service_area_table(CSV)
    with database.session_factory() as db, db.begin():
        assert seed_service_area_table(db, table, actor="seed-script", now=T0) == 35
    with database.session_factory() as db:
        rows = {r.pincode: r for r in db.scalars(select(ServiceAreaPincode))}
        assert len(rows) == 35 and {r.city_id for r in rows.values()} == {"visakhapatnam"}
        assert {p for p, r in rows.items() if r.instant_promotion_blocked} == INSTANT_PROMOTION_BLOCKED
        assert {p for p, r in rows.items() if r.instant_status == "pilot"} == WAVE1
        events = list(db.scalars(select(ServiceAreaAuditEvent)))
        assert len(events) == 70 and {e.event_type for e in events} == {"seeded"}
        assert {e.actor_id for e in events} == {"seed-script"}
        assert all(table.sha256 in (e.reason or "") for e in events)
        assert Counter(e.product for e in events) == {"regular": 35, "instant": 35}


def test_seeding_runs_once_and_never_overwrites_a_governed_status(database: Database) -> None:
    table = load_service_area_table(CSV)
    with database.session_factory() as db, db.begin():
        seed_service_area_table(db, table, actor="seed-script", now=T0)
        db.get(ServiceAreaPincode, "530002").regular_status = "waitlist"  # type: ignore[union-attr]
    with database.session_factory() as db:
        with pytest.raises(ApiError) as error:
            seed_service_area_table(db, table, actor="seed-script", now=T0)
        assert error.value.code is ErrorCode.CONFLICT and error.value.details["reason"] == "already_seeded"
        assert db.get(ServiceAreaPincode, "530002").regular_status == "waitlist"  # type: ignore[union-attr]


@pytest.mark.parametrize("actor", ["", "  ", None])
def test_seeding_needs_an_actor(database: Database, actor: str | None) -> None:
    with database.session_factory() as db:
        with pytest.raises(ApiError) as error:
            seed_service_area_table(db, load_service_area_table(CSV), actor=actor, now=T0)  # type: ignore[arg-type]
        assert error.value.details["reason"] == "actor_required"
        assert db.scalar(select(ServiceAreaPincode.pincode)) is None
