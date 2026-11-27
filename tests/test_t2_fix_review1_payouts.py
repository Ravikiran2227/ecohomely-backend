"""REVIEW_S1 fix request (19 Nov 2026), payouts: H1 pick-up of an entry that landed in an already-closed week, H2 the
two-person hold route only (each refusal), H3 a held partner's line leaves the batch and carries forward while the rest
of the batch proceeds. File-backed SQLite with the dev seed (fixtures and helpers of `tests/test_t2_m4_payouts.py`).
The PostgreSQL race of H1 is in `tests/test_t2_fix_review1_pg.py`."""

import ast
import inspect
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from app.core.errors import ApiError
from app.earnings.models import EarningEntry
from app.notifications.models import Notification
from app.payouts import service
from app.payouts.models import PayoutBatch, PayoutLineEntry
from tests.test_t2_m4_payouts import (AFTER_CLOSE, BATCHES, FEE, HOLDS, TUESDAY, W02, W03, _emulator,  # noqa: F401
                                      api, audit_kinds, clock, close, complete, database, entries, hold, key, lines,
                                      reason, who)
from app.db.session import Database

W04 = "2030-W04"
BOTH_PAYABLE = 20_000  # a minimum at which w-1001 (Rs 250 or more) and w-2002 (Rs 250) are both payable
BACKEND = Path(__file__).resolve().parents[1]


def links(database: Database) -> list[PayoutLineEntry]:
    with database.session_factory() as session:
        return list(session.scalars(select(PayoutLineEntry).order_by(PayoutLineEntry.entry_id)))


def late_entry(database: Database, job_id: str, worker_id: str, week: str) -> None:
    """An entry written straight into a week (as the H1 race, or manual data, would leave it), bypassing the credit
    path that moves a late completion to the next open week."""
    with database.session_factory() as session, session.begin():
        session.execute(insert(EarningEntry).values(
            worker_id=worker_id, job_id=job_id, kind="job_fee", fee_minor=FEE, currency="INR",
            fee_table_version="fee-test-v1", fee_status="provisional", model="instant", service_category="cleaning",
            week=week, earned_at=TUESDAY, created_at=TUESDAY))


# --- H1: the pick-up ----------------------------------------------------------------------------------------------------

def test_every_counted_entry_is_linked_to_its_line_once(database: Database) -> None:
    complete(database, "job-1001", "w-1001", TUESDAY)
    complete(database, "job-1003", "w-1001", TUESDAY + timedelta(hours=1))
    summary = close(database, W02, AFTER_CLOSE)
    assert (summary["late_entries"], summary["late_minor"]) == (0, 0)
    line = lines(database)[(W02, "w-1001")]
    assert [(l.line_id, l.late) for l in links(database)] == [(line.id, False), (line.id, False)]


def test_an_entry_in_an_already_closed_week_is_picked_up_at_the_next_close(database: Database) -> None:
    complete(database, "job-1001", "w-1001", TUESDAY)
    close(database, W02, AFTER_CLOSE, minimum=1)  # W02's own line is payable, so W03's carried-in is the late entry only
    late_entry(database, "job-1003", "w-1001", W02)  # lands in W02 after it closed: in no line yet
    complete(database, "job-1004", "w-1001", TUESDAY + timedelta(days=7))  # W03's own earning
    summary = close(database, W03, AFTER_CLOSE + timedelta(days=7))
    assert (summary["late_entries"], summary["late_minor"]) == (1, FEE)
    w03 = lines(database)[(W03, "w-1001")]
    assert (w03.earned_minor, w03.carried_in_minor, w03.amount_minor, w03.state) == (FEE, FEE, 2 * FEE, "payable")
    late = [l for l in links(database) if l.late]
    assert len(late) == 1 and late[0].line_id == w03.id
    assert "payout.late_entries_picked_up" in audit_kinds(database)
    # never counted twice: the next close does not see it again
    complete(database, "job-1002", "w-2002", TUESDAY + timedelta(days=14))
    again = close(database, W04, AFTER_CLOSE + timedelta(days=14))
    assert (again["late_entries"], again["late_minor"]) == (0, 0)
    assert len(links(database)) == len(entries(database)) == 4  # every entry counted exactly once


