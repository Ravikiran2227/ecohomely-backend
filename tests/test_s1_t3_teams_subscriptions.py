"""S1-T3 (FINAL_BUILD_PACK section 3.1; PROPOSED contract R1 sections 2 and 3; E-03, E-141 to E-149): Team partners and
partner subscription billing. SQLite with real transactions; the dev applicant token, Entra-shaped staff tokens and the
mock payment provider. Synthetic data only; no network."""

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.audit.models import StaffAuditEvent
from app.core.config_check import _billing_errors
from app.db.session import Database
from app.dispatch.service import DispatchService, ExclusionReason
from app.gates.models import WorkerSubscription
from app.jobs.models import Job
from app.payments.provider import mock_payment_signature, mock_webhook_signature
from app.scheduler import runner
from app.subscriptions import service as billing
from app.subscriptions.models import SubscriptionOrder
from app.teams import service as teams
from app.teams.models import WorkerTeamInvite, WorkerTeamMember
from app.workers.models import Worker
from tests.conftest import bearer, make_settings
from tests.gates_support import (
    API, NOW, SERVABLE, _complete_training, _first_course, applicant, gates_app, key, reason, seed_staff,
    submit_all_documents, who,
)

ON = {"instant_teams_enabled": True, "subscription_billing_enabled": True, "instant_pricing_enabled": True,
      "instant_payments_enabled": True}
SOLO_PRICE, TEAM_PRICE = 99_900, 399_900  # PROVISIONAL test values (config defaults; owner input)


def phone(n: int) -> str:
    return f"+91900000001{n}"


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _partner(client: TestClient, db: Database, n: int, upto: str, *, team: bool = False) -> dict[str, Any]:
    """gate1, apply (optionally `partner_type: team`), verify, trial, activate (training + activation)."""
    steps = ["gate1", "apply", "verify", "trial", "activate"]
    p = applicant(n)
    out: dict[str, Any] = {"applicant": p, "n": n}
    client.put(f"{API}/operations/partner-identities/uid-p{n}/regular-approval", headers=who("pm1"),
               json={"regular_approval_ref": f"FS-{n}", "reason_code": "regular_approved"}).raise_for_status()
    if steps.index(upto) >= 1:
        body: dict[str, Any] = {"name": "Kiran Rao", "service_categories": ["cleaning"], "home_pincode": SERVABLE,
                                "requested_pincodes": [SERVABLE]}
        if team:
            body["partner_type"] = "team"
        created = client.post(f"{API}/worker/applications", headers=p, json=body)
        assert created.status_code == 201, created.text
        out["application_id"] = created.json()["id"]
        submit_all_documents(client, p)
    if steps.index(upto) >= 2:
        _verify(client, out)
    if steps.index(upto) >= 3:
        trial = client.post(f"{API}/worker/subscription/trial", headers={**p, **key(100 + n)})
        assert trial.status_code == 201, trial.text
    if steps.index(upto) >= 4:
        _activate(client, db, out)
    return out


def _verify(client: TestClient, out: dict[str, Any]) -> None:
    base = f"{API}/operations/worker-applications/{out['application_id']}"
    assert client.post(f"{base}/start-review", headers=who("vo1")).status_code == 200
    for doc in ("aadhaar", "bank", "photo"):
        assert client.post(f"{base}/documents/{doc}/decision", headers=who("vo1"),
                           json={"decision": "verified"}).status_code == 200
    decided = client.post(f"{base}/decision", headers=who("vo1"), json={
        "decision": "approved", "reason_code": "kyc_ok", "service_pincodes": [SERVABLE]})
    assert decided.status_code == 200, decided.text
    out["worker_id"] = decided.json()["worker_id"]


