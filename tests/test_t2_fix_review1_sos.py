"""REVIEW_S1 fix request (19 Nov 2026), SOS: H5 server-enforced contact-reveal grants and the alert to the ops head for
an SOS open over 2 hours, H7 who may acknowledge or close an SOS (handover v1.27 §10K: IO, SA, D4 head both; OC acknowledge only; never the
legacy `operations` role),
H8 explicit active-job status sets. File-backed SQLite with the dev seed (fixtures and helpers of
`tests/test_t2_m5_sos.py`)."""

import ast
import inspect
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app.db.session import Database
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.sos import ops, service
from app.sos.models import ContactRevealGrant
from tests.conftest import VENDOR, make_settings
from tests.test_t2_m5_sos import (API, CUSTOMER, CUSTOMER_PHONE, NOW, SOS_SETTINGS, _emulator, alerts, api,  # noqa: F401
                                  audit, board_path, clock, database, raise_sos, reason, reveal, sms, who)

OPS_HEAD = "+919800000097"
TWO_HOURS = timedelta(hours=2)


def grants(database: Database) -> list[ContactRevealGrant]:
    with database.session_factory() as session:
        return list(session.scalars(select(ContactRevealGrant).order_by(ContactRevealGrant.id)))


def status(api: TestClient, uid: str, value: str, reason_code: str | None = "ok", item: str = "sos-1") -> object:
    body = {"status": value} if reason_code is None else {"status": value, "reason_code": reason_code}
    return api.post(f"{API}/operations/sos/{item}/status", json=body, headers=who(uid))


# --- H5: reveal grants -----------------------------------------------------------------------------------------------------

def test_a_repeat_inside_the_window_returns_the_same_grant_and_never_extends_it(
        api: TestClient, database: Database, clock: list[datetime]) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    first = reveal(api, "cs1", "customer").json()
    assert (first["grant_id"], first["reused"], first["phone"]) == ("crg-1", False, CUSTOMER_PHONE)
    assert datetime.fromisoformat(first["expires_at"]) == NOW + TWO_HOURS
    clock[0] = NOW + TWO_HOURS - timedelta(seconds=1)
    again = reveal(api, "cs1", "customer", reason_code="call_back").json()
    assert (again["grant_id"], again["reused"], again["expires_at"]) == ("crg-1", True, first["expires_at"])
    assert len(grants(database)) == 1 and grants(database)[0].reason_code == "safety_call"  # the grant's own reason
    other = reveal(api, "io1", "customer").json()  # another staff member: their own grant
    assert other["grant_id"] == "crg-2" and other["reused"] is False


def test_after_expiry_contact_is_refused_until_a_new_grant_with_a_new_reason(
        api: TestClient, database: Database, clock: list[datetime]) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    reveal(api, "cs1", "customer")
    clock[0] = NOW + TWO_HOURS  # the grant has expired (expires_at is exclusive)
    with database.session_factory() as session:
        assert service.current_grant(session, actor="stf-cs1", job_id="job-1001", party="customer", now=clock[0]) is None
    no_reason = reveal(api, "cs1", "customer", reason_code=None)  # refused: a new grant needs a reason
    assert no_reason.status_code == 422 and reason(no_reason) == "reason_required"
    renewed = reveal(api, "cs1", "customer", reason_code="second_call").json()
    assert (renewed["grant_id"], renewed["reused"]) == ("crg-2", False)
    assert datetime.fromisoformat(renewed["expires_at"]) == NOW + 2 * TWO_HOURS
    assert [g.reason_code for g in grants(database)] == ["safety_call", "second_call"]


def test_the_grant_ends_when_its_sos_closes_and_contact_is_then_refused(
        api: TestClient, database: Database, clock: list[datetime]) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    reveal(api, "cs1", "customer")
    clock[0] = NOW + timedelta(minutes=30)
    assert status(api, "io1", "closed", "resolved_safe").status_code == 200  # type: ignore[attr-defined]
    grant = grants(database)[0]
    assert service._utc(grant.expires_at) == NOW + timedelta(minutes=30)  # the earlier of start + 2 h and SOS close
    refused = reveal(api, "cs1", "customer")
    assert refused.status_code == 403 and reason(refused) == "reveal_not_allowed"
    kinds = [(e.kind, (e.after or {}).get("why")) for e in audit(database)]
    assert ("contact.revealed", None) in kinds and ("contact.reveal_refused", "no_live_sos") in kinds
    closed = next(e for e in audit(database) if e.kind == "sos.closed")
    assert closed.after["reveals_ended"] == 1


