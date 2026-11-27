"""Instant Cycle 3: migration 0025 on a temporary SQLite file and the
disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only.

- Upgrade adds the nine Cycle 3 tables and changes no existing row.
- Constraints hold: one active OTP per job+purpose, one proposed extra-work
  item per job, consistent extra-work amounts, last-4-only KYC numbers, one
  open application per sign-in, approval records its worker.
- The three audit tables are append-only.
- Downgrade without Cycle 3 data drops exactly the new tables (0024 intact);
  with any row it is refused and changes nothing; re-upgrade works."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, _seed_job, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0024_instant_batch_a"
HEAD = "0025_instant_cycle3"
REFUSED = (IntegrityError, DBAPIError)
TABLES = {"job_otps", "device_tokens", "notifications", "extra_work_items", "extra_work_events", "dispatch_attempts",
          "worker_applications", "worker_kyc_documents", "worker_application_events"}
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _otp(url: str, otp_id: str, status: str = "active", purpose: str = "start") -> None:
    _exec(url, "INSERT INTO job_otps (id, job_id, purpose, status, code_hash, attempts, issued_by_customer_id, "
               f"expires_at, created_at, updated_at) VALUES ('{otp_id}', 'job-1', '{purpose}', '{status}', 'h', 0, "
               f"'cust-1', {T}, {T}, {T})")


def _item(url: str, item_id: str, status: str = "proposed", key: str = "k1", total: int = 118) -> None:
    decided = T if status in ("approved", "declined") else "NULL"
    _exec(url, "INSERT INTO extra_work_items (id, job_id, worker_id, status, title, description, amount_minor, "
               "gst_rate_bps, gst_minor, total_minor, currency, charge_status, idempotency_key, request_fingerprint, "
               f"decided_at, created_at, updated_at) VALUES ('{item_id}', 'job-1', 'w-1', '{status}', 't', 'd', 100, "
               f"1800, 18, {total}, 'INR', 'not_collected', '{key}', 'f', {decided}, {T}, {T})")


def _application(url: str, app_id: str, subject: str = "uid-1", status: str = "submitted") -> None:
    _exec(url, "INSERT INTO worker_applications (id, auth_subject, phone, name, service_categories, status, "
               f"created_at, updated_at) VALUES ('{app_id}', '{subject}', '+919000000001', 'N', '[\"cleaning\"]', "
               f"'{status}', {T}, {T})")


def test_upgrade_adds_only_the_cycle3_tables_and_downgrade_removes_them(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    _seed_job(create_engine(url))
    before = _tables(url)
    command.upgrade(config, HEAD)
    assert _tables(url) - before == TABLES
    assert _scalar(url, "SELECT COUNT(*) FROM jobs WHERE id = 'job-1'") == 1
    command.downgrade(config, PREVIOUS)
    assert _tables(url) == before and _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    command.upgrade(config, HEAD)  # re-upgrade
    assert TABLES <= _tables(url) and _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_downgrade_is_refused_with_cycle3_data_and_changes_nothing(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _seed_job(create_engine(url))
    _otp(url, "otp-1")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0025: 1 row"):
        command.downgrade(config, PREVIOUS)
    assert TABLES <= _tables(url) and _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert _scalar(url, "SELECT COUNT(*) FROM job_otps") == 1


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0025"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)


def test_constraints(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _seed_job(create_engine(url))
    _otp(url, "otp-1")
    with pytest.raises(REFUSED):
        _otp(url, "otp-2")  # a second active start code
    _otp(url, "otp-3", status="superseded")  # history is fine
    _otp(url, "otp-4", purpose="completion")
    with pytest.raises(REFUSED):
        _otp(url, "otp-5", status="verified")  # verified without verified_at / verifier
    _item(url, "xw-1")
    with pytest.raises(REFUSED):
        _item(url, "xw-2", key="k2")  # a second proposed item on the job
    with pytest.raises(REFUSED):
        _item(url, "xw-3", status="withdrawn", key="k3", total=999)  # total != amount + gst
    _item(url, "xw-4", status="declined", key="k4")
    _application(url, "wap-1")
    with pytest.raises(REFUSED):
        _application(url, "wap-2")  # a second open application for the same sign-in
    with pytest.raises(REFUSED):
        _application(url, "wap-4", subject="uid-3", status="approved")  # approved without a worker
    with pytest.raises(REFUSED):
        _exec(url, "INSERT INTO worker_kyc_documents (id, application_id, doc_type, number_last4, declaration, "
                   f"status, created_at, updated_at) VALUES ('k-1', 'wap-1', 'aadhaar', '123456', true, 'submitted', "
                   f"{T}, {T})")
    with pytest.raises(REFUSED):
        _exec(url, "INSERT INTO dispatch_attempts (run_id, job_id, outcome, created_at) "
                   f"VALUES ('r', 'job-1', 'offered', {T})")  # an offer without worker and offer ids


def test_audit_tables_are_append_only(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _seed_job(create_engine(url))
    _item(url, "xw-1")
    _application(url, "wap-1")
    _exec(url, f"INSERT INTO extra_work_events (item_id, event_type, actor_type, actor_id, created_at) "
               f"VALUES ('xw-1', 'proposed', 'worker', 'w-1', {T})")
    _exec(url, f"INSERT INTO dispatch_attempts (run_id, job_id, outcome, reason, created_at) "
               f"VALUES ('r', 'job-1', 'no_candidate', 'no_candidate_available', {T})")
    _exec(url, f"INSERT INTO worker_application_events (application_id, event_type, actor_type, actor_id, created_at) "
               f"VALUES ('wap-1', 'submitted', 'applicant', 'uid-1', {T})")
    for table in ("extra_work_events", "dispatch_attempts", "worker_application_events"):
        with pytest.raises(REFUSED):
            _exec(url, f"DELETE FROM {table}")
        with pytest.raises(REFUSED):
            _exec(url, f"UPDATE {table} SET created_at = {T}")
        assert _scalar(url, f"SELECT COUNT(*) FROM {table}") == 1