def _activate(client: TestClient, db: Database, out: dict[str, Any]) -> None:
    assigned = client.post(f"{API}/operations/workers/{out['worker_id']}/training", headers=who("tr1"),
                           json={"training_id": _first_course()})
    assert assigned.status_code == 200, assigned.text
    _complete_training(client, db, out["worker_id"], assigned.json()["id"])
    assert client.post(f"{API}/operations/training/{assigned.json()['id']}/assessment", headers=who("tr1"),
                       json={"result": "pass", "score": 90}).status_code == 200
    activated = client.post(f"{API}/operations/workers/{out['worker_id']}/activation", headers=who("io1"),
                            json={"action": "activate", "reason_code": "all_gates_passed"})
    assert activated.status_code == 200, activated.text


def _invite(client: TestClient, owner: dict[str, Any], n: int, k: int) -> Any:
    return client.post(f"{API}/worker/team/invites", headers={**owner["applicant"], **key(k)}, json={"phone": phone(n)})


def _accept(client: TestClient, n: int, invite_id: str, k: int) -> Any:
    return client.post(f"{API}/worker/team/invites/{invite_id}/accept", headers={**applicant(n), **key(k)})


def _team_of_two(client: TestClient, db: Database, *, member_upto: str = "verify") -> tuple[dict, dict]:
    owner = _partner(client, db, 1, "trial", team=True)
    member = _partner(client, db, 2, member_upto)
    invited = _invite(client, owner, 2, 1)
    assert invited.status_code == 201, invited.text
    accepted = _accept(client, 2, invited.json()["invite_id"], 2)
    assert accepted.status_code == 200, accepted.text
    member["member_id"] = accepted.json()["member_id"]
    return owner, member


def _gates(client: TestClient, n: int) -> dict[str, str]:
    body = client.get(f"{API}/worker/instant-gates", headers=applicant(n)).json()
    return {str(g["gate"]): g["state"] for g in body["gates"]}


def _kinds(db: Database) -> list[str]:
    with db.session_factory() as session:
        return [e.kind for e in session.scalars(select(StaffAuditEvent).order_by(StaffAuditEvent.id))]


# --- partner type (E-03) ----------------------------------------------------------------------------------------


def test_team_partner_type_is_refused_while_teams_are_off(db: Database, tmp_path: Path) -> None:
    for client in gates_app(db, tmp_path / "kyc"):
        client.put(f"{API}/operations/partner-identities/uid-p1/regular-approval", headers=who("pm1"),
                   json={"regular_approval_ref": "FS-1", "reason_code": "regular_approved"}).raise_for_status()
        refused = client.post(f"{API}/worker/applications", headers=applicant(1), json={
            "name": "Kiran Rao", "service_categories": ["cleaning"], "partner_type": "team"})
        assert refused.status_code == 422 and reason(refused) == "teams_not_enabled"
        assert client.get(f"{API}/worker/team", headers=applicant(1)).status_code == 404  # routes absent
        assert client.post(f"{API}/worker/subscription/orders", headers={**applicant(1), **key(1)},
                           json={"plan": "solo"}).status_code == 404
        solo = client.post(f"{API}/worker/applications", headers=applicant(1), json={
            "name": "Kiran Rao", "service_categories": ["cleaning"]})
        assert solo.status_code == 201 and solo.json()["partner_type"] == "solo"


def test_partner_type_is_stored_changes_before_gate_3_and_then_locks(client: TestClient, db: Database) -> None:
    out = _partner(client, db, 1, "apply", team=True)
    p = out["applicant"]
    assert client.get(f"{API}/worker/applications/me", headers=p).json()["partner_type"] == "team"
    url = f"{API}/worker/applications/me/partner-type"
    assert client.put(url, headers=p, json={"partner_type": "solo"}).json() == {"partner_type": "solo"}
    assert client.get(f"{API}/worker/applications/me", headers=p).json()["partner_type"] == "solo"
    assert client.put(url, headers=p, json={"partner_type": "team"}).status_code == 200
    assert client.put(url, headers=p, json={"partner_type": "duo"}).status_code == 422
    assert client.put(url, headers=applicant(5), json={"partner_type": "team"}).status_code == 404
    _verify(client, out)
    locked = client.put(url, headers=p, json={"partner_type": "solo"})
    assert locked.status_code == 409 and reason(locked) == "partner_type_locked"