def test_every_grant_reuse_and_refusal_is_logged_without_the_number(api: TestClient, database: Database) -> None:
    reveal(api, "cs1", "customer")  # refused: no SOS
    raise_sos(api, "job-1001", CUSTOMER)
    reveal(api, "cs1", "customer")
    reveal(api, "cs1", "customer")
    reveal(api, "fo1", "customer")  # refused: role
    shown = reveal(api, "io1", "partner")  # partner contact on the active job
    assert shown.status_code == 200 and shown.json()["sos_id"] == "sos-1"
    events = [e for e in audit(database) if e.kind.startswith("contact.")]
    assert [e.kind for e in events] == ["contact.reveal_refused", "contact.revealed", "contact.reveal_reused",
                                        "contact.reveal_refused", "contact.revealed"]
    assert all(e.reason_code for e in events)
    for event in audit(database):
        text = f"{event.after} {event.before} {event.reason_code}"
        assert CUSTOMER_PHONE not in text and shown.json()["phone"] not in text
    with database.session_factory() as session:  # the grant table has no phone column at all
        assert "phone" not in {c.name for c in ContactRevealGrant.__table__.columns}
        assert len(session.scalars(select(ContactRevealGrant)).all()) == 2


# --- H5: an SOS open over 2 hours alerts the ops head --------------------------------------------------------------------

def test_an_sos_open_over_two_hours_alerts_the_ops_head_once(api: TestClient, database: Database) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    raise_sos(api, "job-1003", VENDOR, "worker")
    status(api, "io1", "acknowledged", None, item="sos-2")  # acknowledged but never closed: still alerted
    settings = make_settings(**SOS_SETTINGS, sos_ops_head_phones=OPS_HEAD)
    early = ops.run_escalate(database, settings, clock=lambda: NOW + TWO_HOURS - timedelta(seconds=1))[1]
    assert early["open_too_long"] == []
    due = ops.run_escalate(database, settings, clock=lambda: NOW + TWO_HOURS)[1]
    assert due["open_too_long"] == ["sos-1", "sos-2"]
    assert ops.run_escalate(database, settings, clock=lambda: NOW + 3 * TWO_HOURS)[1]["open_too_long"] == []  # once
    texts = [n for n in sms(database) if n.recipient_id == "ops-head"]
    assert [(n.recipient_last4, n.job_id, n.category) for n in texts] == [("0097", "job-1001", "escalation"),
                                                                         ("0097", "job-1003", "escalation")]
    assert CUSTOMER_PHONE not in " ".join(n.body for n in texts)
    assert [e.after["to"] for e in audit(database) if e.kind == "sos.open_too_long"] == ["ops_head", "ops_head"]
    board = api.get(board_path(api), headers=who("io1")).json()["items"]
    long_open = [i for i in board if i["kind"] == "sos_open_too_long"]
    assert sorted((i["reference_id"], i["severity"]) for i in long_open) == [("sos-1", "high"), ("sos-2", "high")]
    status(api, "io1", "closed", "resolved", item="sos-2")  # a closed SOS leaves the board
    board = api.get(board_path(api), headers=who("io1")).json()["items"]
    assert [i["reference_id"] for i in board if i["kind"] == "sos_open_too_long"] == ["sos-1"]


def test_a_closed_sos_is_never_alerted_and_no_number_still_records_the_alert(
        api: TestClient, database: Database) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    raise_sos(api, "job-1003", VENDOR, "worker")
    status(api, "io1", "closed", "false_alarm", item="sos-2")
    settings = make_settings(**SOS_SETTINGS)  # no SOS_OPS_HEAD_PHONES configured
    assert ops.run_escalate(database, settings, clock=lambda: NOW + TWO_HOURS)[1]["open_too_long"] == ["sos-1"]
    assert [n for n in sms(database) if n.recipient_id == "ops-head"] == []
    event = next(e for e in audit(database) if e.kind == "sos.open_too_long")
    assert event.after["recipients"] == 0 and event.subject == "sos-1"


