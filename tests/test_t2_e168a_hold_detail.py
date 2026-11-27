"""E-168a (PROPOSED R1, `agent_logs/CONTRACT_PROPOSED_R1.md` §9), built by T2: `GET /operations/payout-holds/{ph-n}`.
Same readers as the list (FO, FA, DH of D7, SA, AU); the detail adds `source` (`staff`, `system:kyc`, `system:mpin`)
and `hold_until` once approved. No write; 404 `hold_unknown` for an unknown or malformed id."""

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from app.payouts import service
from tests.test_t2_m4_payouts import AFTER_CLOSE, HOLDS, _emulator, api, clock, database, key, reason, who  # noqa: F401


def _propose(api: TestClient, uid: str = "fo1") -> str:  # noqa: F811
    created = api.post(HOLDS, json={"worker_id": "w-1001", "reason": "bank_changed"}, headers=key("e168a-1", uid))
    assert created.status_code == 201
    return created.json()["id"]


def test_the_detail_shows_proposer_decider_hold_until_and_source(api: TestClient) -> None:  # noqa: F811
    item = _propose(api)
    pending = api.get(f"{HOLDS}/{item}", headers=who("fa1"))
    assert pending.status_code == 200
    body = pending.json()
    assert (body["id"], body["status"], body["proposed_by"], body["source"], body["hold_until"]) == (
        item, "pending", body["proposed_by"], "staff", None)
    assert api.post(f"{HOLDS}/{item}/decision", json={"decision": "approve"}, headers=who("fa1")).status_code == 200
    done = api.get(f"{HOLDS}/{item}", headers=who("au1")).json()
    assert done["status"] == "approved" and done["decided_by"] and done["hold_until"].startswith("2030-01-14T18:30")
    assert done == {**api.get(HOLDS, headers=who("au1")).json()["items"][0], "source": "staff"}  # list item + source


@pytest.mark.parametrize("uid,allowed", [("fo1", True), ("fa1", True), ("dh-d7", True), ("sa1", True), ("au1", True),
                                         ("dh-d4", False), ("cs1", False)])
def test_the_detail_has_the_list_readers_only(api: TestClient, uid: str, allowed: bool) -> None:  # noqa: F811
    item = _propose(api)
    got = api.get(f"{HOLDS}/{item}", headers=who(uid))
    assert (got.status_code == 200) is allowed, got.text


@pytest.mark.parametrize("ref", ["ph-999", "ph-x", "999", "pb-1"])
def test_an_unknown_hold_is_404(api: TestClient, ref: str) -> None:  # noqa: F811
    assert reason(api.get(f"{HOLDS}/{ref}", headers=who("fa1"))) == "hold_unknown"


def test_source_marks_automated_proposals() -> None:
    assert [service.hold_source(a) for a in ("stf-fo1", "system:kyc", "system:mpin", "system:other")] == [
        "staff", "system:kyc", "system:mpin", "staff"]