# --- invites (E-141, CR-A11a) -----------------------------------------------------------------------------------


def test_invite_rules(client: TestClient, db: Database) -> None:
    early = _partner(client, db, 1, "apply", team=True)
    refused = _invite(client, early, 2, 1)
    assert refused.status_code == 409 and reason(refused) == "gate_order"  # gates 1-3 first
    _verify(client, early)
    solo = _partner(client, db, 3, "verify")
    assert reason(_invite(client, solo, 2, 2)) == "team_owner_only"
    itself = client.post(f"{API}/worker/team/invites", headers={**early["applicant"], **key(3)}, json={"phone": phone(1)})
    assert itself.status_code == 422 and reason(itself) == "invite_invalid"
    bad = client.post(f"{API}/worker/team/invites", headers={**early["applicant"], **key(4)}, json={"phone": "98765"})
    assert bad.status_code == 422 and reason(bad) == "phone_invalid"
    first = _invite(client, early, 2, 5)
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["phone_masked"] == "+91********12" and body["status"] == "pending"
    assert body["expires_at"].startswith("2030-01-04T06:00:00")  # TEAM_INVITE_TTL_HOURS = 72
    assert phone(2) not in first.text
    replay = _invite(client, early, 2, 5)
    assert replay.status_code == 200 and replay.json() == body
    again = _invite(client, early, 2, 6)
    assert again.status_code == 409 and reason(again) == "invite_exists"
    with db.session_factory() as session:
        row = session.get(WorkerTeamInvite, body["invite_id"])
        assert row is not None and row.phone_hash == teams.phone_hash(phone(2)) and phone(2) not in row.phone_masked
    assert "team.created" in _kinds(db) and "team.invite_created" in _kinds(db)


def test_a_team_is_full_at_team_max_members(db: Database, tmp_path: Path, clock: Clock) -> None:
    for client in gates_app(db, tmp_path / "kyc", now=clock, team_max_members=2, **ON):
        owner = _partner(client, db, 1, "verify", team=True)
        assert _invite(client, owner, 2, 1).status_code == 201
        assert _invite(client, owner, 3, 2).status_code == 201
        full = _invite(client, owner, 4, 3)
        assert full.status_code == 409 and reason(full) == "team_full"
        clock.now = NOW + timedelta(hours=73)  # expired invites free their places
        assert _invite(client, owner, 4, 4).status_code == 201


def test_accepting_needs_the_invited_verified_phone(client: TestClient, db: Database) -> None:
    owner = _partner(client, db, 1, "verify", team=True)
    invite_id = _invite(client, owner, 2, 1).json()["invite_id"]
    mine = client.get(f"{API}/worker/team/invites/mine", headers=applicant(2)).json()["items"]
    assert [(i["invite_id"], i["owner_first_name"]) for i in mine] == [(invite_id, "Kiran")]
    assert client.get(f"{API}/worker/team/invites/mine", headers=applicant(3)).json() == {"items": []}
    wrong = _accept(client, 3, invite_id, 2)
    assert wrong.status_code == 404 and reason(wrong) == "invite_not_found"
    unknown = _accept(client, 2, "tinv-unknown", 3)
    assert unknown.status_code == 404 and reason(unknown) == "invite_not_found"
    accepted = _accept(client, 2, invite_id, 4)
    assert accepted.status_code == 200 and accepted.json()["role"] == "member"
    assert _accept(client, 2, invite_id, 4).json() == accepted.json()  # replay
    used = _accept(client, 2, invite_id, 5)
    assert used.status_code == 409 and reason(used) == "invite_not_pending"
    assert "team.invite_accepted" in _kinds(db)


def test_one_team_per_person(client: TestClient, db: Database) -> None:
    owner, member = _team_of_two(client, db)
    other = _partner(client, db, 3, "verify", team=True)
    taken = _invite(client, other, 2, 3)
    assert taken.status_code == 409 and reason(taken) == "already_in_team"
    owner_invited = _invite(client, other, 1, 4)
    assert owner_invited.status_code == 422 and reason(owner_invited) == "invite_invalid"  # owns a team
    member_invites = _invite(client, member, 4, 5)
    assert member_invites.status_code == 403 and reason(member_invites) == "team_owner_only"
    with db.session_factory() as session:  # the database itself keeps one active membership per person
        assert len(list(session.scalars(select(WorkerTeamMember).where(
            WorkerTeamMember.auth_subject == "uid-p2", WorkerTeamMember.status == "active")))) == 1


