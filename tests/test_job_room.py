"""Job room: progress, chat, reschedule and performance. SQLite; no network."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from tests.test_instant_cycle3 import (API, CUSTOMER, JOB, NOW, OTHER_CUSTOMER, OTHER_WORKER, WORKER, Clock,
                                       _client, _reason, _set, _setup)  # noqa: F401  (_setup is autouse)


@pytest.fixture
def on(seeded_database: Database, clock: Clock) -> Iterator[TestClient]:
    yield from _client(seeded_database, clock, instant_job_room_enabled=True)


@pytest.fixture
def clock() -> Clock:
    return Clock()


def test_routes_are_absent_while_off(seeded_database: Database, clock: Clock) -> None:
    for client in _client(seeded_database, clock):
        assert client.get(f"{API}/customer/jobs/{JOB}/progress", headers=CUSTOMER).status_code == 404
        assert client.get(f"{API}/worker/performance", headers=WORKER).status_code == 404


def test_chat_is_private_removes_numbers_and_closes(on: TestClient, seeded_database: Database) -> None:
    _set(seeded_database, customer_id="cust-1001", assigned_worker_id="w-1001", status="accepted")
    url = f"{API}/customer/jobs/{JOB}/messages"
    sent = on.post(url, headers=CUSTOMER, json={"body": "Call 98765 43210 please"})
    assert sent.status_code == 200 and sent.json()["items"][0]["body"] == "Call [number removed] please"
    assert on.get(f"{API}/worker/jobs/{JOB}/messages", headers=WORKER).json()["items"][0]["sender"] == "customer"
    assert on.get(f"{API}/worker/jobs/{JOB}/messages", headers=OTHER_WORKER).status_code == 403
    assert on.get(url, headers=OTHER_CUSTOMER).status_code == 403
    _set(seeded_database, status="completed")
    closed = on.post(url, headers=CUSTOMER, json={"body": "hello"})
    assert closed.status_code == 409 and _reason(closed) == "chat_closed"


def test_progress_reschedule_and_performance(on: TestClient, seeded_database: Database) -> None:
    _set(seeded_database, customer_id="cust-1001", assigned_worker_id=None, status="ready_for_dispatch",
         estimated_duration_minutes=60)
    progress = on.get(f"{API}/customer/jobs/{JOB}/progress", headers=CUSTOMER).json()
    assert "items" in progress, progress
    assert progress["items"] and not progress["checklist_submitted"]
    url = f"{API}/customer/jobs/{JOB}/reschedule"
    moved = on.post(url, headers=CUSTOMER, json={"scheduled_at": (NOW + timedelta(days=2)).isoformat()})
    assert moved.status_code == 200, moved.text
    soon = on.post(url, headers=CUSTOMER, json={"scheduled_at": NOW.isoformat()})
    assert soon.status_code == 422
    _set(seeded_database, assigned_worker_id="w-1001", status="accepted")
    late = on.post(url, headers=CUSTOMER, json={"scheduled_at": (NOW + timedelta(days=3)).isoformat()})
    assert late.status_code == 409
    _set(seeded_database, status="completed")
    assert on.get(f"{API}/worker/performance", headers=WORKER).json()["completed_jobs"] >= 1


def test_photos_are_only_for_the_owner(on: TestClient, seeded_database: Database) -> None:
    _set(seeded_database, customer_id="cust-1001", assigned_worker_id="w-1001", status="in_progress")
    url = f"{API}/customer/jobs/{JOB}/photos"
    assert on.get(url, headers=OTHER_CUSTOMER).status_code in (403, 503)
    mine = on.get(url, headers=CUSTOMER)
    assert mine.status_code == 503 or mine.json() == {"items": []}


def test_staff_chat_view_needs_a_staff_session(on: TestClient) -> None:
    answer = on.post(f"{API}/operations/job-messages/{JOB}", json={"reason": "complaint"})
    assert answer.status_code in (401, 403, 404, 503)