def test_the_ops_head_numbers_must_be_e164() -> None:
    with pytest.raises(ValidationError, match="E.164"):
        make_settings(**SOS_SETTINGS, sos_ops_head_phones="12345")
    assert make_settings(**SOS_SETTINGS, sos_ops_head_phones=f"{OPS_HEAD}, +919800000096").sos_ops_head_phones


# --- H7: who acknowledges or closes an SOS ---------------------------------------------------------------------------------

#   handover v1.27 §10K (OPEN-T2-15): OC may ACKNOWLEDGE; closing or silencing an escalation is IO, DH (D4) or SA only;
#   the legacy `operations` role does neither.
H7_CASES = {  # uid: (acknowledged, closed)
    "io1": (200, 200), "sa1": (200, 200), "dh-d4": (200, 200), "oc1": (200, "role_required"),
    "ops1": ("role_required", "role_required"), "cs1": ("role_required", "role_required"),
    "fo1": ("role_required", "role_required"), "dh-d3": ("department_scope", "department_scope"),
}


@pytest.mark.parametrize("uid", sorted(H7_CASES))
@pytest.mark.parametrize("action", ["acknowledged", "closed"])
def test_who_acknowledges_and_who_closes_an_sos(api: TestClient, database: Database, uid: str, action: str) -> None:
    expected = H7_CASES[uid][action == "closed"]
    raise_sos(api, "job-1001", CUSTOMER)
    answer = status(api, uid, action, "resolved")
    if expected == 200:
        assert answer.status_code == 200, answer.text  # type: ignore[attr-defined]
        assert alerts(database)[0].status == action
    else:
        assert answer.status_code == 403 and reason(answer) == expected  # type: ignore[attr-defined]
        assert alerts(database)[0].status == "open"


def test_oc_acknowledges_then_only_a_closer_closes(api: TestClient, database: Database) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    acked = status(api, "oc1", "acknowledged", None)
    assert acked.status_code == 200 and acked.json()["status"] == "acknowledged"  # type: ignore[attr-defined]
    refused = status(api, "oc1", "closed", "resolved")
    assert refused.status_code == 403 and reason(refused) == "role_required"  # type: ignore[attr-defined]
    assert alerts(database)[0].status == "acknowledged"
    assert status(api, "io1", "closed", "resolved").status_code == 200  # type: ignore[attr-defined]
    assert [e.actor for e in audit(database) if e.kind == "sos.acknowledged"] == ["stf-oc1"]
    assert [e.actor for e in audit(database) if e.kind == "sos.closed"] == ["stf-io1"]


def test_the_legacy_operations_role_cannot_silence_an_sos_on_the_board(api: TestClient, database: Database) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    path = board_path(api)
    item = next(i for i in api.get(path, headers=who("ops1")).json()["items"] if i["kind"] == "sos")
    refused = api.post(f"{path}/acknowledgements", json={"key": item["key"]}, headers=who("ops1"))
    assert refused.status_code == 403 and reason(refused) == "sos_responder_required"
    again = next(i for i in api.get(path, headers=who("ops1")).json()["items"] if i["kind"] == "sos")
    assert again["acknowledged"] is False and alerts(database)[0].status == "open"
    refusal = next(e for e in audit(database) if e.kind == "sos.acknowledge_refused")
    assert (refusal.actor, refusal.subject, refusal.after["why"]) == ("stf-ops1", "sos-1", "not_an_sos_responder")
    settings = make_settings(**SOS_SETTINGS)  # the 2-minute escalation still runs
    assert ops.run_escalate(database, settings, clock=lambda: NOW + timedelta(minutes=2))[1]["escalated"] == ["sos-1"]


def test_the_long_open_board_alert_is_also_for_responders_only(api: TestClient, database: Database) -> None:
    raise_sos(api, "job-1001", CUSTOMER)
    status(api, "io1", "acknowledged", None)
    ops.run_escalate(database, make_settings(**SOS_SETTINGS), clock=lambda: NOW + TWO_HOURS)
    path = board_path(api)
    item = next(i for i in api.get(path, headers=who("io1")).json()["items"] if i["kind"] == "sos_open_too_long")
    assert reason(api.post(f"{path}/acknowledgements", json={"key": item["key"]}, headers=who("ops1"))) == \
        "sos_responder_required"
    acked = api.post(f"{path}/acknowledgements", json={"key": item["key"]}, headers=who("io1"))
    assert acked.status_code == 201 and acked.json()["acknowledged"] is True
    assert alerts(database)[0].status == "acknowledged"  # a board acknowledgement never closes the SOS