def test_an_expired_invite_is_refused_and_the_task_records_it(client: TestClient, db: Database, clock: Clock) -> None:
    owner = _partner(client, db, 1, "verify", team=True)
    invite_id = _invite(client, owner, 2, 1).json()["invite_id"]
    clock.now = NOW + timedelta(hours=72)
    late = _accept(client, 2, invite_id, 2)
    assert late.status_code == 409 and reason(late) == "invite_expired"
    assert client.get(f"{API}/worker/team/invites/mine", headers=applicant(2)).json() == {"items": []}
    assert teams.expire_invites(db, clock.now) == {"expired": [invite_id]}
    assert teams.expire_invites(db, clock.now) == {"expired": []}
    assert "team.invite_expired" in _kinds(db)
    still = _accept(client, 2, invite_id, 3)
    assert still.status_code == 409 and reason(still) == "invite_expired"


# --- views, remove and leave (E-143, E-144) ---------------------------------------------------------------------


def test_owner_and_member_views_carry_no_money_or_contact(client: TestClient, db: Database) -> None:
    owner, member = _team_of_two(client, db)
    _invite(client, owner, 3, 9)
    mine = client.get(f"{API}/worker/team", headers=owner["applicant"])
    assert mine.status_code == 200
    body = mine.json()
    assert (body["role"], body["status"], body["active_members"]) == ("owner", "inactive", 0)
    assert [m["first_name"] for m in body["members"]] == ["Kiran"]
    assert [i["phone_masked"] for i in body["pending_invites"]] == ["+91********13"]
    theirs = client.get(f"{API}/worker/team", headers=member["applicant"]).json()
    assert set(theirs) == {"team_id", "role", "status", "owner_first_name", "my_status"} and theirs["role"] == "member"
    for text in (mine.text, json.dumps(theirs)):
        assert "9000000" not in text and "amount" not in text and "phone\"" not in text and "earning" not in text
    nobody = client.get(f"{API}/worker/team", headers=applicant(4))
    assert nobody.status_code == 404 and reason(nobody) == "not_in_team"


def test_remove_and_leave(client: TestClient, db: Database) -> None:
    owner, member = _team_of_two(client, db)
    url = f"{API}/worker/team/members/{member['member_id']}"
    by_member = client.request("DELETE", url, headers=member["applicant"], json={"reason_code": "no_show"})
    assert by_member.status_code == 403 and reason(by_member) == "team_owner_only"
    stays = client.post(f"{API}/worker/team/leave", headers=owner["applicant"], json={"reason_code": "moving"})
    assert stays.status_code == 409 and reason(stays) == "owner_cannot_leave"
    removed = client.request("DELETE", url, headers=owner["applicant"], json={"reason_code": "no_show"})
    assert removed.status_code == 200 and removed.json()["status"] == "removed"
    assert client.request("DELETE", url, headers=owner["applicant"], json={"reason_code": "x"}).status_code == 404
    assert client.get(f"{API}/worker/team", headers=member["applicant"]).status_code == 404
    gone = client.post(f"{API}/worker/team/leave", headers=member["applicant"], json={"reason_code": "moving"})
    assert gone.status_code == 404 and reason(gone) == "not_in_team"
    again = _invite(client, owner, 2, 7)  # a removed partner can be invited again
    left = _accept(client, 2, again.json()["invite_id"], 8)
    assert left.status_code == 200
    assert client.post(f"{API}/worker/team/leave", headers=member["applicant"],
                       json={"reason_code": "moving"}).json()["status"] == "left"
    assert {"team.member_removed", "team.member_left"} <= set(_kinds(db))


