"""M10/R2: certificate trust regression tests (certifi + OS trust store).

The backend trusts two certificate stores (docs/m10_r2_certifi_remediation.md):

- certifi's bundle: `requests` (Firebase certificate fetch through google-auth
  and CacheControl, Azure SDK through azure-core, msal) and `httpx`;
- the OS trust store (Python's default SSL context): stdlib `urllib`, i.e.
  the Entra JWKS fetch (`PyJWKClient`, `app/auth/entra.py`) and the evidence
  ops probe (`app/evidence/ops.py`).

Neither may contain the compromised "emSign ECC Root CA - G3"
(GHSA-6q48-6c7w-9gw2 / PYSEC-2026-4320; Debian DSA-6572-1), and the roots our
Google, Microsoft and Azure endpoints chain to must remain.

Verification behaviour is exercised against a TLS server on 127.0.0.1 with
certificates generated here (a throwaway test CA): nothing leaves the machine.
"""

import datetime as dt
import http.server
import ipaddress
import json
import os
import ssl
import threading
import urllib.error
import urllib.request
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import certifi
import httpx
import jwt
import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from jwt import PyJWKClient
from jwt.algorithms import RSAAlgorithm
from jwt.exceptions import PyJWKClientConnectionError

from app.auth.entra import StaffAuthUnavailable, _jwks_key_resolver
from app.evidence import ops

REPO = Path(__file__).resolve().parents[1]

# SHA-256 of the DER certificate "CN=emSign ECC Root CA - G3, O=eMudhra Technologies Limited".
EMSIGN_ECC_ROOT_G3 = "86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b"
MIN_CERTIFI = (2026, 10, 23)

# Roots the backend's real endpoints chain to: Google (Firebase certificates,
# google-auth), Microsoft Entra ID (JWKS, tokens), Azure Storage.
REQUIRED_ROOTS = (
    "GTS Root R1",
    "GTS Root R4",
    "DigiCert Global Root G2",
    "DigiCert Global Root G3",
    "Microsoft RSA Root Certificate Authority 2017",
    "Microsoft ECC Root Certificate Authority 2017",
)

CA_OVERRIDE_VARIABLES = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR")
PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")


# --- trust store inspection ---------------------------------------------------------


def _certificates(pem: bytes) -> list[x509.Certificate]:
    with warnings.catch_warnings():  # one bundled root has a non-positive serial number
        warnings.simplefilter("ignore")
        return x509.load_pem_x509_certificates(pem)


def _fingerprints(certs: list[x509.Certificate]) -> set[str]:
    return {c.fingerprint(hashes.SHA256()).hex() for c in certs}


def _common_names(certs: list[x509.Certificate]) -> set[str]:
    names = set()
    for cert in certs:
        attributes = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if attributes:
            names.add(str(attributes[0].value))
    return names


def _context_fingerprints(context: ssl.SSLContext) -> set[str]:
    with warnings.catch_warnings():  # as in _certificates
        warnings.simplefilter("ignore")
        return {x509.load_der_x509_certificate(der).fingerprint(hashes.SHA256()).hex()
                for der in context.get_ca_certs(binary_form=True)}


def _os_bundle_file() -> Path | None:
    """The OS trust store as one PEM file (Linux/Debian: /usr/lib/ssl/cert.pem)."""
    paths = ssl.get_default_verify_paths()
    for candidate in (paths.cafile, paths.openssl_cafile):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


@pytest.fixture
def no_ca_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*CA_OVERRIDE_VARIABLES, *PROXY_VARIABLES):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def _pinned(package: str) -> str:
    for line in (REPO / "constraints.txt").read_text(encoding="utf-8").splitlines():
        name, _, version = line.strip().partition("==")
        if name.lower() == package:
            return version
    raise AssertionError(f"{package} is not pinned in constraints.txt")


def test_certifi_is_the_pinned_patched_version() -> None:
    assert certifi.__version__ == _pinned("certifi")
    assert tuple(int(part) for part in certifi.__version__.split(".")) >= MIN_CERTIFI