def test_the_responder_rule() -> None:
    ack, close = service.ACKNOWLEDGE, service.CLOSE
    for roles, heads in ((frozenset({"io"}), frozenset()), (frozenset({"sa"}), frozenset()),
                         (frozenset({"dh"}), frozenset({"D4"})), (frozenset({"oc", "dh"}), frozenset({"D4"}))):
        assert service.is_responder(roles, heads, action=ack) and service.is_responder(roles, heads, action=close)
    for roles, heads in ((frozenset({"oc"}), frozenset()), (frozenset({"oc", "dh"}), frozenset({"D3"}))):
        assert service.is_responder(roles, heads, action=ack), roles  # §10K: OC acknowledges ...
        assert not service.is_responder(roles, heads, action=close), roles  # ... but never closes or silences
    assert not service.is_responder(frozenset({"oc"}), frozenset())  # the default action is the strict one (close)
    for roles, heads in ((frozenset({"operations"}), frozenset()), (frozenset({"dh"}), frozenset({"D3"})),
                         (frozenset({"cs", "fo"}), frozenset({"D4"}))):
        assert not service.is_responder(roles, heads, action=ack), roles
        assert not service.is_responder(roles, heads, action=close), roles
    with pytest.raises(ValueError):
        service.is_responder(frozenset({"io"}), frozenset(), action="silence")


def test_the_board_maps_the_sos_item_to_acknowledge_and_the_escalation_to_close() -> None:
    assert service.board_action(service.ALERT_KIND) == service.ACKNOWLEDGE
    assert service.board_action(service.OPEN_TOO_LONG_KIND) == service.CLOSE  # silencing an escalation
    assert service.BOARD_KINDS == {service.ALERT_KIND, service.OPEN_TOO_LONG_KIND}


# --- H8: explicit active-job sets -----------------------------------------------------------------------------------------

def test_every_job_status_is_classified_explicitly_for_sos() -> None:
    every = {s.value for s in JobStatus}
    assert service.ACTIVE_FOR_SOS | service.NOT_ACTIVE_FOR_SOS == every, "classify the new JobStatus for SOS (H8)"
    assert not service.ACTIVE_FOR_SOS & service.NOT_ACTIVE_FOR_SOS
    assert service.ACTIVE_FOR_SOS == {"accepted", "en_route", "arrived", "scope_confirmed", "in_progress",
                                      "checklist_completed", "evidence_submitted", "customer_confirmation",
                                      "quality_review", "re_clean_required", "quality_passed", "completed"}
    assert service.ACTIVE_FOR_PARTNER_CONTACT == (service.ACTIVE_FOR_SOS - {"completed"}) | {"assigned"}
    assert {"cancelled", "no_show"} <= service.NOT_ACTIVE_FOR_SOS


def test_the_sets_are_not_derived_from_the_enum_order() -> None:
    tree = ast.parse(inspect.getsource(service))
    calls = {getattr(node.func, "attr", getattr(node.func, "id", None)) for node in ast.walk(tree)
             if isinstance(node, ast.Call)}
    assert "index" not in calls  # no `list(JobStatus).index(...)` slicing


@pytest.mark.parametrize(("job_status", "allowed"), [("assigned", False), ("accepted", True), ("re_clean_required", True),
                                                    ("completed", True), ("ready_for_dispatch", False)])
def test_sos_follows_the_explicit_set(api: TestClient, database: Database, job_status: str, allowed: bool) -> None:
    with database.session_factory() as session, session.begin():
        job = session.get(Job, "job-1001")
        assert job is not None
        job.status = job_status
    answer = raise_sos(api, "job-1001", CUSTOMER)
    assert (answer.status_code == 201) is allowed, answer.text
    if not allowed:
        assert reason(answer) == "job_not_active"
