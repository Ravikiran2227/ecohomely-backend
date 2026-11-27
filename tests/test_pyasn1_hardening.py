"""M10/R3: pyasn1 0.6.5 hardening and the reachability guard.

pyasn1 is installed only as google-auth -> pyasn1-modules -> pyasn1. Its one
importer, google.auth.crypt._python_rsa, is used only for key objects of the
pure-Python ``rsa`` package, which is not installed: Firebase token
verification parses Google's certificates with ``cryptography``. The four
decoder advisories fixed in 0.6.5 (CVE-2026-119194..119197) are therefore not
reachable today; these tests keep the patched version in place and fail if
that reachability ever changes.

Every input is synthetic, built here, and bounded (at most about 8.3 MB). The
performance tests use fixed sizes measured during M10/R3 on a Windows
workstation and in the Linux image: pyasn1 0.6.4 needs 3.8-11 s for each,
0.6.5 at most about 0.3 s; the 2 s budget sits between.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from pyasn1 import error
from pyasn1.codec.ber import decoder as ber_decoder
from pyasn1.codec.der import decoder as der_decoder
from pyasn1.codec.der import encoder as der_encoder
from pyasn1.type import char, namedtype, univ

REPO = Path(__file__).resolve().parents[1]
MIN_PYASN1 = (0, 6, 5)
PERF_BUDGET_SECONDS = 2.0


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


def _pin(name: str) -> str:
    for line in (REPO / "constraints.txt").read_text(encoding="utf-8").splitlines():
        package, _, version = line.partition("==")
        if package.strip().lower().replace("_", "-") == name:
            return version.strip()
    raise AssertionError(f"{name} is not pinned in constraints.txt")


def _length(size: int) -> bytes:
    if size < 0x80:
        return bytes([size])
    raw = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _length(len(body)) + body


def _within_budget(decode: Callable[[], object]) -> float:
    """Seconds for one decode; a second attempt absorbs a noisy machine."""
    best = float("inf")
    for _ in range(2):
        started = time.perf_counter()
        decode()
        best = min(best, time.perf_counter() - started)
        if best < PERF_BUDGET_SECONDS:
            break
    return best


# --- the patched version ------------------------------------------------------------------------


def test_installed_pyasn1_is_the_pinned_patched_version() -> None:
    installed = importlib.metadata.version("pyasn1")
    assert installed == _pin("pyasn1")
    assert _version_tuple(installed) >= MIN_PYASN1
    import pyasn1

    assert pyasn1.__version__ == installed


def test_requirements_keep_the_patched_floor() -> None:
    lines = [line.strip() for line in (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()]
    assert "pyasn1>=0.6.5,<0.7" in lines


def test_pyasn1_modules_is_unchanged_and_accepts_the_patched_version() -> None:
    assert importlib.metadata.version("pyasn1-modules") == _pin("pyasn1-modules") == "0.4.2"
    requires = importlib.metadata.requires("pyasn1-modules") or []
    assert any(r.replace(" ", "").startswith("pyasn1<0.7.0,>=0.6.1") for r in requires), requires


# --- CVE-2026-119194 / GHSA-fm9c-5rcf-2q5p: schemaless container tag classification -------------
# The quadratic case needs tag ids crafted so that their TagSet hashes collide;
# simple distinct ids do not reproduce it on 0.6.4 (decoding stays linear), so
# no timing test is possible without building a collision generator. The
# patched version floor above is the control; this test pins the fix's
# behavioural promise: every component is still decoded, in order.


def test_schemaless_container_with_many_distinct_tags_keeps_every_component_in_order() -> None:
    def tag_id(number: int) -> bytes:
        out = [number & 0x7F]
        number >>= 7
        while number:
            out.insert(0, 0x80 | (number & 0x7F))
            number >>= 7
        return bytes(out)

    count = 300
    body = b"".join(
        bytes([0xBF]) + tag_id(31 + i) + _length(3) + _tlv(0x02, bytes([i % 128])) for i in range(count)
    )
    decoded, rest = ber_decoder.decode(_tlv(0x30, body))
    assert rest == b""
    assert len(decoded) == count
    # without a schema an explicit context tag yields its inner INTEGER
    assert [int(decoded[i]) for i in range(count)] == [i % 128 for i in range(count)]


# --- CVE-2026-119195 / GHSA-9m75-vc3g-4x39: constructed strings and indefinite-length ANY --------


def test_constructed_octet_string_fragments_are_assembled() -> None:
    data = _tlv(0x24, _tlv(0x04, b"ab") + _tlv(0x04, b"") + _tlv(0x04, b"cd"))
    decoded, rest = ber_decoder.decode(data)
    assert (bytes(decoded), rest) == (b"abcd", b"")


def test_constructed_octet_string_is_accepted_by_der_only_with_a_schema() -> None:
    data = _tlv(0x24, _tlv(0x04, b"ab") + _tlv(0x04, b"cd"))
    decoded, _ = der_decoder.decode(data, asn1Spec=univ.OctetString())
    assert bytes(decoded) == b"abcd"


def test_constructed_character_string_fragments_are_assembled() -> None:
    data = _tlv(0x2C, _tlv(0x0C, "hé".encode()) + _tlv(0x0C, b"llo"))
    decoded, _ = ber_decoder.decode(data)
    assert isinstance(decoded, char.UTF8String)
    assert str(decoded) == "héllo"


def test_indefinite_length_any_keeps_the_complete_encoding() -> None:
    inner = _tlv(0x04, b"xy") + _tlv(0x02, b"\x05")
    data = b"\x30\x80" + inner + b"\x00\x00"
    decoded, rest = ber_decoder.decode(data, asn1Spec=univ.Any())
    assert (bytes(decoded), rest) == (data[:-2], b"")


# 8000 fragments of 1 KiB: 0.6.4 copies the growing value per fragment (about
# 33 GB moved in total, 3.8-4.2 s in the Linux image); 0.6.5 joins once (0.1 s).
_STRING_CASES: dict[str, tuple[Callable[[], bytes], Callable[[bytes], object]]] = {
    "octet string, 8000 x 1 KiB": (lambda: _tlv(0x24, _tlv(0x04, b"A" * 1024) * 8000), ber_decoder.decode),
    "utf8 string, 8000 x 1 KiB": (lambda: _tlv(0x2C, _tlv(0x0C, b"a" * 1024) * 8000), ber_decoder.decode),
    "indefinite ANY, 8000 x 1 KiB": (
        lambda: b"\x30\x80" + _tlv(0x04, b"A" * 1024) * 8000 + b"\x00\x00",
        lambda d: ber_decoder.decode(d, asn1Spec=univ.Any()),
    ),
}


@pytest.mark.parametrize("label", list(_STRING_CASES))
def test_many_string_fragments_decode_in_linear_time(label: str) -> None:
    build, decode = _STRING_CASES[label]
    data = build()
    assert len(data) < 8_300_000
    elapsed = _within_budget(lambda: decode(data))
    assert elapsed < PERF_BUDGET_SECONDS, f"{label}: {elapsed:.2f}s (0.6.4: 3.8-4.2 s in the Linux image)"


# --- CVE-2026-119196 / GHSA-2qm8-x737-gmw5: constructed BIT STRING ------------------------------


def test_constructed_bit_string_fragments_are_assembled() -> None:
    aligned = _tlv(0x23, _tlv(0x03, b"\x00\xf0") + _tlv(0x03, b"\x00\x0f"))
    assert str(ber_decoder.decode(aligned)[0]) == "1111000000001111"
    # unaligned: 4 used bits (1010) followed by 4 used bits (1011)
    unaligned = _tlv(0x23, _tlv(0x03, b"\x04\xa0") + _tlv(0x03, b"\x04\xb0"))
    assert str(ber_decoder.decode(unaligned)[0]) == "10101011"


def test_constructed_bit_string_is_accepted_by_der_only_with_a_schema() -> None:
    data = _tlv(0x23, _tlv(0x03, b"\x00\xf0") + _tlv(0x03, b"\x04\xa0"))
    with pytest.raises(error.PyAsn1Error):
        der_decoder.decode(data)
    assert str(der_decoder.decode(data, asn1Spec=univ.BitString())[0]) == "111100001010"


def test_many_bit_string_fragments_decode_in_linear_time() -> None:
    data = _tlv(0x23, _tlv(0x03, b"\x00" + b"\xff" * 16) * 32000)
    elapsed = _within_budget(lambda: ber_decoder.decode(data))
    assert elapsed < PERF_BUDGET_SECONDS, f"{elapsed:.2f}s (0.6.4: 5.1-11.3 s)"


# --- CVE-2026-119197 / GHSA-mm57-4v3p-rchx: binary REAL mantissa --------------------------------


def test_binary_real_values_decode_exactly() -> None:
    for value in (0.5, 1.0, -2.75, 1024.0, 0.15625):  # exactly representable binary fractions
        decoded, _ = der_decoder.decode(der_encoder.encode(univ.Real(value)))
        assert float(decoded) == value
    big = _tlv(0x09, b"\x80\x00" + b"\x01" * 5)  # mantissa 0x0101010101, exponent 0
    assert int(float(der_decoder.decode(big)[0])) == 0x0101010101


def test_large_binary_real_mantissa_decodes_in_linear_time() -> None:
    data = _tlv(0x09, b"\x80\x00" + b"\x01" * 200_000)
    elapsed = _within_budget(lambda: der_decoder.decode(data))
    assert elapsed < PERF_BUDGET_SECONDS, f"{elapsed:.2f}s (0.6.4: 8.3-10.7 s)"


# --- DER correctness and round trips ------------------------------------------------------------


class _Record(univ.Sequence):
    componentType = namedtype.NamedTypes(
        namedtype.NamedType("id", univ.Integer()),
        namedtype.NamedType("name", char.UTF8String()),
        namedtype.NamedType("blob", univ.OctetString()),
        namedtype.NamedType("flags", univ.BitString()),
        namedtype.NamedType("ratio", univ.Real()),
        namedtype.NamedType("oid", univ.ObjectIdentifier()),
    )


def test_der_round_trip_of_a_structured_value() -> None:
    record = _Record()
    record["id"] = 42
    record["name"] = "ECOHOMELY é"
    record["blob"] = bytes(range(256)) * 4
    record["flags"] = univ.BitString("101100111")
    record["ratio"] = 0.25
    record["oid"] = (1, 2, 840, 113549, 1, 1, 11)
    encoded = der_encoder.encode(record)
    decoded, rest = der_decoder.decode(encoded, asn1Spec=_Record())
    assert rest == b""
    assert decoded == record
    assert der_encoder.encode(decoded) == encoded


# --- nested constructed strings -----------------------------------------------------------------


def test_nested_constructed_octet_string_yields_the_logical_value() -> None:
    # 0.6.4 returned the inner fragments' raw headers (b"ab\x04\x02cd\x04\x02efgh").
    data = _tlv(0x24, _tlv(0x04, b"ab") + _tlv(0x24, _tlv(0x04, b"cd") + _tlv(0x04, b"ef")) + _tlv(0x04, b"gh"))
    assert bytes(ber_decoder.decode(data)[0]) == b"abcdefgh"


# --- malformed, truncated and overflowing input -------------------------------------------------


@pytest.mark.parametrize(
    ("label", "data"),
    [
        ("truncated value", b"\x04\x05ab"),
        ("truncated constructed value", _tlv(0x24, _tlv(0x04, b"ab"))[:-1]),
        ("length beyond the input", b"\x04\x84\xff\xff\xff\xff"),
        ("length field too long", b"\x04\x89" + b"\xff" * 9),
        ("bit string trailing bits > 7", _tlv(0x03, b"\x08\x00")),
        ("fragment trailing bits > 7", _tlv(0x23, _tlv(0x03, b"\x09\xff"))),
        # 0.6.4 raised a bare ValueError here instead of a decoding error
        ("empty fragment declaring trailing bits", _tlv(0x23, _tlv(0x03, b"\x03"))),
        ("real exponent out of range", _tlv(0x09, b"\x83\x00\xff\xff\x01")),
        ("indefinite length without end-of-contents", b"\x24\x80" + _tlv(0x04, b"ab")),
    ],
)
def test_malformed_input_raises_a_decoding_error(label: str, data: bytes) -> None:
    with pytest.raises(error.PyAsn1Error):
        ber_decoder.decode(data)


# --- reachability guard: Firebase verification never loads pyasn1 -------------------------------

_GUARD = textwrap.dedent(
    """
    import datetime, json, sys, time
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    import google.oauth2.id_token
    from google.auth import crypt, jwt
    from google.auth.crypt import rsa as google_rsa

    from app.auth.firebase_customer_provider import FirebaseCustomerIdentityProvider

    PROJECT, KID, UID = "ecohomely-r3-guard", "guard-key", "firebase-uid-r3"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "securetoken.test.invalid")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    # Google serves X.509 certificates: exactly what _python_rsa would parse with pyasn1.
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM).decode()
    google.oauth2.id_token._fetch_certs = lambda _request, _url: {KID: cert_pem}

    private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()).decode()
    t = int(time.time())
    claims = {"iss": f"https://securetoken.google.com/{PROJECT}", "aud": PROJECT, "auth_time": t - 60,
              "user_id": UID, "sub": UID, "iat": t - 60, "exp": t + 3600, "phone_number": "+919876501234",
              "firebase": {"identities": {"phone": ["+919876501234"]}, "sign_in_provider": "phone"}}
    token = jwt.encode(crypt.RSASigner.from_string(private_pem, key_id=KID), claims).decode()

    identity = FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False).verify(token)
    verifier = google_rsa.RSAVerifier.from_string(cert_pem)

    def asn1_modules():
        return sorted(m for m in sys.modules if m.split(".")[0] in ("pyasn1", "pyasn1_modules", "rsa")
                      or m.endswith("_python_rsa"))

    after_verification = asn1_modules()

    # Every application module (Entra, Azure, evidence, ...), as the server would load them.
    import importlib, pkgutil, app
    for module in pkgutil.walk_packages(app.__path__, "app."):
        importlib.import_module(module.name)
    after_application = asn1_modules()

    try:
        import google.auth.crypt._python_rsa  # noqa: F401
        python_rsa = "importable"
    except ImportError as exc:
        python_rsa = f"ImportError: {exc}"

    print(json.dumps({"subject": identity.subject, "verifier": type(verifier._impl).__module__,
                      "after_verification": after_verification, "after_application": after_application,
                      "python_rsa": python_rsa}))
    """
)


@pytest.fixture(scope="module")
def guard_result() -> dict:
    env = {k: v for k, v in os.environ.items() if k != "FIREBASE_AUTH_EMULATOR_HOST"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    completed = subprocess.run([sys.executable, "-c", _GUARD], cwd=REPO, env=env, capture_output=True,
                               text=True, timeout=120)
    assert completed.returncode == 0, completed.stderr[-2000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_rsa_package_is_absent() -> None:
    with pytest.raises(importlib.metadata.PackageNotFoundError):
        importlib.metadata.version("rsa")


def test_firebase_token_verification_succeeds_without_loading_pyasn1(guard_result: dict) -> None:
    assert guard_result["subject"] == "firebase-uid-r3"
    assert guard_result["after_verification"] == []


def test_no_application_module_loads_pyasn1(guard_result: dict) -> None:
    assert guard_result["after_application"] == []


def test_google_auth_parses_certificates_with_cryptography(guard_result: dict) -> None:
    assert guard_result["verifier"] == "google.auth.crypt._cryptography_rsa"


def test_google_auth_pure_python_rsa_path_is_unreachable(guard_result: dict) -> None:
    assert guard_result["python_rsa"] == "ImportError: No module named 'rsa'"
