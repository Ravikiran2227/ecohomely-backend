"""Marketing step 3 (contract 17.1, GRW-SEG-001, GRW-CMP-001): segments (counts and masked samples only), campaigns
(push/SMS, two-person), the send task (consent at send time, 2 per 7 days, quiet hours, rate limit, audience alarm,
stop) and results. Entra-shaped staff tokens, SQLite with real transactions, the mock sender. Synthetic data only."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.consent.models import ConsentSource, SubjectType
from app.consent.service import record as consent
from app.customers.models import Customer
from app.db.session import Database
from app.marketing import campaigns as mc
from app.marketing.campaign_models import CampaignRecipient
from app.regular_rm.models import RegularRmBooking
from app.scheduler import runner
from tests.conftest import make_settings, production_settings
from tests.gates_support import API, NOW, gates_app, key, reason, seed_staff, who
from tests.test_t_mkt_agencies import EXTRA, _setup_extra_staff

OPS = f"{API}/operations"
ON = {"marketing_enabled": True, "marketing_campaign_send_enabled": True}
DAY = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)  # 11:30 IST: outside quiet hours
NIGHT = datetime(2030, 1, 1, 17, 0, tzinfo=UTC)  # 22:30 IST: quiet hours


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _customer(s: Any, cid: str, name: str, *, phone: str | None = None, uid: str | None = None,
              days_old: int = 3) -> None:
    s.add(Customer(id=cid, name=name, active=True, phone_e164=phone, auth_provider="firebase" if uid else None,
                   auth_subject=uid, created_at=NOW - timedelta(days=days_old), updated_at=NOW))


def _opt_in(s: Any, cid: str, channel: str = "push", opt_in: bool = True, at: datetime = NOW) -> None:
    consent(s, subject_type=SubjectType.CUSTOMER, subject_id=cid, channel=channel, purpose="marketing", opt_in=opt_in,
            text_version="v1", source=ConsentSource.APP, recorded_by="test", now=at)


@pytest.fixture
def db(seeded_database: Database) -> Database:
    seed_staff(seeded_database)
    _setup_extra_staff(seeded_database)
    with seeded_database.session_factory() as s, s.begin():
        _customer(s, "c-a", "Anil Kumar", phone="+919000000101")
        _customer(s, "c-b", "Bina Shah", phone="+919000000102")
        _customer(s, "c-c", "Chitra Rao")  # no phone
        _customer(s, "c-old", "Old Timer", uid="uid-old", days_old=400)
        s.add(RegularRmBooking(booking_id="rb-1", seq=3, last_event_id="rb-1-3", last_action="complete",
                               occurred_at=NOW - timedelta(days=200), customer_uid="uid-old", partner_uid="uid-p",
                               status="completed", profession="Plumber", city="Visakhapatnam", price_source="server",
                               amount_minor=80_000, total_minor=80_000, payment_status="paid",
                               additional_work_status=None, received_at=NOW - timedelta(days=200)))
        s.flush()
        for cid in ("c-a", "c-b", "c-c", "c-old"):
            _opt_in(s, cid)
        _opt_in(s, "c-c", channel="sms")
        _opt_in(s, "c-b", opt_in=False, at=NOW + timedelta(seconds=1))  # withdrew push
    return seeded_database


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(db: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    yield from gates_app(db, tmp_path / "kyc", now=clock, **ON)


def _segment(client: TestClient, **rules: Any) -> dict[str, Any]:
    made = client.post(f"{OPS}/segments", headers=who("mk1"), json={"name": "Test", "rules": rules})
    assert made.status_code == 201, made.text
    return made.json()


def _campaign(client: TestClient, segment: str, k: int = 1, by: str = "mk1", **change: Any) -> Any:
    return client.post(f"{OPS}/campaigns", headers={**who(by), **key(k)},
                       json={"segment_id": segment, "channel": "push", "template_id": "tpl-push-comeback-1",
                             "purpose": "marketing", "schedule_at": NOW.isoformat(), **change})


def _approve(client: TestClient, cid: str) -> None:
    got = client.post(f"{OPS}/campaigns/{cid}/decision", headers=who("dh8"), json={"decision": "approve"})
    assert got.status_code == 200, got.text


def _results(db: Database, cid: str) -> dict[str, tuple[str, str | None]]:
    with db.session_factory() as s:
        return {r.customer_id: (r.status, r.reason) for r in s.scalars(
            select(CampaignRecipient).where(CampaignRecipient.campaign_id == cid))}


def test_segments_give_counts_and_masked_samples_only(client: TestClient) -> None:
    every = _segment(client)
    assert every["count"] == 5  # cust-1001 + four synthetic; the inactive cust-1002 never counts
    assert "Anil K." in every["masked_samples"] and not any(" " in s and not s.endswith(".")
                                                             for s in every["masked_samples"])
    assert _segment(client, new_within_days=30)["count"] == 3  # the three synthetic ones; older accounts are not new
    lapsed = _segment(client, product="regular", lapsed_days=90, min_spend_minor=50_000)
    assert lapsed["count"] == 1 and lapsed["masked_samples"] == ["Old T."]  # Regular, via the 05 account
    assert _segment(client, product="regular", lapsed_days=300)["count"] == 0
    assert _segment(client, pincodes=["530002"])["count"] == 0
    count = client.get(f"{OPS}/segments/{every['id']}/count", headers=who("au1"), params={"channel": "push"}).json()
    assert count["count"] == 5 and count["reachable"] == 3  # c-b withdrew, cust-1001 never opted in
    assert client.get(f"{OPS}/segments", headers=who("io1")).status_code == 403
    assert client.post(f"{OPS}/segments", headers=who("mk1"), json={"name": "x", "rules": {"phone": "1"}}
                       ).status_code == 422  # unknown rule
    for path in ("/segments/x/members", "/segments/x/export"):
        assert client.get(f"{OPS}{path}", headers=who("mk1")).status_code in (404, 405)  # no member list exists


def test_campaigns_are_push_or_sms_with_a_usable_template_and_two_people(client: TestClient, db: Database) -> None:
    seg = _segment(client)["id"]
    for channel in ("whatsapp", "email"):
        assert reason(_campaign(client, seg, 9, channel=channel)) == "channel_not_enabled"
    assert reason(_campaign(client, seg, 8, channel="sms", template_id="tpl-sms-comeback-1")) == "template_missing"
    assert reason(_campaign(client, seg, 7, template_id="tpl-nope")) == "template_missing"
    assert reason(_campaign(client, _segment(client, pincodes=["530002"])["id"], 6)) == "segment_empty"
    assert _campaign(client, seg, 5, by="dh8").status_code == 403  # only MK proposes
    made = _campaign(client, seg)
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["status"] == "proposed" and body["audience_estimate"] == 3 and body["blocked_by_caps"] == 0
    assert _campaign(client, seg).json() == body  # replay
    queue = client.get(f"{OPS}/departments/D8/queue", headers=who("dh8"), params={"kind": "campaign"}).json()
    assert [i["ref"] for i in queue["items"]] == [body["id"]]
    decide = f"{OPS}/campaigns/{body['id']}/decision"
    assert client.post(decide, headers=who("mk2"), json={"decision": "approve"}).status_code == 403
    assert reason(client.post(decide, headers=who("dh8"), json={"decision": "reject"})) == "reason_required"
    _approve(client, body["id"])
    assert reason(client.post(decide, headers=who("dh8"), json={"decision": "approve"})) == "already_decided"


def test_the_send_task_honours_consent_caps_quiet_hours_and_the_rate(client: TestClient, db: Database) -> None:
    seg = _segment(client)["id"]
    cid = _campaign(client, seg).json()["id"]
    sender = mc.MockMarketingSender()
    assert mc.run_sends(db, make_settings(**ON), DAY, sender)["campaigns"] == {}  # not approved: nothing sent
    _approve(client, cid)
    assert mc.run_sends(db, make_settings(**ON), NIGHT, sender)["held_quiet_hours"] is True
    first = mc.run_sends(db, make_settings(**ON, marketing_sends_per_minute=2), DAY, sender)
    assert len(sender.sent) == 2 and first["campaigns"][cid]["completed"] is False  # the rate limit
    mc.run_sends(db, make_settings(**ON), DAY, sender)
    assert _results(db, cid) == {"c-a": ("sent", None), "c-c": ("sent", None), "c-old": ("sent", None),
                                 "c-b": ("suppressed", "no_consent"), "cust-1001": ("suppressed", "no_consent")}
    assert len(sender.sent) == 3
    # The cap (2 per 7 days): two more campaigns reach c-a once more and then never again this week.
    for k in (2, 3):
        other = _campaign(client, seg, k).json()["id"]
        _approve(client, other)
        mc.run_sends(db, make_settings(**ON), DAY + timedelta(minutes=k), sender)
    caps = [r for r in _rows_for(db, "c-a") if r == ("suppressed", "cap")]
    assert len(caps) == 1  # sent twice in 7 days, the third one capped
    results = client.get(f"{OPS}/campaigns/{cid}/results", headers=who("fa1")).json()
    assert (results["sent"], results["suppressed"], results["attribution"]) == (3, {"no_consent": 2}, "not_enabled")


def _rows_for(db: Database, customer: str) -> list[tuple[str, str | None]]:
    with db.session_factory() as s:
        return [(r.status, r.reason) for r in s.scalars(select(CampaignRecipient).where(
            CampaignRecipient.customer_id == customer).order_by(CampaignRecipient.id))]


def test_stop_alarm_and_opt_outs(client: TestClient, db: Database) -> None:
    seg = _segment(client)["id"]
    stopped = _campaign(client, seg, 1).json()["id"]
    _approve(client, stopped)
    got = client.post(f"{OPS}/campaigns/{stopped}/stop", headers=who("sa1"), json={"reason_code": "wrong_audience"})
    assert got.status_code == 200 and got.json()["status"] == "stopped"
    assert mc.run_sends(db, make_settings(**ON), DAY)["campaigns"] == {}  # nothing goes out
    assert client.post(f"{OPS}/campaigns/{stopped}/stop", headers=who("mk1"),
                       json={"reason_code": "again"}).status_code == 409
    alarm = _campaign(client, seg, 2).json()["id"]
    _approve(client, alarm)
    report = mc.run_sends(db, make_settings(**ON, marketing_audience_alarm=2), DAY)
    assert report["stopped_alarm"] == [alarm] and _results(db, alarm) == {}
    sent = _campaign(client, seg, 3).json()["id"]
    _approve(client, sent)
    mc.run_sends(db, make_settings(**ON), DAY)
    with db.session_factory() as s, s.begin():
        _opt_in(s, "c-a", opt_in=False, at=DAY + timedelta(days=2))  # withdrew after the send
    assert client.get(f"{OPS}/campaigns/{sent}/results", headers=who("au1")).json()["opt_outs_7d"] == 1


def test_sms_needs_a_phone_and_production_refuses_the_mock_sender(client: TestClient, db: Database,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from app.marketing import templates

    monkeypatch.setattr(templates, "TEMPLATES", (*templates.TEMPLATES, templates.Template(
        "tpl-sms-test", "sms", "", "ECOHOMELY: test", "dlt-test-1", "provisional")))
    seg = _segment(client)["id"]
    cid = _campaign(client, seg, channel="sms", template_id="tpl-sms-test").json()["id"]
    _approve(client, cid)
    mc.run_sends(db, make_settings(**ON), DAY)
    assert _results(db, cid)["c-c"] == ("suppressed", "no_phone")  # opted in to SMS, but no phone on file
    with pytest.raises(ValueError, match="MARKETING_CAMPAIGN_SEND_ENABLED"):
        production_settings(marketing_campaign_send_enabled=True)
    tasks = {t.name: t for t in runner.TASKS}
    assert tasks["campaign_send"].enabled(make_settings(**ON))
    assert not tasks["campaign_send"].enabled(make_settings(marketing_enabled=True))
    assert EXTRA["mk1"] == ["mk"]
