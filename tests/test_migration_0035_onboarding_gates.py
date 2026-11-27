"""T-M2b: migration 0035 on a temporary SQLite file and the disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`) only.

- Upgrade creates `kyc_uploads`, `worker_gate_decisions`, `worker_subscriptions`, `worker_service_pincodes` and the nullable
  `worker_kyc_documents.upload_id`; their constraints hold (gate numbers, outcomes, upload status and proof, one
  subscription per partner, approved pincodes keyed by worker and pincode).
- Downgrade without data removes everything; with any row or a bound document it is refused and changes nothing; offline
  refused."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0034_t_partner_pincodes"
HEAD = "0035_t_onboarding_gates"
REFUSED = (IntegrityError, DBAPIError)
NEW_TABLES = {"kyc_uploads", "worker_gate_decisions", "worker_subscriptions", "worker_service_pincodes"}
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _tables(url: str) -> set[str]:
    return set(inspect(create_engine(url)).get_table_names())


def _application(url: str) -> None:
    _exec(url, "INSERT INTO worker_applications (id, auth_subject, phone, name, service_categories, status, created_at, "
               f"updated_at) VALUES ('wap-1', 'uid-1', '+919000000001', 'A', '[\"cleaning\"]', 'submitted', {T}, {T})")


def _gate(url: str, gate: int = 3, outcome: str = "passed") -> None:
    _exec(url, "INSERT INTO worker_gate_decisions (auth_subject, gate, outcome, decided_by, role, decided_at) "
               f"VALUES ('uid-1', {gate}, '{outcome}', 'stf-1', 'vo', {T})")


def test_upgrade_creates_the_tables_and_the_constraints_hold(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, PREVIOUS)
    assert not NEW_TABLES & _tables(url)
    command.upgrade(config, HEAD)
    assert NEW_TABLES <= _tables(url)
    assert "upload_id" in {c["name"] for c in inspect(create_engine(url)).get_columns("worker_kyc_documents")}
    _gate(url, 1)
    _gate(url, 6, "failed")
    for bad_gate, bad_outcome in ((2, "passed"), (7, "passed"), (3, "maybe")):
        with pytest.raises(REFUSED):
            _gate(url, bad_gate, bad_outcome)
    _application(url)
    upload = ("INSERT INTO kyc_uploads (id, application_id, doc_type, status, declared_content_type, "
              "declared_size_bytes, storage_key, encrypted, created_at, expires_at{extra}) VALUES ('kup-{n}', 'wap-1', "
              f"'aadhaar', '{{status}}', 'application/pdf', {{size}}, 'k', false, {T}, {T}{{values}})")
    _exec(url, upload.format(n=1, status="pending", size=10, extra="", values=""))
    with pytest.raises(REFUSED):  # verified needs the proof (hash, size, retention)
        _exec(url, upload.format(n=2, status="verified", size=10, extra="", values=""))
    with pytest.raises(REFUSED):
        _exec(url, upload.format(n=3, status="bogus", size=10, extra="", values=""))
    with pytest.raises(REFUSED):
        _exec(url, upload.format(n=4, status="pending", size=0, extra="", values=""))
    _exec(url, upload.format(n=5, status="verified", size=10, extra=", sha256, size_bytes, retain_until",
                             values=f", '{'a' * 64}', 10, {T}"))
    sub = ("INSERT INTO worker_subscriptions (id, auth_subject, plan, status, created_at, updated_at) "
           f"VALUES ('{{id}}', 'uid-1', '{{plan}}', '{{status}}', {T}, {T})")
    _exec(url, sub.format(id="s1", plan="solo", status="trial"))
    with pytest.raises(REFUSED):  # one subscription record per partner
        _exec(url, sub.format(id="s2", plan="solo", status="trial"))
    with pytest.raises(REFUSED):
        _exec(url, sub.format(id="s3", plan="gold", status="trial").replace("uid-1", "uid-2"))


def test_downgrade_without_data_removes_everything(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == PREVIOUS
    assert not NEW_TABLES & _tables(url)
    assert "upload_id" not in {c["name"] for c in inspect(create_engine(url)).get_columns("worker_kyc_documents")}
    command.upgrade(config, HEAD)  # re-upgrade
    assert NEW_TABLES <= _tables(url)


def test_downgrade_is_refused_with_any_row_and_changes_nothing(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _gate(url, 3)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0035"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert NEW_TABLES <= _tables(url) and _scalar(url, "SELECT COUNT(*) FROM worker_gate_decisions") == 1


def test_downgrade_is_refused_with_a_bound_document(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _application(url)
    _exec(url, "INSERT INTO worker_kyc_documents (id, application_id, doc_type, declaration, status, created_at, "
               f"updated_at, upload_id) VALUES ('kyc-1', 'wap-1', 'aadhaar', true, 'submitted', {T}, {T}, 'kup-1')")
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0035"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0035"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
