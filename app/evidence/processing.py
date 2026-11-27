"""Phase 2.5B: server-side image validation and sanitisation (U10).

The uploaded bytes are untrusted. An upload becomes evidence only as the
JPEG this module re-encodes from decoded pixels:

- accepted input: JPEG or PNG, identified by its signature AND by a full
  decode (the client's declared content type must agree, but never decides);
- rejected: empty, oversized, HEIC/HEIF and every other format, corrupted or
  truncated data, animated images, images too small or too large in pixels
  (decompression bombs are refused before decoding);
- output: orientation applied, then pixels only — EXIF (including GPS), XMP,
  IPTC, ICC and comments are all dropped — as a baseline RGB JPEG;
- hashes: SHA-256 of the stored JPEG (duplicate detection, integrity) and of
  the uploaded bytes.

M10/R1 (Pillow 13.0.0 remediation) adds defences that do not depend on
Pillow internals:

- a structural pre-check of the raw bytes BEFORE `Image.open` (`_inspect`):
  the declared pixel dimensions (PNG `IHDR`, JPEG `SOFn`) must be valid and
  at most `MAX_PIXELS`; animated PNG (`acTL`/`fcTL`/`fdAT`) is refused; the
  metadata blocks Pillow parses on open (PNG ancillary chunks, JPEG APPn and
  COM segments before the first scan) may total at most
  `MAX_METADATA_BYTES` — every repeated block counts, nothing is truncated.
  Pillow therefore never allocates a canvas or parses metadata for a file
  that fails these limits;
- at most `MAX_CONCURRENT_DECODES` decodes run at once in this process
  (`decode_slot`). A request waits at most `DECODE_SLOT_TIMEOUT_SECONDS`
  for a slot and then gets `ImageProcessingBusy` (the caller answers 503,
  retryable); it never decodes without a slot, and a slot is released
  whatever the decode does. The upload completion takes its slot before
  reading the raw object, so waiting requests hold no image bytes.

Never logs image content."""

import hashlib
import re
import struct
import threading
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError

from app.evidence.models import RejectionReason

JPEG_SIGNATURE = b"\xff\xd8\xff"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
CONTENT_TYPE_BY_FORMAT = {"JPEG": "image/jpeg", "PNG": "image/png"}

MIN_SHORT_EDGE_PX = 320
# M10/R1: 12 MP (was 40 MP). The Worker App captures at most 2560 px on the
# long edge (≈ 4.9 MP); 12 MP bounds the decode working set (see
# docs/m10_r1_pillow_remediation.md for the memory measurements).
MAX_PIXELS = 12_000_000
# M10/R1: total bytes of metadata blocks in one upload (EXIF, XMP, ICC, IPTC,
# text, comments; repeated blocks are summed).
MAX_METADATA_BYTES = 64 * 1024
# M10/R1: simultaneous decodes per API process, and how long a request waits
# for one (well inside the Worker App's 10 s request timeout).
MAX_CONCURRENT_DECODES = 2
DECODE_SLOT_TIMEOUT_SECONDS = 5.0
JPEG_QUALITY = 85

