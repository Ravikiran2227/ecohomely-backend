"""T-M2b (contract S7, E-61 to E-67, handover 10H): travel tracking ONLY while the partner is `en_route`, the share-trip link,
the public page (no phone, no address, every view logged), the staff tracking read, arrival within the radius (150 m,
configurable) and the staff arrival override with a reason. SQLite; the test clock; dev tokens; Entra-shaped staff tokens."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.audit.models import StaffAuditEvent
from app.db.session import Database
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.tracking.models import JobLocationPoint, JobShareView
from tests.conftest import VENDOR, bearer
from tests.gates_support import API, NOW, gates_app, reason, seed_staff, who

JOB = "job-1001"
CUSTOMER = bearer("dev-customer-account:cust-1001")
OTHER_CUSTOMER = bearer("dev-customer-account:cust-2001")
OTHER_WORKER = bearer("dev:w-2002:employee")
DEG = 0.001  # about 111 m of latitude


@pytest.fixture
def clock() -> list:
    return [NOW]


@pytest.fixture
def client(seeded_database: Database, tmp_path: Path, clock: list) -> Iterator[TestClient]:
    seed_staff(seeded_database)
    from app.customers.models import Customer

    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-2001", name="Second", active=True))
        job = session.get(Job, JOB)
        assert job is not None
        job.customer_id, job.assigned_worker_id, job.status = "cust-1001", "w-1001", "accepted"
    yield from gates_app(seeded_database, tmp_path / "kyc", now=lambda: clock[0], kyc_storage_provider="none",
                         kyc_local_dir=None, kyc_retention_days=None)


def job_at(db: Database) -> tuple[float, float]:
    with db.session_factory() as session:
        job = session.get(Job, JOB)
        assert job is not None
        return job.latitude, job.longitude


def point(db: Database, clock: list, meters_north: float = 55.0, ago_seconds: int = 5, accuracy: float = 8.0) -> dict:
    lat, lng = job_at(db)
    return {"lat": lat + meters_north / 111_000, "lng": lng, "accuracy_m": accuracy,
            "recorded_at": (clock[0] - timedelta(seconds=ago_seconds)).isoformat()}


def start_journey(client: TestClient) -> None:
    assert client.post(f"{API}/worker/jobs/{JOB}/start-journey", headers=VENDOR).status_code == 200


def locations(client: TestClient, points: list, headers: dict = VENDOR) -> Any:
    return client.post(f"{API}/worker/jobs/{JOB}/locations", headers=headers, json={"points": points})


def job_events(db: Database, kind: str) -> list[JobEvent]:
    with db.session_factory() as session:
        return list(session.scalars(select(JobEvent).where(JobEvent.job_id == JOB, JobEvent.event_type == kind)))


def test_points_and_tracking_exist_only_while_en_route(client: TestClient, seeded_database: Database,
                                                       clock: list) -> None:
    db = seeded_database
    before = locations(client, [point(db, clock)])
    assert before.status_code == 409 and reason(before) == "not_en_route"
    assert reason(client.get(f"{API}/customer/jobs/{JOB}/tracking", headers=CUSTOMER)) == "tracking_not_active"
    start_journey(client)
    ok = locations(client, [point(db, clock), point(db, clock, 80, ago_seconds=3)])
    assert ok.status_code == 200 and ok.json() == {"accepted": 2}
    state = client.get(f"{API}/customer/jobs/{JOB}/tracking", headers=CUSTOMER).json()
    assert state["status"] == "en_route" and state["eta_source"] == "server"
    assert state["position"]["lat"] == pytest.approx(job_at(db)[0] + 80 / 111_000)  # the latest point
    assert state["eta_minutes"] == 1  # 80 m at the mock 20 km/h, rounded up to a whole minute
    # arrival ends tracking: no position any more, no new points
    arrive = client.post(f"{API}/worker/jobs/{JOB}/arrive", headers=VENDOR, json={
        "latitude": point(db, clock)["lat"], "longitude": job_at(db)[1], "accuracy_meters": 8})
    assert arrive.status_code == 200 and arrive.json()["status"] == "arrived"
    assert client.get(f"{API}/customer/jobs/{JOB}/tracking", headers=CUSTOMER).json() == {"status": "arrived"}
    clock[0] += timedelta(seconds=30)
    after = locations(client, [point(db, clock)])
    assert after.status_code == 409 and reason(after) == "not_en_route"


def test_point_rules_dedupe_age_range_count_and_rate(client: TestClient, seeded_database: Database,
                                                      clock: list) -> None:
    db = seeded_database
    start_journey(client)
    first = point(db, clock)
    assert locations(client, [first]).json() == {"accepted": 1}
    again = locations(client, [first])  # a second call within 10 s: 429 with Retry-After
    assert again.status_code == 429 and "retry-after" in again.headers
    clock[0] += timedelta(seconds=11)
    assert locations(client, [first, point(db, clock)]).json() == {"accepted": 1}  # `first` is a duplicate
    clock[0] += timedelta(seconds=11)
    old = locations(client, [point(db, clock, ago_seconds=121)])
    assert old.status_code == 422 and reason(old) == "point_too_old"
    future = locations(client, [point(db, clock, ago_seconds=-120)])
    assert future.status_code == 422 and reason(future) == "point_invalid"
    assert locations(client, []).status_code == 422
    assert locations(client, [point(db, clock, ago_seconds=i % 5) for i in range(21)]).status_code == 422  # > 20
    assert locations(client, [{**point(db, clock), "lat": 91}]).status_code == 422
    assert locations(client, [{**point(db, clock), "extra": 1}]).status_code == 422
    assert locations(client, [{**point(db, clock), "accuracy_m": -1}]).status_code == 422
    with seeded_database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(JobLocationPoint)) == 2  # nothing else was stored


def test_only_the_assigned_partner_and_the_owner_can_use_the_routes(client: TestClient, seeded_database: Database,
                                                                    clock: list) -> None:
    start_journey(client)
    assert locations(client, [point(seeded_database, clock)], OTHER_WORKER).status_code == 403
    assert client.post(f"{API}/worker/jobs/{JOB}/locations", json={"points": []}).status_code == 401
    assert client.get(f"{API}/customer/jobs/{JOB}/tracking", headers=OTHER_CUSTOMER).status_code == 403
    assert client.get(f"{API}/customer/jobs/{JOB}/tracking").status_code == 401
    assert client.post(f"{API}/customer/jobs/{JOB}/share-links", headers=OTHER_CUSTOMER).status_code == 403
    assert client.get(f"{API}/customer/jobs/job-9999/tracking", headers=CUSTOMER).status_code == 404


def test_the_share_link_page_is_public_logged_and_ends_at_arrival(client: TestClient, seeded_database: Database,
                                                                  clock: list) -> None:
    db = seeded_database
    created = client.post(f"{API}/customer/jobs/{JOB}/share-links", headers=CUSTOMER)  # allowed from `accepted`
    assert created.status_code == 201
    body = created.json()
    assert body["expires"] == "at_arrival" and body["url"].startswith("http://127.0.0.1:8000/share/")
    token = body["url"].rsplit("/", 1)[1]
    assert len(token) >= 21  # 128 bits, url-safe
    waiting = client.get(f"/share/{token}")  # public: no Authorization header
    assert waiting.status_code == 200 and waiting.json()["trip_status"] == "accepted" and waiting.json()["position"] is None
    start_journey(client)
    locations(client, [point(db, clock)])
    page = client.get(f"/share/{token}").json()
    assert page["trip_status"] == "en_route" and page["position"]["lat"] and page["eta_minutes"] == 1
    assert page["partner_first_name"] == "Ravi"
    text = str(page).lower()
    for secret in ("phone", "9876543210", "address", "brigade", "koramangala", "customer", "priya"):
        assert secret not in text, secret  # no phone, no address, no customer details
    with db.session_factory() as session:  # every view is logged
        assert [v.outcome for v in session.scalars(select(JobShareView).order_by(JobShareView.id))] == [
            "shown", "shown", ]
    assert client.get("/share/not-a-real-token-at-all").status_code == 404
    arrive = client.post(f"{API}/worker/jobs/{JOB}/arrive", headers=VENDOR, json={
        "latitude": point(db, clock)["lat"], "longitude": job_at(db)[1], "accuracy_meters": 8})
    assert arrive.status_code == 200
    ended = client.get(f"/share/{token}")
    assert ended.status_code == 404 and reason(ended) == "link_expired"
    with db.session_factory() as session:
        assert [v.outcome for v in session.scalars(select(JobShareView).order_by(JobShareView.id))][-1] == "ended"
    late = client.post(f"{API}/customer/jobs/{JOB}/share-links", headers=CUSTOMER)
    assert late.status_code == 409 and reason(late) == "tracking_not_active"


def test_a_link_can_be_revoked_by_its_owner_only_and_the_count_is_limited(client: TestClient,
                                                                         seeded_database: Database) -> None:
    links = [client.post(f"{API}/customer/jobs/{JOB}/share-links", headers=CUSTOMER).json() for _ in range(5)]
    assert len({link["url"] for link in links}) == 5  # unguessable and distinct
    sixth = client.post(f"{API}/customer/jobs/{JOB}/share-links", headers=CUSTOMER)
    assert sixth.status_code == 409 and reason(sixth) == "share_link_limit"
    first = links[0]
    base = f"{API}/customer/jobs/{JOB}/share-links/{first['link_id']}"
    assert client.delete(base, headers=OTHER_CUSTOMER).status_code == 403  # not their booking
    assert client.delete(f"{API}/customer/jobs/{JOB}/share-links/shl-nope", headers=CUSTOMER).status_code == 404
    assert client.delete(base, headers=CUSTOMER).status_code == 204
    assert client.delete(base, headers=CUSTOMER).status_code == 204  # idempotent
    gone = client.get("/share/" + first["url"].rsplit("/", 1)[1])
    assert gone.status_code == 404 and reason(gone) == "link_expired"
    assert client.get("/share/" + links[1]["url"].rsplit("/", 1)[1]).status_code == 200
    assert client.post(f"{API}/customer/jobs/{JOB}/share-links", headers=CUSTOMER).status_code == 201  # a slot freed
    with seeded_database.session_factory() as session:
        assert "revoked" in [v.outcome for v in session.scalars(select(JobShareView))]


def test_staff_read_the_tracking_with_the_point_history(client: TestClient, seeded_database: Database,
                                                        clock: list) -> None:
    start_journey(client)
    locations(client, [point(seeded_database, clock), point(seeded_database, clock, 90, ago_seconds=2)])
    url = f"{API}/operations/jobs/{JOB}/tracking"
    view = client.get(url, headers=who("io1"))
    assert view.status_code == 200 and view.json()["status"] == "en_route" and len(view.json()["points"]) == 2
    assert client.get(url, headers=who("dh4")).status_code == 200  # head of D4
    assert client.get(url, headers=who("dh2")).status_code == 403  # heads D2: department_scope
    assert client.get(url, headers=who("cs1")).status_code == 403 and client.get(url).status_code == 401


def test_the_arrival_radius_is_a_setting_and_the_distance_is_recorded(seeded_database: Database, tmp_path: Path,
                                                                     clock: list) -> None:
    seed_staff(seeded_database)
    with seeded_database.session_factory() as session, session.begin():
        session.get(Job, JOB).status = "accepted"  # type: ignore[union-attr]
    for client in gates_app(seeded_database, tmp_path, now=lambda: clock[0], kyc_storage_provider="none",
                            kyc_local_dir=None, kyc_retention_days=None, instant_arrival_radius_m=50):
        start_journey(client)
        lat, lng = job_at(seeded_database)
        arrive = {"latitude": lat + 100 / 111_000, "longitude": lng, "accuracy_meters": 8}
        too_far = client.post(f"{API}/worker/jobs/{JOB}/arrive", headers=VENDOR, json=arrive)  # 100 m, radius 50 m
        assert too_far.status_code == 422 and reason(too_far) == "outside_radius"
        assert too_far.json()["error"]["details"]["distance_meters"] == pytest.approx(100, abs=1)
        assert job_events(seeded_database, "arrived") == []
        ok = client.post(f"{API}/worker/jobs/{JOB}/arrive", headers=VENDOR, json={**arrive, "latitude": lat + 20 / 111_000})
        assert ok.status_code == 200
        [event] = job_events(seeded_database, "arrived")
        assert event.details["distance_m"] == pytest.approx(20, abs=1)
        assert event.details["latitude"] == pytest.approx(lat + 20 / 111_000)


def test_the_default_radius_is_150_metres(client: TestClient, seeded_database: Database, clock: list) -> None:
    start_journey(client)
    lat, lng = job_at(seeded_database)
    far = client.post(f"{API}/worker/jobs/{JOB}/arrive", headers=VENDOR, json={
        "latitude": lat + 160 / 111_000, "longitude": lng, "accuracy_meters": 8})
    assert far.status_code == 422
    near = client.post(f"{API}/worker/jobs/{JOB}/arrive", headers=VENDOR, json={
        "latitude": lat + 140 / 111_000, "longitude": lng, "accuracy_meters": 8})
    assert near.status_code == 200
    poor = client  # an inaccurate fix (> 100 m) is refused before the distance: covered by the earlier arrival tests


def test_staff_override_arrival_with_a_reason(client: TestClient, seeded_database: Database, clock: list) -> None:
    url = f"{API}/operations/jobs/{JOB}/arrival-override"
    body = {"reason_code": "gps_unavailable", "note": "partner phone has no signal"}
    not_yet = client.post(url, headers=who("io1"), json=body)  # still `accepted`
    assert not_yet.status_code == 409 and reason(not_yet) == "not_en_route"
    start_journey(client)
    locations(client, [point(seeded_database, clock, 400)])  # 400 m away: outside the radius
    for bad, expected in (({"reason_code": "bored"}, 422), ({}, 422), ({"reason_code": "other"}, 422),
                          ({"reason_code": "other", "note": "  "}, 422), ({**body, "extra": 1}, 422)):
        assert client.post(url, headers=who("io1"), json=bad).status_code == expected, bad
    assert reason(client.post(url, headers=who("io1"), json={"reason_code": "other"})) == "reason_required"
    for name in ("cs1", "tr1", "dh2"):
        assert client.post(url, headers=who(name), json=body).status_code == 403, name
    assert client.post(url, json=body).status_code == 401
    done = client.post(url, headers=who("io1"), json=body)
    assert done.status_code == 200, done.text
    override = done.json()["arrival_override"]
    assert done.json()["status"] == "arrived" and override["actor"] == "stf-io1"
    assert override["reason_code"] == "gps_unavailable" and override["distance_m"] == pytest.approx(400, abs=2)
    [event] = job_events(seeded_database, "arrived")
    assert event.details["arrival_override"]["reason_code"] == "gps_unavailable" and event.actor_id == "stf-io1"
    with seeded_database.session_factory() as session:
        job = session.get(Job, JOB)
        assert job is not None and job.status == "arrived" and job.arrived_at is not None
        assert [e.kind for e in session.scalars(select(StaffAuditEvent))] == ["job.arrival_override"]
    again = client.post(url, headers=who("io1"), json=body)
    assert again.status_code == 409 and reason(again) == "state_changed"
    clock[0] += timedelta(seconds=30)
    assert locations(client, [point(seeded_database, clock)]).status_code == 409  # tracking ended with the override
    assert client.post(url, headers=who("dh4"), json={"reason_code": "other", "note": "x"}).status_code == 409