def test_requirements_forbid_the_vulnerable_bundle() -> None:
    lines = [line.strip() for line in (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()]
    assert "certifi>=2026.10.23,<2027" in lines


def test_certifi_bundle_excludes_the_compromised_emsign_root() -> None:
    certs = _certificates(Path(certifi.where()).read_bytes())
    assert EMSIGN_ECC_ROOT_G3 not in _fingerprints(certs)
    assert "emSign ECC Root CA - G3" not in _common_names(certs)


def test_certifi_bundle_keeps_the_roots_our_endpoints_need() -> None:
    names = _common_names(_certificates(Path(certifi.where()).read_bytes()))
    assert set(REQUIRED_ROOTS) <= names


def test_os_trust_store_excludes_the_compromised_emsign_root(no_ca_overrides: None) -> None:
    """What urllib / PyJWKClient trust in THIS environment: Python's default
    SSL context, plus the store file itself where the OS has one (Linux)."""
    assert EMSIGN_ECC_ROOT_G3 not in _context_fingerprints(ssl.create_default_context())
    bundle = _os_bundle_file()
    if bundle is not None:
        assert EMSIGN_ECC_ROOT_G3 not in _fingerprints(_certificates(bundle.read_bytes()))


def test_os_trust_store_keeps_the_roots_our_endpoints_need() -> None:
    bundle = _os_bundle_file()
    if bundle is None:
        pytest.skip("no OS PEM trust store file here (Windows loads roots from its own store on demand)")
    assert set(REQUIRED_ROOTS) <= _common_names(_certificates(bundle.read_bytes()))


def test_the_image_installs_the_fixed_debian_trust_store() -> None:
    # M10/R5: the re-pinned base ships the fixed ca-certificates, so the R2
    # `--only-upgrade` step became a build-time guard: the build fails unless the
    # fixed version is installed and the emSign ECC Root CA - G3 is absent.
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "test \"$(dpkg-query -W -f='${Version}' ca-certificates)\" = \"20250419+deb13u1\"" in dockerfile
    assert "test ! -e /usr/share/ca-certificates/mozilla/emSign_ECC_Root_CA_-_G3.crt" in dockerfile
    assert "test ! -e /etc/ssl/certs/emSign_ECC_Root_CA_-_G3.pem" in dockerfile
    for variable in CA_OVERRIDE_VARIABLES:  # the image must not redirect either trust store
        assert variable not in dockerfile


# --- which client uses which store -------------------------------------------------------


def test_requests_uses_the_certifi_bundle(no_ca_overrides: None) -> None:
    assert requests.utils.DEFAULT_CA_BUNDLE_PATH == certifi.where()
    settings = requests.Session().merge_environment_settings("https://127.0.0.1/", {}, None, None, None)
    assert settings["verify"] is True  # → DEFAULT_CA_BUNDLE_PATH, not an environment override


def test_httpx_uses_the_certifi_bundle(no_ca_overrides: None) -> None:
    certifi_roots = _fingerprints(_certificates(Path(certifi.where()).read_bytes()))
    assert _context_fingerprints(httpx.create_ssl_context()) == certifi_roots


def test_urllib_uses_the_os_trust_store(no_ca_overrides: None) -> None:
    default = _context_fingerprints(ssl.create_default_context())
    assert default, "the default SSL context loaded no roots"
    bundle = _os_bundle_file()
    if bundle is not None:
        assert default == _fingerprints(_certificates(bundle.read_bytes()))


def test_the_entra_jwks_client_keeps_the_default_os_trust_store() -> None:
    """Architecture guard: the app builds PyJWKClient without its own SSL
    context, so it trusts exactly the OS store checked above."""
    source = (REPO / "app" / "auth" / "entra.py").read_text(encoding="utf-8")
    assert "PyJWKClient(jwks_uri, cache_keys=True, lifespan=3600, timeout=10)" in source
    assert PyJWKClient("https://127.0.0.1/keys").ssl_context is None


@pytest.mark.parametrize("pattern", [
    "verify=False", "CERT_NONE", "_create_unverified_context", "check_hostname = False",
    "check_hostname=False", "connection_verify=False", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE",
    "ssl_context=",
])
def test_application_code_never_weakens_or_redirects_tls_trust(pattern: str) -> None:
    offenders = [str(path.relative_to(REPO)) for path in (REPO / "app").rglob("*.py")
                 if pattern in path.read_text(encoding="utf-8")]
    assert offenders == []


# --- verification behaviour against a local TLS server -------------------------------------


@dataclass(frozen=True)
class Pki:
    ca_file: Path
    other_ca_file: Path
    valid: tuple[Path, Path]
    expired: tuple[Path, Path]
    wrong_host: tuple[Path, Path]


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _write_key(path: Path, key: ec.EllipticCurvePrivateKey) -> Path:
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    return path


def _write_cert(path: Path, cert: x509.Certificate) -> Path:
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path


def _ca(common_name: str, now: dt.datetime) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder().subject_name(_name(common_name)).issuer_name(_name(common_name))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                         content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False,
                                         encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert


def _leaf(ca_key: ec.EllipticCurvePrivateKey, ca_cert: x509.Certificate, names: list[x509.GeneralName],
          not_before: dt.datetime, not_after: dt.datetime) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder().subject_name(_name("ecohomely tls test server")).issuer_name(ca_cert.subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(not_before).not_valid_after(not_after)
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    return key, cert


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Pki:
    """A throwaway test CA (never installed anywhere) and three server certificates."""
    directory = tmp_path_factory.mktemp("tls")
    now = dt.datetime.now(dt.UTC)
    ca_key, ca_cert = _ca("ecohomely throwaway test CA", now)
    _, other_ca = _ca("ecohomely unrelated test CA", now)
    local = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]

    def issue(stem: str, names: list[x509.GeneralName], start: dt.datetime, end: dt.datetime) -> tuple[Path, Path]:
        key, cert = _leaf(ca_key, ca_cert, names, start, end)
        return _write_cert(directory / f"{stem}.pem", cert), _write_key(directory / f"{stem}.key", key)

    return Pki(
        ca_file=_write_cert(directory / "ca.pem", ca_cert),
        other_ca_file=_write_cert(directory / "other-ca.pem", other_ca),
        valid=issue("valid", local, now - dt.timedelta(hours=1), now + dt.timedelta(hours=1)),
        expired=issue("expired", local, now - dt.timedelta(days=3), now - dt.timedelta(days=1)),
        wrong_host=issue("wrong-host", [x509.DNSName("wrong-host.invalid")],
                         now - dt.timedelta(hours=1), now + dt.timedelta(hours=1)),
    )


SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
JWKS = {"keys": [{**json.loads(RSAAlgorithm.to_jwk(SIGNING_KEY.public_key())), "kid": "tls-test", "use": "sig",
                  "alg": "RS256"}]}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        body = json.dumps(JWKS).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture
def serve(pki: Pki) -> Iterator[object]:
    """serve("valid" | "expired" | "wrong_host") → https://127.0.0.1:<port>/keys"""
    servers: list[http.server.ThreadingHTTPServer] = []

    def start(kind: str) -> str:
        cert, key = getattr(pki, kind)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.handle_error = lambda *_: None  # type: ignore[method-assign] - refused handshakes are expected
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"https://127.0.0.1:{server.server_address[1]}/keys"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _context(ca_file: Path) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=str(ca_file))