# Pre-check bounds: legitimate files are far below these; they cap the work
# a hostile file can cause before it is rejected.
_MAX_PNG_CHUNKS = 50_000
_MAX_JPEG_SEGMENTS = 1_000
_MAX_DIMENSION = 0x7FFFFFFF
# PNG chunks that carry pixels or their direct description; every other
# chunk before IEND counts as metadata.
_PNG_PIXEL_CHUNKS = frozenset({b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS"})
_PNG_ANIMATION_CHUNKS = frozenset({b"acTL", b"fcTL", b"fdAT"})
# JPEG start-of-frame markers (C4 DHT, C8 JPG and CC DAC are not frames).
_JPEG_SOF_MARKERS = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_JPEG_STANDALONE_MARKERS = frozenset({0x01, *range(0xD0, 0xD8)})  # TEM, RSTn
_JPEG_METADATA_MARKERS = frozenset({*range(0xE0, 0xF0), 0xFE})   # APP0-APP15, COM
_JPEG_SOS, _JPEG_EOI = 0xDA, 0xD9
_FILL = re.compile(rb"\xff+")


class ImageProcessingBusy(Exception):
    """No decode slot became free within `DECODE_SLOT_TIMEOUT_SECONDS`."""


_decode_slots = threading.BoundedSemaphore(MAX_CONCURRENT_DECODES)
_slot_holder = threading.local()


@dataclass(frozen=True)
class ProcessedImage:
    jpeg: bytes
    width_px: int
    height_px: int
    sha256: str
    source_sha256: str
    source_format: str  # "JPEG" | "PNG"

    @property
    def size_bytes(self) -> int:
        return len(self.jpeg)


@dataclass(frozen=True)
class ImageRejected:
    reason: RejectionReason


def _signature_format(data: bytes) -> str | None:
    if data.startswith(JPEG_SIGNATURE):
        return "JPEG"
    if data.startswith(PNG_SIGNATURE):
        return "PNG"
    return None


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    """RGB without alpha; transparent areas become white."""
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _check_dimensions(width: int, height: int) -> RejectionReason | None:
    if not 0 < width <= _MAX_DIMENSION or not 0 < height <= _MAX_DIMENSION:
        return RejectionReason.CORRUPTED_IMAGE
    if width * height > MAX_PIXELS:
        return RejectionReason.IMAGE_TOO_LARGE
    return None


def _inspect_png(data: bytes) -> RejectionReason | None:
    """Walks the chunk list up to IEND without decompressing anything."""
    pos, metadata = len(PNG_SIGNATURE), 0
    for index in range(_MAX_PNG_CHUNKS):
        if pos + 8 > len(data):
            return RejectionReason.CORRUPTED_IMAGE  # truncated before IEND
        length, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + length  # length, type, data, CRC
        if length > _MAX_DIMENSION or end > len(data):
            return RejectionReason.CORRUPTED_IMAGE
        if index == 0:
            if kind != b"IHDR" or length != 13:
                return RejectionReason.CORRUPTED_IMAGE
            reason = _check_dimensions(*struct.unpack_from(">II", data, pos + 8))
            if reason is not None:
                return reason
        elif kind in _PNG_ANIMATION_CHUNKS:
            return RejectionReason.ANIMATED_IMAGE
        elif kind == b"IEND":
            return None
        elif kind not in _PNG_PIXEL_CHUNKS:
            metadata += length
            if metadata > MAX_METADATA_BYTES:
                return RejectionReason.IMAGE_TOO_LARGE
        pos = end
    return RejectionReason.CORRUPTED_IMAGE


def _inspect_jpeg(data: bytes) -> RejectionReason | None:
    """Walks the marker segments up to the first scan (everything Pillow
    parses when opening the file) without decoding anything."""
    pos, metadata, frame_seen = 2, 0, False  # after SOI
    for _ in range(_MAX_JPEG_SEGMENTS):
        fill = _FILL.match(data, pos)
        if fill is None or fill.end() >= len(data):
            return RejectionReason.CORRUPTED_IMAGE  # not a marker, or truncated
        marker, pos = data[fill.end()], fill.end() + 1
        if marker in _JPEG_STANDALONE_MARKERS:
            continue
        if marker == _JPEG_EOI or pos + 2 > len(data):
            return RejectionReason.CORRUPTED_IMAGE  # no image data
        (length,) = struct.unpack_from(">H", data, pos)
        if length < 2 or pos + length > len(data):
            return RejectionReason.CORRUPTED_IMAGE
        if marker in _JPEG_SOF_MARKERS:
            if length < 8:
                return RejectionReason.CORRUPTED_IMAGE
            height, width = struct.unpack_from(">HH", data, pos + 3)
            reason = _check_dimensions(width, height)
            if reason is not None:
                return reason
            frame_seen = True
        elif marker in _JPEG_METADATA_MARKERS:
            metadata += length
            if metadata > MAX_METADATA_BYTES:
                return RejectionReason.IMAGE_TOO_LARGE
        elif marker == _JPEG_SOS:
            return None if frame_seen else RejectionReason.CORRUPTED_IMAGE
        pos += length
    return RejectionReason.CORRUPTED_IMAGE


def _inspect(data: bytes, signature_format: str) -> RejectionReason | None:
    """M10/R1: limits enforced on the raw bytes before Pillow sees them."""
    return _inspect_png(data) if signature_format == "PNG" else _inspect_jpeg(data)


def process_image(data: bytes, *, declared_content_type: str, max_bytes: int) -> ProcessedImage | ImageRejected:
    """Raises `ImageProcessingBusy` when no decode slot frees up in time."""
    if not data:
        return ImageRejected(RejectionReason.EMPTY_FILE)
    if len(data) > max_bytes:
        return ImageRejected(RejectionReason.FILE_TOO_LARGE)
    signature_format = _signature_format(data)
    if signature_format is None:
        return ImageRejected(RejectionReason.UNSUPPORTED_FORMAT)
    if CONTENT_TYPE_BY_FORMAT[signature_format] != declared_content_type:
        return ImageRejected(RejectionReason.CONTENT_TYPE_MISMATCH)
    reason = _inspect(data, signature_format)
    if reason is not None:
        return ImageRejected(reason)

    with decode_slot():
        return _decode(data, signature_format)


@contextmanager
def decode_slot() -> Iterator[None]:
    """Holds one of the `MAX_CONCURRENT_DECODES` slots; raises
    `ImageProcessingBusy` when none frees up within
    `DECODE_SLOT_TIMEOUT_SECONDS`. Re-entrant within a thread, so a caller
    can take the slot BEFORE it reads the raw bytes (`complete_upload`):
    a request waiting for a slot then holds no image data. Released on
    every exit, including exceptions."""
    if getattr(_slot_holder, "held", False):
        yield
        return
    if not _decode_slots.acquire(timeout=DECODE_SLOT_TIMEOUT_SECONDS):
        raise ImageProcessingBusy
    _slot_holder.held = True
    try:
        yield
    finally:
        _slot_holder.held = False
        _decode_slots.release()


def _decode(data: bytes, signature_format: str) -> ProcessedImage | ImageRejected:
    """Decode, sanitise and re-encode; runs only while holding a decode slot."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=[signature_format]) as probe:
                if probe.width * probe.height > MAX_PIXELS:
                    return ImageRejected(RejectionReason.IMAGE_TOO_LARGE)
                probe.verify()  # structural check (CRCs, truncation markers)
            with Image.open(BytesIO(data), formats=[signature_format]) as image:
                if getattr(image, "n_frames", 1) > 1:
                    return ImageRejected(RejectionReason.ANIMATED_IMAGE)
                image.load()  # full decode: truncated or corrupt data fails here
                upright = ImageOps.exif_transpose(image)
                rgb = _flatten_to_rgb(upright)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        return ImageRejected(RejectionReason.IMAGE_TOO_LARGE)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError):
        return ImageRejected(RejectionReason.CORRUPTED_IMAGE)

    if min(rgb.size) < MIN_SHORT_EDGE_PX:
        return ImageRejected(RejectionReason.IMAGE_TOO_SMALL)

    # Pixels only: a fresh image carries no info dict (EXIF/GPS, XMP, ICC, comments).
    clean = Image.new("RGB", rgb.size)
    clean.paste(rgb)
    out = BytesIO()
    clean.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    jpeg = out.getvalue()
    return ProcessedImage(jpeg=jpeg, width_px=clean.width, height_px=clean.height,
                          sha256=hashlib.sha256(jpeg).hexdigest(),
                          source_sha256=hashlib.sha256(data).hexdigest(),
                          source_format=signature_format)