def test_a_late_entry_of_a_worker_with_nothing_else_still_gets_a_line(database: Database) -> None:
    complete(database, "job-1001", "w-1001", TUESDAY)
    close(database, W02, AFTER_CLOSE)
    late_entry(database, "job-1002", "w-2002", W02)
    close(database, W03, AFTER_CLOSE + timedelta(days=7), minimum=BOTH_PAYABLE)
    line = lines(database)[(W03, "w-2002")]
    assert (line.earned_minor, line.carried_in_minor, line.amount_minor) == (0, FEE, FEE)


# --- H2: holds only through the two-person route --------------------------------------------------------------------

@pytest.mark.parametrize(("roles", "step"), [(frozenset({"fa"}), "propose"), (frozenset({"sa"}), "propose"),
                                             (frozenset(), "propose"), (frozenset({"fo"}), "decide"),
                                             (frozenset({"sa"}), "decide"), (frozenset(), "decide")])
def test_the_service_refuses_the_wrong_role(database: Database, roles: frozenset[str], step: str) -> None:
    with database.session_factory() as session, session.begin():
        ref = service.hold_item(service.propose_hold(session, worker_id="w-1001", reason="other", note=None,
                                                     actor="stf-fo1", roles=frozenset({"fo"}), now=AFTER_CLOSE))["id"]
    with database.session_factory() as session, session.begin(), pytest.raises(ApiError) as refused:
        if step == "propose":
            service.propose_hold(session, worker_id="w-2002", reason="other", note=None, actor="stf-x", roles=roles,
                                 now=AFTER_CLOSE)
        else:
            service.decide_hold(session, ref=ref, approve=True, reason_code=None, actor="stf-x", roles=roles,
                                now=AFTER_CLOSE, hours=24)
    assert refused.value.details["reason"] == "role_required"
    with database.session_factory() as session:
        assert service.held_workers(session, ["w-1001", "w-2002"], AFTER_CLOSE) == []


def test_the_routes_refuse_the_wrong_role_and_the_same_person(api: TestClient, database: Database) -> None:
    body = {"worker_id": "w-1001", "reason": "bank_changed"}
    for uid in ("fa1", "sa1", "dh-d7", "au1", "cs1"):  # only an FO proposes
        assert reason(api.post(HOLDS, json=body, headers=key(f"h-{uid}", uid))) == "role_required", uid
    item = api.post(HOLDS, json=body, headers=key("h-ok", "fo1")).json()["id"]
    for uid in ("fo1", "fo2", "sa1", "dh-d7", "au1"):  # only an FA decides; FO+FA in one person is never granted
        assert reason(api.post(f"{HOLDS}/{item}/decision", json={"decision": "approve"}, headers=who(uid))) == \
            "role_required", uid
    with database.session_factory() as session:
        assert service.held_workers(session, ["w-1001"], AFTER_CLOSE) == []
    approved = api.post(f"{HOLDS}/{item}/decision", json={"decision": "approve"}, headers=who("fa1"))
    assert approved.status_code == 200 and approved.json()["decided_by"] != approved.json()["proposed_by"]
    assert {"payout.hold_proposed", "payout.hold_placed", "payout.hold_decided"} <= set(audit_kinds(database))


