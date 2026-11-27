"""Marketing step 1-2 (handover 10N, contract 17 Roles, 17.5, 17.6): the MK role and D8, the agency access register,
its two-person grant, immediate revokes, monthly reviews, the reminder task and the Social Media tile. Entra-shaped
staff tokens, SQLite with real transactions. Synthetic data only; no network."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.marketing.agencies import run_reminders
from app.marketing.agency_models import AgencyAccessNotice, AgencyPerson
from app.scheduler import runner
from app.staff.models import StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from tests.conftest import make_settings
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who
from tests.production_auth import TENANT

OPS = f"{API}/operations"
ON = {"marketing_enabled": True, "social_media_tool_url": "https://postiz.example.test/app"}
EXTRA = {"mk1": ["mk"], "mk2": ["mk"], "dh8": ["dh"], "sa1": ["sa"], "sm1": ["sm"], "sm2": ["sm"], "dh13": ["dh"]}
AGENCY = {"name": "Bright Social", "contract_start": "2030-01-01", "contract_end": "2030-03-31",
          "contact_name": "Ravi Kumar", "contact_email": "ravi@bright.example"}
PERSON = {"name": "Asha Rao", "postiz_username": "asha.bright", "channels": ["instagram", "facebook"],
          "from": "2030-01-02", "to": "2030-01-31"}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _setup_extra_staff(database: Database) -> None:
    """MK x2 and the D8 head (campaigns), SM x2 and the D13 head (agency register, 10P), an SA (on top of seed_staff)."""
    with database.session_factory() as s, s.begin():
        for name, roles in EXTRA.items():
            s.add(StaffMember(id=f"stf-{name}", entra_tenant_id=TENANT, entra_object_id=f"oid-{name}",
                              display_name=name, active=True))
            s.flush()
            for role in roles:
                s.add(StaffRoleGrant(id=f"g-{name}-{role}", staff_id=f"stf-{name}", role=role, granted_by="test"))
        s.add(StaffDepartmentAssignment(id="d-dh8", staff_id="stf-dh8", department="D8", is_head=True,
                                        granted_by="test"))
        s.add(StaffDepartmentAssignment(id="d-dh13", staff_id="stf-dh13", department="D13", is_head=True,
                                        granted_by="test"))


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    _setup_extra_staff(seeded_database)
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _agency(client: TestClient, **change: Any) -> dict[str, Any]:
    made = client.post(f"{OPS}/agencies", headers=who("sm1"), json={**AGENCY, **change})
    assert made.status_code == 201, made.text
    return made.json()


def _person(client: TestClient, agency: str, **change: Any) -> dict[str, Any]:
    made = client.post(f"{OPS}/agencies/{agency}/people", headers=who("sm1"), json={**PERSON, **change})
    assert made.status_code == 201, made.text
    return made.json()


def _propose(client: TestClient, person: str, by: str = "sm1", **change: Any) -> Any:
    return client.post(f"{OPS}/agency-people/{person}/grant-proposals", headers=who(by),
                       json={"channels": ["instagram"], "from": "2030-01-02", "to": "2030-01-31",
                             "reason_code": "new_agency", **change})


def _kinds(db: Database, subject: str) -> list[str]:
    with db.session_factory() as s:
        return [e.kind for e in s.scalars(select(StaffAuditEvent).where(StaffAuditEvent.subject == subject)
                                          .order_by(StaffAuditEvent.id))]


def _status(db: Database, person: str) -> str:
    with db.session_factory() as s:
        return s.get(AgencyPerson, person).status


# --- roles and switches ------------------------------------------------------------------------------------------


def test_the_routes_need_the_switch_and_marketing_roles(db: Database, tmp_path: Path, clock: Clock,
                                                        client: TestClient) -> None:
    off = next(gates_app(db, tmp_path / "kyc2", now=clock))
    assert off.get(f"{OPS}/agencies", headers=who("sm1")).status_code == 404
    for name in ("sm1", "dh13", "sa1", "au1"):
        assert client.get(f"{OPS}/agencies", headers=who(name)).status_code == 200, name
    for name in ("io1", "fo1", "dh4", "cs1", "mk1", "dh8"):  # 10P: the register moved from D8 to D13
        refused = client.get(f"{OPS}/agencies", headers=who(name))
        assert refused.status_code == 403 and reason(refused) == "department_scope", name
    assert client.post(f"{OPS}/agencies", headers=who("sa1"), json=AGENCY).status_code == 403  # SA views only
    assert client.post(f"{OPS}/agencies", headers=who("dh13"), json=AGENCY).status_code == 201  # the head writes
    tasks = {t.name: t for t in runner.TASKS}
    assert tasks["agency_access_reminders"].enabled(make_settings(**ON))
    assert not tasks["agency_access_reminders"].enabled(make_settings())


def test_secrets_are_never_accepted(client: TestClient, db: Database) -> None:
    agency = _agency(client)
    for bad in ({"password": "x"}, {"api_token": "x"}, {"name": "Asha password: hunter2"},
                {"postiz_username": "a" * 40}):
        refused = client.post(f"{OPS}/agencies/{agency['id']}/people", headers=who("sm1"), json={**PERSON, **bad})
        assert refused.status_code == 422 and reason(refused) == "secret_not_allowed", (bad, refused.text)
    refused = client.post(f"{OPS}/agencies", headers=who("sm1"), json={**AGENCY, "contact_name": "Bearer abc"})
    assert reason(refused) == "secret_not_allowed"
    with db.session_factory() as s:
        assert s.scalar(select(AgencyPerson.id)) is None  # nothing stored


# --- E-390 / E-391 -------------------------------------------------------------------------------------------------


def test_agencies_and_people_stay_inside_the_contract(client: TestClient) -> None:
    agency = _agency(client)
    assert agency["status"] == "active" and agency["contact_name"] == "Ravi Kumar"
    listed = client.get(f"{OPS}/agencies", headers=who("sm1")).json()["items"][0]
    assert listed["contact_name"] == "Ravi K." and listed["contact_email"] == "r***@bright.example"  # masked list
    assert client.get(f"{OPS}/agencies/{agency['id']}", headers=who("au1")).json()["contact_name"] == "Ravi K."
    assert reason(client.post(f"{OPS}/agencies", headers=who("sm1"),
                              json={**AGENCY, "contract_end": "2029-12-01"})) == "contract_invalid"
    person = _person(client, agency["id"])
    assert person["status"] == "no_access" and person["channels"] == ["facebook", "instagram"]
    late = client.post(f"{OPS}/agencies/{agency['id']}/people", headers=who("sm1"), json={**PERSON, "to": "2030-05-01"})
    assert late.status_code == 422 and reason(late) == "outside_contract"
    shorten = client.patch(f"{OPS}/agencies/{agency['id']}", headers=who("sm1"), json={"contract_end": "2030-01-15"})
    assert reason(shorten) == "outside_contract"  # a person's access would run past it
    assert client.patch(f"{OPS}/agencies/{agency['id']}", headers=who("sm1"),
                        json={"contract_end": "2030-02-28"}).json()["contract_end"] == "2030-02-28"
    assert client.post(f"{OPS}/agencies/{agency['id']}/people", headers=who("sm1"),
                       json={**PERSON, "channels": ["tiktok"]}).status_code == 422


# --- E-392 .. E-395 ------------------------------------------------------------------------------------------------


def test_a_grant_needs_mk_then_a_different_d8_head_then_the_postiz_admin(client: TestClient, db: Database) -> None:
    person = _person(client, _agency(client)["id"])["id"]
    assert _propose(client, person, by="dh13").status_code == 403  # only SM proposes
    assert reason(_propose(client, person, to=None)) == "end_date_required"
    assert reason(_propose(client, person, to="2030-06-01")) == "outside_contract"
    grant = _propose(client, person)
    assert grant.status_code == 201 and grant.json()["state"] == "pending", grant.text
    gid = grant.json()["id"]
    assert reason(_propose(client, person, by="sm2")) == "already_pending"
    assert _status(db, person) == "grant_pending"
    queue = client.get(f"{OPS}/departments/D13/queue", headers=who("dh13"), params={"kind": "agency_access_grant"})
    assert queue.status_code == 200 and [i["ref"] for i in queue.json()["items"]] == [gid], queue.text
    decide = f"{OPS}/agency-grants/{gid}/decision"
    assert client.post(decide, headers=who("sm2"), json={"decision": "approve"}).status_code == 403  # not a head
    assert client.post(decide, headers=who("sa1"), json={"decision": "approve"}).status_code == 403
    assert reason(client.post(decide, headers=who("dh13"), json={"decision": "reject"})) == "reason_required"
    approved = client.post(decide, headers=who("dh13"), json={"decision": "approve"})
    assert approved.status_code == 200 and approved.json()["person_status"] == "grant_approved", approved.text
    assert reason(client.post(decide, headers=who("dh13"), json={"decision": "approve"})) == "already_decided"
    applied = client.post(f"{OPS}/agency-people/{person}/applied", headers=who("sa1"),
                          json={"action": "granted", "applied_at": "2030-01-01T05:00:00Z"})
    assert applied.status_code == 200 and applied.json()["status"] == "active"
    assert applied.json()["channels"] == ["instagram"]  # the approved grant's channels
    assert client.post(f"{OPS}/agency-people/{person}/applied", headers=who("sa1"),
                       json={"action": "granted", "applied_at": "2030-01-01T05:00:00Z"}).status_code == 409
    assert _kinds(db, gid) == ["agency.grant_proposed", "agency.grant_approved"]


def test_the_proposer_never_decides_even_as_the_d8_head(client: TestClient, db: Database) -> None:
    with db.session_factory() as s, s.begin():
        s.add(StaffRoleGrant(id="g-dh13-sm", staff_id="stf-dh13", role="sm", granted_by="test"))
    person = _person(client, _agency(client)["id"])["id"]
    gid = _propose(client, person, by="dh13").json()["id"]
    own = client.post(f"{OPS}/agency-grants/{gid}/decision", headers=who("dh13"), json={"decision": "approve"})
    assert own.status_code == 409 and reason(own) == "separation_of_duties"


def test_revoke_is_one_person_and_immediate(client: TestClient, db: Database) -> None:
    agency = _agency(client)["id"]
    never = _person(client, agency)["id"]
    revoked = client.post(f"{OPS}/agency-people/{never}/revoke", headers=who("sm2"), json={"reason_code": "other"})
    assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"  # no access was ever applied
    active = _person(client, agency, postiz_username="b.bright")["id"]
    gid = _propose(client, active).json()["id"]
    client.post(f"{OPS}/agency-grants/{gid}/decision", headers=who("dh13"), json={"decision": "approve"})
    client.post(f"{OPS}/agency-people/{active}/applied", headers=who("sm1"),
                json={"action": "granted", "applied_at": "2030-01-01T05:00:00Z"})
    pending = _person(client, agency, postiz_username="c.bright")["id"]
    pgid = _propose(client, pending).json()["id"]
    emergency = client.post(f"{OPS}/agencies/{agency}/revoke-all", headers=who("sa1"),
                            json={"reason_code": "security"})
    assert emergency.status_code == 200 and emergency.json()["emergency"] is True, emergency.text
    assert {p["id"]: p["status"] for p in emergency.json()["revoked"]} == {active: "revoke_pending",
                                                                           pending: "revoked"}
    grants = {g["id"]: g["state"] for g in client.get(f"{OPS}/agency-grants", headers=who("au1")).json()["items"]}
    assert grants[pgid] == "withdrawn"
    assert client.post(f"{OPS}/agency-people/{active}/revoke", headers=who("sm1"),
                       json={"reason_code": "other"}).status_code == 409  # already revoked here
    done = client.post(f"{OPS}/agency-people/{active}/applied", headers=who("sa1"),
                       json={"action": "revoked", "applied_at": "2030-01-01T05:30:00Z"})
    assert done.json()["status"] == "revoked"
    assert "agency.emergency_revoke" in _kinds(db, active)
    with db.session_factory() as s:
        alerts = {(n.subject, n.kind, n.recipients) for n in s.scalars(select(AgencyAccessNotice))}
    assert (active, "revoke_alert", "DH(D13),SA") in alerts
    assert client.post(f"{OPS}/agency-people/{active}/revoke", headers=who("au1"),
                       json={"reason_code": "other"}).status_code == 403  # AU reads only


# --- E-396 / E-397 -------------------------------------------------------------------------------------------------


def test_reviews_and_the_reminder_task(client: TestClient, db: Database, clock: Clock) -> None:
    agency = _agency(client)["id"]
    person = _person(client, agency, to="2030-01-08")["id"]
    gid = _propose(client, person, to="2030-01-08").json()["id"]
    client.post(f"{OPS}/agency-grants/{gid}/decision", headers=who("dh13"), json={"decision": "approve"})
    client.post(f"{OPS}/agency-people/{person}/applied", headers=who("sm1"),
                json={"action": "granted", "applied_at": "2030-01-01T05:00:00Z"})
    first = run_reminders(db, NOW)  # 1 Jan (IST): the person ends on 8 Jan -> the 7-day reminder
    assert first["notices"] == [{"subject": person, "kind": "end_7d"}] and first["expired"] == []
    assert run_reminders(db, NOW)["notices"] == []  # once only
    assert run_reminders(db, datetime(2030, 1, 7, 6, 0, tzinfo=UTC))["notices"] == [
        {"subject": person, "kind": "end_1d"}]
    after = run_reminders(db, datetime(2030, 1, 9, 6, 0, tzinfo=UTC))
    assert after["expired"] == [person] and _status(db, person) == "expired_revoke_pending"
    assert run_reminders(db, datetime(2030, 2, 7, 6, 0, tzinfo=UTC))["notices"] == [
        {"subject": "review-2030-01", "kind": "review_missing"}]  # no January review by 7 Feb
    review = client.post(f"{OPS}/agency-access/reviews", headers=who("dh13"),
                         json={"period": "2030-02", "checked_people": [person], "note": "all checked"})
    assert review.status_code == 201 and review.json()["checked"] == 1
    assert reason(client.post(f"{OPS}/agency-access/reviews", headers=who("dh13"),
                              json={"period": "2030-02", "checked_people": ["ap-nobody"]})) == "unknown_people"
    listing = client.get(f"{OPS}/agency-access", headers=who("au1"), params={"ends_before": "2030-02-01"}).json()
    assert [i["id"] for i in listing["items"]] == [person] and listing["last_review"]["period"] == "2030-02"
    clock.now = datetime(2030, 1, 9, 6, 0, tzinfo=UTC)
    report = runner._agency_access_reminders(db, make_settings(**ON), clock)[1]
    assert report["notifier"] == "mock" and report["command"] == "agency-access-reminders"


# --- E-398 ------------------------------------------------------------------------------------------------------


def test_the_social_media_tile_and_its_url_rules(client: TestClient) -> None:
    tile = client.get(f"{OPS}/settings/social-media-tile", headers=who("sm1"))
    assert tile.json() == {"enabled": True, "postiz_url": "https://postiz.example.test/app"}
    assert client.get(f"{OPS}/settings/social-media-tile", headers=who("io1")).status_code == 403
    for bad in ("http://postiz.example.test", "https://user:pw@postiz.example.test", "https://postiz.example.test/?t=1",
                "https://postiz.example.test/#frag", "postiz.example.test"):
        with pytest.raises(ValueError, match="SOCIAL_MEDIA_TOOL_URL"):
            make_settings(social_media_tool_url=bad)
    assert make_settings(social_media_tool_url="").social_media_tool_url == ""


def test_staff_admin_refuses_mk_with_fa(client: TestClient) -> None:
    from app.staff.departments import combination_problem
    from app.staff.models import StaffRole

    assert "MK and FA" in (combination_problem(frozenset({StaffRole.MK, StaffRole.FA})) or "")
    assert NOW + timedelta(days=0) == NOW
