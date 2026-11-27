"""TEST ONLY: an in-memory `EvidenceStorage` double and image builders.

Never importable from `app/`: the application has no fake storage, and
`create_app` refuses any storage with `is_real=False` in production. The
double simulates what a provider enforces on signed URLs (expiry, method,
key and content-type binding) so the lifecycle can be exercised end to end.
Its signed URLs are opaque tokens on a `.test` host."""

from datetime import datetime
from io import BytesIO
from secrets import token_urlsafe

from PIL import Image

from app.evidence.storage import EvidenceStorageUnavailable, ObjectInfo, SignedRequest


class SignedUrlRejected(Exception):
    pass


class InMemoryEvidenceStorage:
    name = "in_memory_test_double"

    def __init__(self, *, is_real: bool = False) -> None:
        self.is_real = is_real
        self.objects: dict[str, tuple[bytes, str | None]] = {}
        self._signed: dict[str, tuple[str, str, datetime, str | None]] = {}  # url -> (method, key, expiry, type)
        self.available = True
        self.fail_writes = False
        self.drop_writes = False  # a write that "succeeds" but stores nothing
        self.calls: list[tuple[str, str]] = []

    def _check(self, op: str, key: str) -> None:
        self.calls.append((op, key))
        if not self.available:
            raise EvidenceStorageUnavailable(f"{op} unavailable")

    # --- the port ---
    def signed_upload(self, key: str, *, content_type: str, max_bytes: int, expires_at: datetime) -> SignedRequest:
        self._check("signed_upload", key)
        url = f"https://storage.test/upload/{token_urlsafe(16)}"
        self._signed[url] = ("PUT", key, expires_at, content_type)
        return SignedRequest(method="PUT", url=url, headers={"Content-Type": content_type}, expires_at=expires_at)

    def read(self, key: str, *, max_bytes: int) -> bytes | None:
        self._check("read", key)
        stored = self.objects.get(key)
        return None if stored is None else stored[0][:max_bytes]

    def write(self, key: str, data: bytes, *, content_type: str) -> None:
        self._check("write", key)
        if self.fail_writes:
            raise EvidenceStorageUnavailable("write failed")
        if not self.drop_writes:
            self.objects[key] = (data, content_type)

    def head(self, key: str) -> ObjectInfo | None:
        self._check("head", key)
        stored = self.objects.get(key)
        return None if stored is None else ObjectInfo(size_bytes=len(stored[0]), content_type=stored[1])

    def signed_read(self, key: str, *, expires_at: datetime, filename: str, content_type: str) -> str:
        self._check("signed_read", key)
        url = f"https://storage.test/read/{token_urlsafe(16)}"
        self._signed[url] = ("GET", key, expires_at, None)
        return url

    def delete(self, key: str) -> None:
        self._check("delete", key)
        self.objects.pop(key, None)

    # --- what a client does with a signed URL (provider-side enforcement) ---
    def client_put(self, signed: dict, data: bytes, *, now: datetime, content_type: str | None = None) -> None:
        method, key, expires_at, bound_type = self._signed.get(signed["url"], (None, "", now, None))
        if method != "PUT" or signed["method"] != "PUT":
            raise SignedUrlRejected("not an upload URL")
        if now >= expires_at:
            raise SignedUrlRejected("expired")
        if (content_type or signed["headers"]["Content-Type"]) != bound_type:
            raise SignedUrlRejected("content type not allowed")
        self.objects[key] = (data, bound_type)

    def client_get(self, url: str, *, now: datetime) -> bytes:
        method, key, expires_at, _ = self._signed.get(url, (None, "", now, None))
        if method != "GET":
            raise SignedUrlRejected("not a read URL")
        if now >= expires_at:
            raise SignedUrlRejected("expired")
        return self.objects[key][0]

    def tamper(self, key: str, data: bytes) -> None:
        self.objects[key] = (data, "image/jpeg")


def jpeg_bytes(size: tuple[int, int] = (640, 480), color: tuple[int, int, int] = (200, 120, 40), *,
               exif: bytes | None = None, icc: bytes | None = None, quality: int = 90) -> bytes:
    out = BytesIO()
    params: dict = {"format": "JPEG", "quality": quality}
    if exif is not None:
        params["exif"] = exif
    if icc is not None:
        params["icc_profile"] = icc
    Image.new("RGB", size, color).save(out, **params)
    return out.getvalue()


def png_bytes(size: tuple[int, int] = (640, 480), color: tuple[int, ...] = (10, 140, 220, 128),
              mode: str = "RGBA") -> bytes:
    out = BytesIO()
    Image.new(mode, size, color).save(out, format="PNG")
    return out.getvalue()


def gps_exif(orientation: int | None = None) -> bytes:
    """EXIF with a GPS position (Bengaluru), a camera model and optionally an orientation."""
    exif = Image.Exif()
    exif[0x0110] = "TestCam 1"  # Model
    if orientation is not None:
        exif[0x0112] = orientation
    gps = exif.get_ifd(0x8825)
    gps[1], gps[2], gps[3], gps[4] = "N", (12.0, 58.0, 17.0), "E", (77.0, 35.0, 40.0)
    return exif.tobytes()