def test_the_worker_profile_names_the_partner_type_and_team_role(client: TestClient, db: Database,
                                                                 tmp_path: Path) -> None:
    owner = _partner(client, db, 1, "activate", team=True)
    solo = _partner(client, db, 3, "activate")
    _invite(client, owner, 2, 1)

    def me(out: dict[str, Any]) -> dict[str, Any]:
        with db.session_factory() as session:
            kind = session.get(Worker, out["worker_id"]).workforce_type  # type: ignore[union-attr]
        answer = client.get(f"{API}/worker/me", headers=bearer(f"dev:{out['worker_id']}:{kind}"))
        assert answer.status_code == 200, answer.text
        return answer.json()

    assert (me(owner)["partner_type"], me(owner)["team_role"]) == ("team", "owner")
    assert (me(solo)["partner_type"], me(solo)["team_role"]) == ("solo", "none")
    for off in gates_app(db, tmp_path / "kyc-off"):  # Teams off: the shape is unchanged
        with db.session_factory() as session:
            kind = session.get(Worker, owner["worker_id"]).workforce_type  # type: ignore[union-attr]
        body = off.get(f"{API}/worker/me", headers=bearer(f"dev:{owner['worker_id']}:{kind}")).json()
        assert set(body) == {"id", "name", "phone", "workforce_type", "service_category", "active"}


# --- gate 4 and dispatch ----------------------------------------------------------------------------------------


def test_a_member_s_gate_4_is_the_owner_s_team_plan(client: TestClient, db: Database, clock: Clock) -> None:
    owner = _partner(client, db, 1, "verify", team=True)
    trial = client.post(f"{API}/worker/subscription/trial", headers={**owner["applicant"], **key(50)})
    assert trial.status_code == 201 and trial.json()["plan"] == "team"
    _partner(client, db, 2, "verify")
    assert _gates(client, 2)["4"] == "open"
    _accept(client, 2, _invite(client, owner, 2, 1).json()["invite_id"], 2)
    assert _gates(client, 2)["4"] == "passed"
    own = client.post(f"{API}/worker/subscription/trial", headers={**applicant(2), **key(51)})
    assert own.status_code == 403 and reason(own) == "team_owner_only"
    view = client.get(f"{API}/worker/subscription", headers=applicant(2)).json()
    assert (view["plan"], view["status"], view["payer"]) == ("team", "trial", "team_owner")
    assert client.get(f"{API}/worker/subscription", headers=owner["applicant"]).json()["payer"] == "self"
    clock.now = NOW + timedelta(days=7)
    assert _gates(client, 2)["4"] == "failed"


def test_an_inactive_team_gets_no_new_offers(client: TestClient, db: Database) -> None:
    owner = _partner(client, db, 1, "activate", team=True)
    member = _partner(client, db, 2, "verify")
    _accept(client, 2, _invite(client, owner, 2, 1).json()["invite_id"], 2)

    def team_inactive() -> dict[str, bool]:
        with db.session_factory() as session:
            job = session.get(Job, "job-1005")
            assert job is not None
            candidates = DispatchService(session, NOW, onboarding_rules=True).find_candidates(job)
            return {c.worker_id: ExclusionReason.TEAM_INACTIVE in c.exclusion_reasons for c in candidates
                    if c.worker_id in (owner["worker_id"], member["worker_id"])}

    assert team_inactive() == {owner["worker_id"]: True, member["worker_id"]: True}  # no active member yet
    _activate(client, db, member)  # gates 5 and 6 personally; gate 4 through the owner's team trial
    assert team_inactive() == {owner["worker_id"]: False, member["worker_id"]: False}
    with db.session_factory() as session, session.begin():
        session.get(Worker, owner["worker_id"]).active = False  # type: ignore[union-attr]
    assert team_inactive()[member["worker_id"]] is True  # the owner inactive: the whole team
    with db.session_factory() as session:
        solo = [w for w in session.scalars(select(Worker)) if w.id not in (owner["worker_id"], member["worker_id"])]
        assert teams.workers_in_inactive_teams(session, solo, 1) == set()


