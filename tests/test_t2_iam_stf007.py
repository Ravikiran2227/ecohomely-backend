"""IAM-STF-007 (one staff login, S2; F1 v1.2 §7 Stage 3, contract §16.4; decision T2-90): Instant Ops roles sign in
through the Firebase staff realm (E-26/E-27 unchanged, TOTP); Microsoft Entra stays accepted for Instant Ops only until
the developer switches it off with STAFF_ENTRA_ENABLED=false. No route change.

Firebase tokens are emulator-style (unsigned; the REAL Admin SDK in emulator mode); Entra tokens are signed with the test
key of `tests/production_auth.py`. No network, no credentials; synthetic data only."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

import app.db.models  # noqa: F401
from app.auth.firebase_customer_provider import EMULATOR_HOST_ENV_VAR
from app.auth.firebase_staff import FirebaseAndEntraStaffVerifier, FirebaseStaffVerifier
from app.db.base import Base
from app.db.session import Database, real_sqlite_transactions
from app.main import create_app
from app.staff.models import Department, StaffMember, StaffRole
from app.staff.service import assign_department, grant_role, upsert_staff_member
from tests.conftest import PRODUCTION_SETTINGS, FakeCustomerIdentityProvider, make_settings, production_settings
from tests.evidence_fakes import InMemoryEvidenceStorage
from tests.production_auth import TENANT as ENTRA_TENANT
from tests.production_auth import FakeWorkerIdentityProvider, entra_token
from tests.production_auth import verifier as entra_verifier
from tests.test_m9b_firebase_project import PROD_PROJECT
from tests.test_t2_m5_sos import SOS_SETTINGS
from tests.test_t2_staff_realm import EMULATOR, PROJECT, TENANT, bearer, client_for, staff_token

API = "/api/v1"
ME = f"{API}/staff/me"
SOS_BOARD = f"{API}/operations/sos"
R, D = StaffRole, Department
FIREBASE_PROD = {"staff_auth_provider": "firebase", "staff_firebase_project_id": PROD_PROJECT,
                 "staff_firebase_production_enabled": True, "staff_firebase_check_revoked": True}
NO_ENTRA = {"entra_tenant_id": None, "entra_api_audience": None, "entra_required_scope": None}
ENTRA = {key: PRODUCTION_SETTINGS[key] for key in NO_ENTRA}  # test values (no real tenant)


@pytest.fixture(autouse=True)
def _emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, EMULATOR)


@pytest.fixture
def no_emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR, raising=False)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'iam007.db'}")
    real_sqlite_transactions(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        io = StaffMember(id="stf-io-d4", entra_tenant_id=TENANT, entra_object_id="io-d4", display_name="IO D4", active=True)
        session.add(io)
        session.flush()
        grant_role(session, io, R.IO, "test")
        assign_department(session, io, D.D4, head=False, granted_by="test")
        entra = upsert_staff_member(session, ENTRA_TENANT, "oid-ops", "Entra ops")
        grant_role(session, entra, R.OPERATIONS, "test")
    yield db
    db.dispose()


def firebase_app(database: Database, **settings: object) -> object:
    values: dict[str, object] = {"staff_auth_provider": "firebase", "staff_firebase_project_id": PROJECT,
                                 "firebase_auth_emulator_host": EMULATOR, "staff_department_scoping": "enforced",
                                 **ENTRA, **SOS_SETTINGS, **settings}
    return create_app(make_settings(**values), database=database)


def production_app(database: Database, **settings: object) -> object:
    return create_app(production_settings(**{**FIREBASE_PROD, **settings}), database=database,
                      customer_identity_provider=FakeCustomerIdentityProvider({}),
                      worker_identity_provider=FakeWorkerIdentityProvider({}),
                      evidence_storage=InMemoryEvidenceStorage(is_real=True))


# --- Settings -----------------------------------------------------------------------------------------------------------


def test_entra_stays_accepted_by_default() -> None:
    assert make_settings().staff_entra_enabled is True  # unchanged until the developer switches it off


@pytest.mark.usefixtures("no_emulator")
def test_production_firebase_staff_needs_entra_only_while_entra_is_on() -> None:
    with pytest.raises(ValidationError, match="ENTRA_TENANT_ID.*or STAFF_ENTRA_ENABLED=false"):
        production_settings(**{**FIREBASE_PROD, **NO_ENTRA})
    settings = production_settings(**{**FIREBASE_PROD, **NO_ENTRA, "staff_entra_enabled": False})
    assert (settings.staff_auth_provider, settings.staff_entra_enabled, settings.staff_firebase_check_revoked) == \
        ("firebase", False, True)


@pytest.mark.usefixtures("no_emulator")
def test_switching_entra_off_needs_the_firebase_staff_realm() -> None:
    with pytest.raises(ValidationError, match="STAFF_ENTRA_ENABLED=false needs STAFF_AUTH_PROVIDER=firebase"):
        make_settings(staff_auth_provider="entra", **ENTRA, staff_entra_enabled=False)
    with pytest.raises(ValidationError, match="STAFF_ENTRA_ENABLED=false needs STAFF_AUTH_PROVIDER=firebase"):
        production_settings(staff_entra_enabled=False)


# --- the verifier the app mounts ----------------------------------------------------------------------------------------


@pytest.mark.usefixtures("no_emulator")
def test_production_app_mounts_firebase_only_when_entra_is_switched_off(database: Database) -> None:
    on = production_app(database).state.staff_verifier
    assert isinstance(on, FirebaseAndEntraStaffVerifier) and on.entra_limited_to_instant_ops
    off = production_app(database, staff_entra_enabled=False).state.staff_verifier  # Entra values still set: ignored
    assert isinstance(off, FirebaseStaffVerifier) and not getattr(off, "entra_limited_to_instant_ops", False)
    assert off.checks_revocation and off.requires_second_factor and off.totp_fallback is None
    off_unset = production_app(database, staff_entra_enabled=False, **NO_ENTRA).state.staff_verifier
    assert isinstance(off_unset, FirebaseStaffVerifier)


def test_development_app_follows_the_switch(database: Database) -> None:
    assert isinstance(firebase_app(database).state.staff_verifier, FirebaseAndEntraStaffVerifier)
    assert isinstance(firebase_app(database, staff_entra_enabled=False).state.staff_verifier, FirebaseStaffVerifier)


# --- sign-in -----------------------------------------------------------------------------------------------------------


def test_instant_ops_signs_in_through_the_firebase_staff_realm_with_totp(database: Database) -> None:
    with client_for(firebase_app(database, staff_entra_enabled=False)) as api:
        me = api.get(ME, headers=bearer(staff_token("io-d4")))
        assert me.status_code == 200, me.text
        assert me.json()["roles"] == ["io"]
        board = api.get(SOS_BOARD, headers=bearer(staff_token("io-d4")))
        assert board.status_code == 200, board.text  # an Instant Ops screen, same route as before
        assert api.get(ME, headers=bearer(staff_token("io-d4", second_factor=None))).status_code == 401  # TOTP stays


def test_an_entra_token_is_refused_once_entra_is_switched_off(database: Database) -> None:
    with client_for(firebase_app(database, staff_entra_enabled=False)) as api:
        response = api.get(ME, headers=bearer(entra_token("oid-ops")))
        assert response.status_code == 401
        assert api.get(SOS_BOARD, headers=bearer(entra_token("oid-ops"))).status_code == 401
    # While Entra is on, the same Entra member still signs in (Instant Ops grants only): the S2 transition period.
    composite = FirebaseAndEntraStaffVerifier(FirebaseStaffVerifier(PROJECT, allow_emulator=True), entra_verifier())
    application = create_app(make_settings(staff_auth_provider="firebase", staff_firebase_project_id=PROJECT,
                                           firebase_auth_emulator_host=EMULATOR, staff_department_scoping="enforced"),
                             database=database, staff_verifier=composite)
    with client_for(application) as api:
        response = api.get(ME, headers=bearer(entra_token("oid-ops")))
        assert response.status_code == 200, response.text
        assert response.json()["roles"] == ["operations"]
