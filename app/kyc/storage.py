"""T-M2b (E-04, handover 10H): the KYC file store PORT, its LOCAL DEVELOPMENT adapter and the encryption hook.

KYC files (identity documents, bank proof, the partner photo) are sensitive personal data. The port keeps them out of the
database and out of every log. Until the production adapter (Google Cloud Storage, Mumbai) exists AND legal has set the
retention (Aadhaar rules), there is NO adapter a production deployment may use: `LocalDevKycStorage.is_real` is False and
the settings/start-up checks refuse it when APP_ENV=production (fail closed). The same goes for the placeholder
`NoEncryption`: production needs a real encryptor behind the hook.

Object layout (opaque ids only): `kyc/{application_id}/{upload_id}` (incoming: `kyc-incoming/...`)."""

import os
from pathlib import Path
from typing import Protocol

INCOMING_PREFIX = "kyc-incoming/"
STORED_PREFIX = "kyc/"


class KycStorageUnavailable(Exception):
    """The store could not be read or written; callers fail closed (nothing is marked verified)."""


class KycEncryptor(Protocol):
    """The encryption-at-rest hook. `associated_data` binds the ciphertext to its object key."""

    name: str
    is_real: bool

    def encrypt(self, data: bytes, *, associated_data: bytes) -> bytes: ...

    def decrypt(self, data: bytes, *, associated_data: bytes) -> bytes: ...


class NoEncryption:
    """Local development placeholder: stores bytes unchanged. Never real; refused in production."""

    name = "none"
    is_real = False

    def encrypt(self, data: bytes, *, associated_data: bytes) -> bytes:
        return data

    def decrypt(self, data: bytes, *, associated_data: bytes) -> bytes:
        return data


class KycStorage(Protocol):
    name: str
    is_real: bool

    def write(self, key: str, data: bytes) -> None: ...

    def read(self, key: str, *, max_bytes: int) -> bytes | None: ...

    def delete(self, key: str) -> None:
        """Idempotent: deleting a missing object is not an error."""
        ...

    def exists(self, key: str) -> bool: ...


def incoming_key(application_id: str, upload_id: str) -> str:
    return f"{INCOMING_PREFIX}{application_id}/{upload_id}"


def stored_key(application_id: str, upload_id: str) -> str:
    return f"{STORED_PREFIX}{application_id}/{upload_id}"


class LocalDevKycStorage:
    """Files under a throw-away local folder. Development and tests only (`is_real` is False)."""

    name = "local_dev"
    is_real = False

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if "\\" in key or self.root not in path.parents:  # never outside the folder (no `..`, no absolute keys)
            raise KycStorageUnavailable("invalid object key")
        return path

    def write(self, key: str, data: bytes) -> None:
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".part")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except OSError as exc:
            raise KycStorageUnavailable("write failed") from exc

    def read(self, key: str, *, max_bytes: int) -> bytes | None:
        path = self._path(key)
        try:
            if not path.is_file():
                return None
            with path.open("rb") as handle:
                return handle.read(max_bytes + 1)[: max_bytes + 1]
        except OSError as exc:
            raise KycStorageUnavailable("read failed") from exc

    def delete(self, key: str) -> None:
        try:
            self._path(key).unlink(missing_ok=True)
        except OSError as exc:
            raise KycStorageUnavailable("delete failed") from exc

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()