# --- orders and verification (E-146 to E-148) -------------------------------------------------------------------


def _order(client: TestClient, n: int, k: int, body: Any = None) -> Any:
    return client.post(f"{API}/worker/subscription/orders", headers={**applicant(n), **key(k)},
                       json=body if body is not None else {"plan": "solo"})


def _pay(client: TestClient, n: int, order: dict[str, Any], payment_id: str = "pay_test_1",
         signature: str | None = None) -> Any:
    provider_order = order["provider_order_id"]
    return client.post(f"{API}/worker/subscription/orders/{order['order_id']}/verify", headers=applicant(n), json={
        "provider_order_id": provider_order, "provider_payment_id": payment_id,
        "signature": signature if signature is not None else mock_payment_signature(provider_order, payment_id)})


def test_the_order_amount_is_the_configured_price(client: TestClient, db: Database) -> None:
    early = _partner(client, db, 1, "apply")
    assert reason(_order(client, 1, 1)) == "gate_order"
    _verify(client, early)
    for body, why in (({"plan": "solo", "amount_minor": 1}, "amount_not_allowed"), ({"plan": "solo", "price": 1},
                      "amount_not_allowed"), ({"plan": "gold"}, "plan_unknown"), ({"plan": "solo", "x": 1},
                      "plan_unknown"), ({"plan": "team"}, "plan_not_allowed")):
        refused = _order(client, 1, 2, body)
        assert refused.status_code == 422 and reason(refused) == why, body
    created = _order(client, 1, 3)
    assert created.status_code == 201, created.text
    order = created.json()
    assert (order["amount_minor"], order["currency"], order["status"], order["plan"]) == (SOLO_PRICE, "INR",
                                                                                           "created", "solo")
    assert order["checkout"] == {"provider": "mock", "key_id": "mock_key_id", "order_id": order["provider_order_id"],
                                 "amount_minor": SOLO_PRICE}
    assert _order(client, 1, 3).status_code == 200  # replay
    reused = _order(client, 1, 4)
    assert reused.status_code == 201 and reused.json()["order_id"] == order["order_id"]  # one open order
    owner = _partner(client, db, 2, "verify", team=True)
    team = _order(client, 2, 5, {"plan": "team"})
    assert team.status_code == 201 and team.json()["amount_minor"] == TEAM_PRICE
    _partner(client, db, 3, "verify")
    _accept(client, 3, _invite(client, owner, 3, 6).json()["invite_id"], 7)
    member = _order(client, 3, 8, {"plan": "solo"})
    assert member.status_code == 403 and reason(member) == "team_owner_only"


def test_verify_captures_once_activates_and_renews(client: TestClient, db: Database, clock: Clock) -> None:
    _partner(client, db, 1, "trial")
    _partner(client, db, 2, "verify")
    order = _order(client, 1, 1).json()
    forged = _pay(client, 1, order, signature="0" * 64)
    assert forged.status_code == 422 and forged.json()["error"]["details"][0]["type"] == "signature_invalid"
    assert "subscription.signature_invalid" in _kinds(db)
    assert reason(_pay(client, 2, order)) == "order_not_found"  # another partner's order
    paid = _pay(client, 1, order)
    assert paid.status_code == 200, paid.text
    body = paid.json()
    assert body["outcome"] == "captured"
    sub = body["subscription"]
    assert (sub["plan"], sub["status"], sub["payer"]) == ("solo", "active", "self")
    assert sub["period_start"].startswith("2030-01-01T06:00:00") and sub["period_end"].startswith("2031-01-01T06:00")
    assert sub["renewable_from"].startswith("2030-12-02T06:00")
    assert _pay(client, 1, order).json()["outcome"] == "duplicate"
    other = _pay(client, 1, order, payment_id="pay_test_other")
    assert other.status_code == 409 and reason(other) == "payment_mismatch"
    early = _order(client, 1, 2)
    assert early.status_code == 409 and reason(early) == "renewal_not_open"
    clock.now = NOW + timedelta(days=340)
    renewal = _order(client, 1, 3).json()
    renewed = _pay(client, 1, renewal, payment_id="pay_test_2").json()["subscription"]
    assert renewed["period_start"].startswith("2030-01-01T06:00") and renewed["period_end"].startswith("2032-01-01")
    with db.session_factory() as session:
        orders = list(session.scalars(select(SubscriptionOrder).order_by(SubscriptionOrder.created_at)))
        assert [(o.status, o.provider_payment_id, o.amount_minor) for o in orders] == [
            ("captured", "pay_test_1", SOLO_PRICE), ("captured", "pay_test_2", SOLO_PRICE)]
    assert {"subscription.order_created", "subscription.captured", "subscription.activated"} <= set(_kinds(db))


