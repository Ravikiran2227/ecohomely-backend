"""T-I: migration 0040 (support tickets) on a temporary SQLite file and the disposable PostgreSQL only.

Upgrade creates both tables with their constraints (category, status, owner type, author type, one idempotency key per
owner); downgrade of an empty schema restores the earlier shape; with a ticket it is refused and changes nothing."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0039_t_m3_extras_ratings_refunds"
HEAD = "0040_t_support_tickets"
REFUSED = (IntegrityError, DBAPIError)
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _ticket(url: str, ticket_id: str, owner: str = "cust-1", category: str = "booking", status: str = "open",
            owner_type: str = "customer", key: str | None = None) -> None:
    key_sql = "NULL" if key is None else f"'{key}'"
    _exec(url, "INSERT INTO support_tickets (id, owner_type, owner_id, category, subject, description, status, created_by, "
               "idempotency_key, first_response_due_at, resolution_due_at, created_at, updated_at) VALUES "
               f"('{ticket_id}', '{owner_type}', '{owner}', '{category}', 's', 'd', '{status}', '{owner}', {key_sql}, "
               f"{T}, {T}, {T}, {T})")


def test_upgrade_creates_the_tables_and_their_constraints(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    assert "support_tickets" not in inspect(create_engine(url)).get_table_names()
    command.upgrade(config, HEAD)
    assert {"support_tickets", "ticket_messages"} <= set(inspect(create_engine(url)).get_table_names())
    _ticket(url, "tk-1", key="k1")
    for bad in ({"category": "gossip"}, {"status": "weird"}, {"owner_type": "staff"}):
        with pytest.raises(REFUSED):
            _ticket(url, "tk-bad", key="kb", **bad)
    with pytest.raises(REFUSED):  # one key per owner
        _ticket(url, "tk-2", key="k1")
    _ticket(url, "tk-3", owner="cust-2", key="k1")  # another owner may reuse it
    _ticket(url, "tk-4")
    _ticket(url, "tk-5")  # no key: several allowed
    with pytest.raises(REFUSED):
        _exec(url, f"INSERT INTO ticket_messages (ticket_id, author_type, author_id, body, created_at) "
                   f"VALUES ('tk-1', 'robot', 'x', 'b', {T})")
    _exec(url, f"INSERT INTO ticket_messages (ticket_id, author_type, author_id, body, created_at) "
               f"VALUES ('tk-1', 'staff', 'stf-1', 'b', {T})")


def test_downgrade_without_tickets_restores_and_with_a_ticket_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert "support_tickets" not in inspect(create_engine(url)).get_table_names()
    command.upgrade(config, HEAD)
    _ticket(url, "tk-1")
    with pytest.raises(Exception, match="Refusing to downgrade 0040"):
        command.downgrade(config, PREVIOUS)
    assert {"support_tickets", "ticket_messages"} <= set(inspect(create_engine(url)).get_table_names())
    # Close the connection: left open, it holds a lock that blocks the fixture's DROP TABLE on PostgreSQL.
    with create_engine(url).connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM support_tickets")).scalar() == 1