def _requests(url: str, ca: Path | None) -> int:
    return requests.get(url, timeout=5, **({"verify": str(ca)} if ca else {})).status_code


def _httpx(url: str, ca: Path | None) -> int:
    with httpx.Client(timeout=5, **({"verify": _context(ca)} if ca else {})) as client:
        return client.get(url).status_code


def _urllib(url: str, ca: Path | None) -> int:
    with urllib.request.urlopen(url, timeout=5, **({"context": _context(ca)} if ca else {})) as response:  # noqa: S310
        return int(response.status)


def _pyjwk(url: str, ca: Path | None) -> int:
    client = PyJWKClient(url, timeout=5, **({"ssl_context": _context(ca)} if ca else {}))
    return 200 if [k.key_id for k in client.get_signing_keys()] == ["tls-test"] else 500


CLIENTS = {"requests": _requests, "httpx": _httpx, "urllib": _urllib, "PyJWKClient": _pyjwk}
VERIFY_ERRORS = (requests.exceptions.SSLError, httpx.ConnectError, urllib.error.URLError, ssl.SSLError,
                 PyJWKClientConnectionError)


@pytest.mark.parametrize("client", CLIENTS)
def test_a_valid_certificate_is_accepted_when_its_ca_is_supplied_explicitly(
        client: str, pki: Pki, serve, no_ca_overrides: None) -> None:  # type: ignore[no-untyped-def]
    assert CLIENTS[client](serve("valid"), pki.ca_file) == 200


@pytest.mark.parametrize("client", CLIENTS)
def test_the_default_trust_stores_reject_an_unknown_ca(client: str, serve,  # type: ignore[no-untyped-def]
                                                       no_ca_overrides: None) -> None:
    with pytest.raises(VERIFY_ERRORS):
        CLIENTS[client](serve("valid"), None)


@pytest.mark.parametrize("client", CLIENTS)
def test_a_certificate_from_a_different_ca_is_rejected(client: str, pki: Pki, serve,  # type: ignore[no-untyped-def]
                                                       no_ca_overrides: None) -> None:
    with pytest.raises(VERIFY_ERRORS):
        CLIENTS[client](serve("valid"), pki.other_ca_file)


@pytest.mark.parametrize("client", CLIENTS)
def test_an_expired_certificate_is_rejected(client: str, pki: Pki, serve,  # type: ignore[no-untyped-def]
                                            no_ca_overrides: None) -> None:
    with pytest.raises(VERIFY_ERRORS):
        CLIENTS[client](serve("expired"), pki.ca_file)


@pytest.mark.parametrize("client", CLIENTS)
def test_a_wrong_hostname_certificate_is_rejected(client: str, pki: Pki, serve,  # type: ignore[no-untyped-def]
                                                  no_ca_overrides: None) -> None:
    with pytest.raises(VERIFY_ERRORS):
        CLIENTS[client](serve("wrong_host"), pki.ca_file)


def test_the_entra_key_resolver_refuses_an_untrusted_jwks_server(serve,  # type: ignore[no-untyped-def]
                                                                 no_ca_overrides: None) -> None:
    """The app's own Entra path (default OS store) treats an untrusted server
    as 'keys unavailable' (503), never as a source of signing keys."""
    resolve = _jwks_key_resolver(serve("valid"))
    token = jwt.encode({"sub": "x"}, SIGNING_KEY, algorithm="RS256", headers={"kid": "tls-test"})
    with pytest.raises(StaffAuthUnavailable):
        resolve(token)


def test_the_evidence_ops_probe_refuses_an_untrusted_server(serve, no_ca_overrides: None) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(urllib.error.URLError):
        ops._http("GET", serve("valid"))


def test_no_ca_override_is_set_in_this_process() -> None:
    """Informational guard for CI/containers: a CA override variable would
    silently replace one of the two trust stores."""
    assert [name for name in CA_OVERRIDE_VARIABLES if os.environ.get(name)] == []
