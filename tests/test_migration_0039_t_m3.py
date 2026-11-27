"""T-M3: migration 0039 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only.

- Upgrade: `extra_work_items` gains the C2 columns and the new charge states, and several proposed items per job are allowed
  (the one-proposed index is gone); `job_ratings` and `refund_requests` hold their constraints (stars, one rating per job and
  party, two different people on a refund request).
- Downgrade without such data restores the earlier shape; with a C2 line, a charged item, several proposed items, a rating or
  a request it is refused and changes nothing; offline refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0038_t_tracking"
HEAD = "0039_t_m3_extras_ratings_refunds"
REFUSED = (IntegrityError, DBAPIError)
T = "'2030-01-03 05:00:00+00'"
NEW_COLUMNS = {"catalogue_item_id", "quantity", "unit_amount_minor", "payment_id"}


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _item(url: str, item_id: str, status: str = "proposed", charge: str = "not_collected", extra: str = "") -> None:
    pairs = ([extra] if extra else []) + ([f"decided_at={T}"] if status in ("approved", "declined") else [])  # the CHECK
    columns = "".join(", " + pair.split("=")[0] for pair in pairs)
    values = "".join(", " + pair.split("=", 1)[1] for pair in pairs)
    _exec(url, "INSERT INTO extra_work_items (id, job_id, worker_id, status, title, description, amount_minor, "
               "gst_rate_bps, gst_minor, total_minor, currency, charge_status, idempotency_key, request_fingerprint, "
               f"created_at, updated_at{columns}) VALUES ('{item_id}', 'job-1', 'w-1', '{status}', 't', 'd', 100, 1800, "
               f"18, 118, 'INR', '{charge}', 'key-{item_id}', 'f', {T}, {T}{values})")


def _payment(url: str) -> None:
    _exec(url, "INSERT INTO payments (id, job_id, provider, provider_order_id, receipt, amount_minor, currency, status, "
               f"refunded_minor, expires_at, created_at, updated_at, kind, sequence) VALUES ('pay-1', 'job-1', 'mock', "
               f"'order-1', 'r-1', 1000, 'INR', 'created', 0, {T}, {T}, {T}, 'advance', 1)")


def test_upgrade_allows_several_proposed_items_and_the_new_charge_states(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _seed_job(create_engine(url))
    _item(url, "xw-1")
    with pytest.raises(REFUSED):  # before: one proposed item per job
        _item(url, "xw-2")
    with pytest.raises(REFUSED):  # before: only `not_collected`
        _item(url, "xw-3", status="declined", charge="collected")
    command.upgrade(config, HEAD)
    assert NEW_COLUMNS <= {c["name"] for c in inspect(create_engine(url)).get_columns("extra_work_items")}
    _item(url, "xw-2")  # several proposed items now
    _item(url, "xw-4", status="approved", charge="awaiting_payment")
    with pytest.raises(REFUSED):
        _item(url, "xw-5", charge="bogus")
    assert _scalar(url, "SELECT COUNT(*) FROM extra_work_items WHERE status = 'proposed'") == 2  # xw-1 kept


def test_ratings_and_refund_requests_hold_their_constraints(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    rating = ("INSERT INTO job_ratings (id, job_id, party, rater_id, stars, created_at) "
              f"VALUES ('{{id}}', 'job-1', '{{party}}', 'x', {{stars}}, {T})")
    _exec(url, rating.format(id="r1", party="customer", stars=5))
    for bad in (dict(id="r2", party="customer", stars=4),  # one rating per job and party
                dict(id="r3", party="partner", stars=0), dict(id="r4", party="partner", stars=6),
                dict(id="r5", party="staff", stars=3)):
        with pytest.raises(REFUSED):
            _exec(url, rating.format(**bad))
    _exec(url, rating.format(id="r6", party="partner", stars=1))
    _payment(url)
    request = ("INSERT INTO refund_requests (id, payment_id, job_id, amount_minor, reason, state, requested_by, "
               "requested_role, requested_at{cols}) VALUES ('{id}', 'pay-1', 'job-1', {amount}, '{reason}', '{state}', "
               f"'stf-a', 'cs', {T}{{vals}})")
    _exec(url, request.format(id="q1", amount=100, reason="goodwill", state="pending", cols="", vals=""))
    decided = f", decided_by, decided_at"
    _exec(url, request.format(id="q2", amount=100, reason="goodwill", state="approved", cols=decided,
                              vals=f", 'stf-b', {T}"))
    for bad in (dict(id="q3", amount=100, reason="goodwill", state="approved", cols=decided, vals=f", 'stf-a', {T}"),
                dict(id="q4", amount=100, reason="goodwill", state="approved", cols="", vals=""),  # decided w/o decider
                dict(id="q5", amount=100, reason="goodwill", state="pending", cols=decided, vals=f", 'stf-b', {T}"),
                dict(id="q6", amount=0, reason="goodwill", state="pending", cols="", vals=""),
                dict(id="q7", amount=100, reason="bribe", state="pending", cols="", vals=""),
                dict(id="q8", amount=100, reason="goodwill", state="maybe", cols="", vals="")):
        with pytest.raises(REFUSED):
            _exec(url, request.format(**bad))


def test_downgrade_without_such_data_restores_the_earlier_shape(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    _item(url, "xw-1")  # one proposed item: expressible in the earlier shape
    command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    assert not NEW_COLUMNS & {c["name"] for c in inspect(create_engine(url)).get_columns("extra_work_items")}
    assert "job_ratings" not in inspect(create_engine(url)).get_table_names()
    with pytest.raises(REFUSED):  # the one-proposed rule is back
        _item(url, "xw-2")
    command.upgrade(config, HEAD)  # re-upgrade
    assert "refund_requests" in inspect(create_engine(url)).get_table_names()


@pytest.mark.parametrize("what", ["c2_line", "charged", "several_proposed", "rating"])
def test_downgrade_is_refused_when_data_would_be_lost(url: str, what: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    if what == "c2_line":
        _item(url, "xw-1", extra="catalogue_item_id='extra-mirror-polish'")
    elif what == "charged":
        _item(url, "xw-1", status="approved", charge="collected")
    elif what == "several_proposed":
        _item(url, "xw-1")
        _item(url, "xw-2")
    else:
        _exec(url, "INSERT INTO job_ratings (id, job_id, party, rater_id, stars, created_at) "
                   f"VALUES ('r1', 'job-1', 'customer', 'x', 5, {T})")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0039"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0039"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