def test_a_payment_not_yet_captured_activates_nothing(client: TestClient, db: Database) -> None:
    _partner(client, db, 1, "trial")
    order = _order(client, 1, 1).json()
    pending = _pay(client, 1, order, payment_id="pay_authorized_1").json()
    assert (pending["outcome"], pending["subscription"]["status"]) == ("capture_pending", "trial")
    failed = _pay(client, 1, order, payment_id="pay_failed_1").json()
    assert (failed["outcome"], failed["subscription"]["status"]) == ("failed", "trial")


def _webhook(client: TestClient, provider_order: str, payment_id: str, amount: int, event_id: str) -> Any:
    raw = json.dumps({"entity": "event", "event": "payment.captured", "contains": ["payment"], "payload": {
        "payment": {"entity": {"id": payment_id, "order_id": provider_order, "amount": amount, "currency": "INR",
                               "status": "captured"}}}}).encode()
    return client.post(f"{API}/webhooks/mock", content=raw, headers={
        "Content-Type": "application/json", "X-Razorpay-Signature": mock_webhook_signature(raw),
        "X-Razorpay-Event-Id": event_id})


def test_the_webhook_captures_a_subscription_order(client: TestClient, db: Database) -> None:
    _partner(client, db, 1, "trial")
    _partner(client, db, 2, "trial")
    good, short = _order(client, 1, 1).json(), _order(client, 2, 2).json()
    assert _webhook(client, short["provider_order_id"], "pay_wh_short", 100, "evt_1").status_code == 200
    assert _webhook(client, good["provider_order_id"], "pay_wh_1", SOLO_PRICE, "evt_2").status_code == 200
    assert _webhook(client, good["provider_order_id"], "pay_wh_1", SOLO_PRICE, "evt_3").status_code == 200
    assert client.get(f"{API}/worker/subscription", headers=applicant(1)).json()["status"] == "active"
    assert client.get(f"{API}/worker/subscription", headers=applicant(2)).json()["status"] == "trial"
    with db.session_factory() as session:
        states = {o.auth_subject: o.status for o in session.scalars(select(SubscriptionOrder))}
        assert states == {"uid-p1": "captured", "uid-p2": "created"}  # the wrong amount activates nothing
    assert _kinds(db).count("subscription.activated") == 1
    assert _pay(client, 1, good, payment_id="pay_wh_1").json()["outcome"] == "duplicate"


def test_the_expiry_task_has_no_grace(client: TestClient, db: Database) -> None:
    _partner(client, db, 1, "trial")
    _partner(client, db, 2, "trial")
    _pay(client, 1, _order(client, 1, 1).json())
    stale = _order(client, 2, 2).json()
    assert billing.expire(db, NOW + timedelta(minutes=14)) == {"subscriptions": [], "orders": []}
    assert billing.expire(db, NOW + timedelta(minutes=15))["orders"] == [stale["order_id"]]
    end = NOW + timedelta(days=365)
    result = billing.expire(db, end)
    assert len(result["subscriptions"]) == 2  # the paid period and the trial both ended
    with db.session_factory() as session:
        assert {s.status for s in session.scalars(select(WorkerSubscription))} == {"expired"}