def test_no_path_places_a_hold_except_an_approved_proposal() -> None:
    """Guard: `_place_hold` is called only by `decide_hold`; no module builds a PayoutHold row or calls a hold
    placement of its own (the CLI `place-hold` / `propose-hold` are gone)."""
    tree = ast.parse(inspect.getsource(service))
    callers = {fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
               for call in ast.walk(fn) if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "_place_hold"}
    assert callers == {"decide_hold"}
    assert not hasattr(service, "place_hold")
    offenders = []
    for path in (BACKEND / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if path.name == "service.py" and path.parent.name == "payouts":
            continue
        if re.search(r"place_hold\(|(?<!class )\bPayoutHold\(|propose-hold|place-hold", text):
            offenders.append(str(path.relative_to(BACKEND)))
    assert offenders == []


# --- H3: a held partner's line leaves the batch, the rest proceeds -------------------------------------------------------

def two_payable(database: Database) -> None:
    complete(database, "job-1001", "w-1001", TUESDAY)
    complete(database, "job-1002", "w-2002", TUESDAY)
    close(database, W02, AFTER_CLOSE, minimum=BOTH_PAYABLE)


def test_a_hold_at_proposal_leaves_only_that_line_out(api: TestClient, database: Database) -> None:
    two_payable(database)
    hold(database, "w-2002", AFTER_CLOSE)
    proposed = api.post(BATCHES, json={"week": W02}, headers=key("h3-p1", "fo1"))
    assert proposed.status_code == 201, proposed.text
    assert ([l["worker_id"] for l in proposed.json()["lines"]], proposed.json()["amount_minor"]) == (["w-1001"], FEE)
    held = lines(database)[(W02, "w-2002")]
    assert (held.state, held.amount_minor, held.carry_forward_minor, held.batch_id, held.carried_to_week) == (
        "held", 0, FEE, None, None)
    assert "payout.line_held" in audit_kinds(database)
    # the held amount is carried into the next close (the hold has run out by then)
    close(database, W03, AFTER_CLOSE + timedelta(days=7), minimum=BOTH_PAYABLE)
    w03 = lines(database)[(W03, "w-2002")]
    assert (w03.carried_in_minor, w03.amount_minor, w03.state) == (FEE, FEE, "payable")
    assert lines(database)[(W02, "w-2002")].carried_to_week == W03


def test_a_hold_at_approval_or_transfer_carries_that_line_forward_and_pays_the_rest(
        api: TestClient, database: Database, clock: list[datetime]) -> None:
    two_payable(database)
    item = api.post(BATCHES, json={"week": W02}, headers=key("h3-p2", "fo1")).json()
    assert item["line_count"] == 2 and item["amount_minor"] == 2 * FEE
    hold(database, "w-2002", AFTER_CLOSE)  # after the proposal
    approved = api.post(f"{BATCHES}/{item['id']}/decision", json={"decision": "approve"}, headers=who("fa1"))
    assert approved.status_code == 200, approved.text
    assert (approved.json()["line_count"], approved.json()["amount_minor"]) == (1, FEE)
    assert [l["worker_id"] for l in approved.json()["lines"]] == ["w-1001"]

    hold(database, "w-1001", AFTER_CLOSE)  # every remaining line held: the transfer waits
    body = {"lines": [{"worker_id": "w-1001", "transfer_reference": "MOCKTRF-2030-W02-1"}]}
    refused = api.post(f"{BATCHES}/{item['id']}/transfers", json=body, headers=key("h3-t1", "fo2"))
    assert reason(refused) == "hold_active" and refused.json()["error"]["details"]["worker_ids"] == ["w-1001"]
    clock[0] = AFTER_CLOSE + timedelta(hours=25)
    paid = api.post(f"{BATCHES}/{item['id']}/transfers", json=body, headers=key("h3-t2", "fo2"))
    assert paid.status_code == 200 and paid.json()["status"] == "paid"


def test_a_hold_at_transfer_leaves_that_line_out_and_never_tells_them_paid(
        api: TestClient, database: Database) -> None:
    two_payable(database)
    item = api.post(BATCHES, json={"week": W02}, headers=key("h3-p3", "fo1")).json()
    api.post(f"{BATCHES}/{item['id']}/decision", json={"decision": "approve"}, headers=who("fa1"))
    hold(database, "w-2002", AFTER_CLOSE)
    transfers = f"{BATCHES}/{item['id']}/transfers"
    both = {"lines": [{"worker_id": "w-1001", "transfer_reference": "MOCKTRF-W02-1"},
                      {"worker_id": "w-2002", "transfer_reference": "MOCKTRF-W02-2"}]}
    refused = api.post(transfers, json=both, headers=key("h3-t3", "fo2"))  # never pay a held partner
    assert reason(refused) == "hold_active" and refused.json()["error"]["details"]["worker_ids"] == ["w-2002"]
    rest = {"lines": [{"worker_id": "w-1001", "transfer_reference": "MOCKTRF-W02-1"}]}
    paid = api.post(transfers, json=rest, headers=key("h3-t4", "fo2"))
    assert paid.status_code == 200, paid.text
    assert (paid.json()["status"], paid.json()["line_count"], paid.json()["amount_minor"]) == ("paid", 1, FEE)
    found = lines(database)
    assert found[(W02, "w-1001")].state == "paid"
    assert (found[(W02, "w-2002")].state, found[(W02, "w-2002")].carry_forward_minor) == ("held", FEE)
    with database.session_factory() as session:
        told = session.scalars(select(Notification.recipient_id).where(Notification.category == "payout_paid")).all()
        batch = session.get(PayoutBatch, int(item["id"][3:]))
        assert batch is not None and (batch.total_minor, batch.line_count) == (FEE, 1)
    assert told == ["w-1001"]