def test_the_scheduler_runs_the_tasks_only_with_their_flags() -> None:
    tasks = {t.name: t for t in runner.TASKS}
    assert tasks["subscription_expiry"].enabled(make_settings(subscription_billing_enabled=True))
    assert not tasks["subscription_expiry"].enabled(make_settings())
    assert tasks["team_invite_expiry"].enabled(make_settings(instant_teams_enabled=True))
    assert not tasks["team_invite_expiry"].enabled(make_settings())


# --- staff (E-145, E-149) ---------------------------------------------------------------------------------------


def test_staff_team_list_roles_scope_and_masking(client: TestClient, db: Database) -> None:
    _team_of_two(client, db)
    listed = client.get(f"{API}/operations/teams", headers=who("pm1"))
    assert listed.status_code == 200, listed.text
    [team] = listed.json()["items"]
    assert team["status"] == "inactive" and [m["name_masked"] for m in team["members"]] == ["Kiran R.", "Kiran R."]
    assert "9000000" not in listed.text
    assert (team["pincode"], team["pincodes"], team["min_active_members"]) == (SERVABLE, [SERVABLE], 1)  # S2-3
    assert client.get(f"{API}/operations/teams/{team['team_id']}", headers=who("dh11")).status_code == 200
    assert client.get(f"{API}/operations/teams?status=active", headers=who("vo1")).json()["total"] == 0
    assert client.get(f"{API}/operations/teams?pincode={SERVABLE}", headers=who("io1")).json()["total"] == 1
    assert client.get(f"{API}/operations/teams/team-x", headers=who("pm1")).status_code == 404
    assert client.get(f"{API}/operations/teams", headers=who("cs1")).status_code == 403
    scoped = client.get(f"{API}/operations/teams", headers=who("dh7"))
    assert scoped.status_code == 403 and reason(scoped) == "department_scope"
    assert client.get(f"{API}/operations/teams", headers=applicant(1)).status_code in (401, 403)


def test_staff_subscription_list_roles_scope_and_masking(client: TestClient, db: Database) -> None:
    _partner(client, db, 1, "trial")
    _pay(client, 1, _order(client, 1, 1).json())
    listed = client.get(f"{API}/operations/subscriptions", headers=who("fo1"))
    assert listed.status_code == 200, listed.text
    [item] = listed.json()["items"]
    assert (item["partner"], item["plan"], item["status"]) == ("Kiran R.", "solo", "active")
    assert item["last_payment"]["amount_minor"] == SOLO_PRICE and "9000000" not in listed.text
    assert client.get(f"{API}/operations/subscriptions?plan=team", headers=who("fa1")).json()["total"] == 0
    assert client.get(f"{API}/operations/subscriptions?expiring_within_days=30",
                      headers=who("dh7")).json()["total"] == 0
    scoped = client.get(f"{API}/operations/subscriptions", headers=who("dh11"))
    assert scoped.status_code == 403 and reason(scoped) == "department_scope"
    assert client.get(f"{API}/operations/subscriptions", headers=who("cs1")).status_code == 403


# --- configuration ----------------------------------------------------------------------------------------------


def test_billing_outside_development_needs_explicit_prices() -> None:
    on = make_settings(subscription_billing_enabled=True)
    assert len(_billing_errors(on, "staging")) == 2 and _billing_errors(on, "development") == []
    priced = make_settings(subscription_billing_enabled=True, subscription_price_solo_minor=1,
                           subscription_price_team_minor=2)
    assert _billing_errors(priced, "production") == [] and _billing_errors(make_settings(), "production") == []


def test_team_settings_are_bounded() -> None:
    settings = make_settings()
    assert (settings.instant_teams_enabled, settings.subscription_billing_enabled) == (False, False)
    assert (settings.team_max_members, settings.team_min_active_members, settings.team_invite_ttl_hours) == (5, 1, 72)
    assert settings.team_payee_mode == "member"
    with pytest.raises(ValueError):
        make_settings(team_payee_mode="owner")


def test_phone_mask_and_hash() -> None:
    assert teams.phone_masked("+919000000012") == "+91********12"
    assert teams.phone_hash("+919000000012") == teams.phone_hash(" +919000000012 ") != teams.phone_hash("+919000000013")
