"""Phase 2.5B: server-side image validation and sanitisation with real
Pillow decoding (U10): JPEG/PNG accepted and re-encoded as metadata-free
JPEG; HEIC, other formats, corrupted, animated, oversized and undersized
images rejected.

M10/R1 (Pillow 13.0.0): the pre-decode structural check (dimensions, APNG,
cumulative metadata), the 12 MP limit, the decode concurrency limit and the
two attack samples confirmed against Pillow 12.3.0 (APNG canvas allocation,
repeated EXIF headers). All fixtures are synthetic and built in-test."""

import hashlib
import struct
import threading
import time
import zlib
from io import BytesIO
from typing import Any

import pytest
from PIL import Image, ImageStat

from app.evidence import processing
from app.evidence.models import RejectionReason
from app.evidence.processing import (
    MAX_METADATA_BYTES, MAX_PIXELS, ImageProcessingBusy, ImageRejected, ProcessedImage, decode_slot, process_image,
)
from tests.evidence_fakes import gps_exif, jpeg_bytes, png_bytes

MAX = 10 * 1024 * 1024


def _ok(data: bytes, declared: str = "image/jpeg") -> ProcessedImage:
    result = process_image(data, declared_content_type=declared, max_bytes=MAX)
    assert isinstance(result, ProcessedImage), result
    return result


def _rejected(data: bytes, declared: str = "image/jpeg", max_bytes: int = MAX) -> RejectionReason:
    result = process_image(data, declared_content_type=declared, max_bytes=max_bytes)
    assert isinstance(result, ImageRejected), result
    return result.reason


def test_a_jpeg_is_re_encoded_as_jpeg_with_hashes_and_dimensions() -> None:
    source = jpeg_bytes((640, 480))
    result = _ok(source)
    assert result.jpeg.startswith(b"\xff\xd8\xff") and result.source_format == "JPEG"
    assert (result.width_px, result.height_px) == (640, 480)
    assert result.sha256 == hashlib.sha256(result.jpeg).hexdigest()
    assert result.source_sha256 == hashlib.sha256(source).hexdigest()
    assert Image.open(BytesIO(result.jpeg)).format == "JPEG"


def test_processing_is_deterministic_so_identical_photos_hash_identically() -> None:
    source = jpeg_bytes()
    assert _ok(source).sha256 == _ok(source).sha256


def test_gps_exif_icc_and_camera_metadata_are_stripped() -> None:
    icc = b"\x00" * 128  # opaque test profile bytes; must not survive
    source = jpeg_bytes(exif=gps_exif(), icc=icc)
    assert Image.open(BytesIO(source)).getexif().get_ifd(0x8825)  # the source really has GPS
    stored = Image.open(BytesIO(_ok(source).jpeg))
    assert len(stored.getexif()) == 0 and not stored.getexif().get_ifd(0x8825)
    assert "exif" not in stored.info and "icc_profile" not in stored.info and "xmp" not in stored.info
    assert b"Exif" not in _ok(source).jpeg[:4096] and b"TestCam" not in _ok(source).jpeg


def test_exif_orientation_is_applied_before_stripping() -> None:
    result = _ok(jpeg_bytes((640, 400), exif=gps_exif(orientation=6)))  # 90° rotation
    assert (result.width_px, result.height_px) == (400, 640)


def test_a_png_with_transparency_becomes_an_opaque_jpeg() -> None:
    result = _ok(png_bytes(), declared="image/png")
    stored = Image.open(BytesIO(result.jpeg))
    assert stored.format == "JPEG" and stored.mode == "RGB" and result.source_format == "PNG"


@pytest.mark.parametrize("data, reason", [
    (b"", RejectionReason.EMPTY_FILE),
    # HEIC/HEIF: an ISO-BMFF `ftyp heic` box is not accepted (U10).
    (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64, RejectionReason.UNSUPPORTED_FORMAT),
    (b"<svg xmlns='http://www.w3.org/2000/svg'/>", RejectionReason.UNSUPPORTED_FORMAT),
    (b"%PDF-1.7\n" + b"0" * 100, RejectionReason.UNSUPPORTED_FORMAT),
    (b"GIF89a" + b"\x00" * 100, RejectionReason.UNSUPPORTED_FORMAT),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 100, RejectionReason.UNSUPPORTED_FORMAT),
])
def test_empty_and_unsupported_formats_are_rejected(data: bytes, reason: RejectionReason) -> None:
    assert _rejected(data) == reason


def test_oversized_upload_is_rejected_before_decoding() -> None:
    assert _rejected(jpeg_bytes(), max_bytes=1024) == RejectionReason.FILE_TOO_LARGE


def test_declared_content_type_must_match_the_actual_format() -> None:
    assert _rejected(jpeg_bytes(), declared="image/png") == RejectionReason.CONTENT_TYPE_MISMATCH
    assert _rejected(png_bytes(), declared="image/jpeg") == RejectionReason.CONTENT_TYPE_MISMATCH


@pytest.mark.parametrize("corrupt", [
    lambda jpeg: jpeg[: len(jpeg) // 2],                         # truncated
    lambda jpeg: jpeg[:3] + b"\x00" * 200,                       # a signature then garbage
    lambda jpeg: jpeg[:600] + bytes(len(jpeg) - 600),            # scan data zeroed
    lambda jpeg: b"\xff\xd8\xff" + b"PK\x03\x04" + b"\x00" * 300,  # JPEG/ZIP polyglot
])
def test_corrupted_jpegs_are_rejected(corrupt) -> None:  # type: ignore[no-untyped-def]
    assert _rejected(corrupt(jpeg_bytes())) == RejectionReason.CORRUPTED_IMAGE


def test_a_png_with_a_broken_checksum_is_rejected() -> None:
    data = bytearray(png_bytes())
    data[40] ^= 0xFF  # inside IHDR/IDAT: CRC mismatch
    assert _rejected(bytes(data), declared="image/png") == RejectionReason.CORRUPTED_IMAGE


def test_animated_png_is_rejected() -> None:
    frames = [Image.new("RGB", (400, 400), c) for c in ((255, 0, 0), (0, 255, 0))]
    out = BytesIO()
    frames[0].save(out, format="PNG", save_all=True, append_images=frames[1:])
    assert _rejected(out.getvalue(), declared="image/png") == RejectionReason.ANIMATED_IMAGE


def test_too_small_images_are_rejected() -> None:
    assert _rejected(jpeg_bytes((319, 1000))) == RejectionReason.IMAGE_TOO_SMALL


def test_decompression_bombs_are_rejected_before_decoding() -> None:
    side = int(MAX_PIXELS ** 0.5) + 10
    out = BytesIO()
    Image.new("1", (side, side)).save(out, format="PNG")  # tiny file, huge pixel count
    assert len(out.getvalue()) < MAX
    assert _rejected(out.getvalue(), declared="image/png") == RejectionReason.IMAGE_TOO_LARGE


# --- M10/R1: synthetic fixtures ----------------------------------------------------

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def _png_insert(png: bytes, *chunks: bytes) -> bytes:
    """`chunks` inserted right after IHDR (8-byte signature + 25-byte IHDR chunk)."""
    return png[:33] + b"".join(chunks) + png[33:]


def _jpeg_insert(jpeg: bytes, *segments: bytes) -> bytes:
    """`segments` inserted right after SOI."""
    return jpeg[:2] + b"".join(segments) + jpeg[2:]


def _segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def _apng_claiming(width: int, height: int) -> bytes:
    """The 128-byte attack sample from the M10/R1 investigation: IHDR claims
    width x height, one 1x1 frame with BACKGROUND disposal."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    actl = struct.pack(">II", 1, 0)
    fctl = struct.pack(">IIIIIHHBB", 0, 1, 1, 0, 0, 1, 1, 1, 0)
    return (PNG_SIG + _chunk(b"IHDR", ihdr) + _chunk(b"acTL", actl) + _chunk(b"fcTL", fctl)
            + _chunk(b"IDAT", zlib.compress(b"\x00" * 5)) + _chunk(b"IEND", b""))


def _png_with_repeated_exif(total: int) -> bytes:
    """The repeated-EXIF-header attack sample: a valid 400x400 PNG plus an
    eXIf chunk of `total` bytes of repeated `Exif\\0\\0` headers."""
    return _png_insert(png_bytes((400, 400), (90, 120, 150), "RGB"),
                       _chunk(b"eXIf", b"Exif\x00\x00" * (total // 6)))


def _png_header_only(width: int, height: int) -> bytes:
    """A PNG whose IHDR claims width x height; tiny (one empty IDAT)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return PNG_SIG + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(b"")) + _chunk(b"IEND", b"")


def _jpeg_claiming(width: int, height: int) -> bytes:
    """A real small JPEG whose SOF0 dimensions are rewritten (no pixels for them)."""
    data = bytearray(jpeg_bytes((400, 400)))
    sof = data.index(b"\xff\xc0")
    struct.pack_into(">HH", data, sof + 5, height, width)
    return bytes(data)


def _png16_rgba(size: tuple[int, int]) -> bytes:
    width, height = size
    ihdr = struct.pack(">IIBBBBB", width, height, 16, 6, 0, 0, 0)
    row = b"\x00" + (b"\x12\x34\x56\x78\x9a\xbc\xff\xff" * width)  # opaque 16-bit RGBA
    return (PNG_SIG + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(row * height))
            + _chunk(b"IEND", b""))


@pytest.fixture
def no_pillow_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails the test if Pillow is asked to open the bytes (the pre-check must decide)."""
    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("Image.open was called for an input the pre-check must reject")

    monkeypatch.setattr(processing.Image, "open", refuse)


def _timed_rejection(data: bytes, declared: str) -> tuple[RejectionReason, float]:
    started = time.perf_counter()
    reason = _rejected(data, declared=declared)
    return reason, time.perf_counter() - started


# --- M10/R1: the two attacks confirmed against Pillow 12.3.0 ---------------------------


@pytest.mark.parametrize("side", [10_000, 14_000])
def test_apng_attack_samples_are_rejected_promptly(side: int) -> None:
    data = _apng_claiming(side, side)
    assert len(data) < 200  # a tiny file; the exact size depends on the zlib build
    reason, seconds = _timed_rejection(data, "image/png")
    # The canvas size is checked first: these claim far more than 12 MP.
    assert reason == RejectionReason.IMAGE_TOO_LARGE and seconds < 0.5


@pytest.mark.parametrize("side", [10_000, 14_000, 1_000])
def test_apng_attack_samples_never_reach_pillow(side: int, no_pillow_open: None) -> None:
    expected = RejectionReason.ANIMATED_IMAGE if side * side <= MAX_PIXELS else RejectionReason.IMAGE_TOO_LARGE
    assert _rejected(_apng_claiming(side, side), declared="image/png") == expected


@pytest.mark.parametrize("total", [250_000, 1_000_000, 2_000_000])
def test_repeated_exif_header_attack_is_rejected_promptly(total: int) -> None:
    data = _png_with_repeated_exif(total)
    reason, seconds = _timed_rejection(data, "image/png")
    assert reason == RejectionReason.IMAGE_TOO_LARGE and seconds < 0.5  # Pillow 12.3.0: 2 MB took 136 s


def test_repeated_exif_attack_never_reaches_pillow(no_pillow_open: None) -> None:
    assert _rejected(_png_with_repeated_exif(1_000_000), declared="image/png") == RejectionReason.IMAGE_TOO_LARGE


def test_pillow_13_itself_rejects_repeated_exif_headers_below_the_metadata_limit() -> None:
    """Defence in depth: within the 64 KB budget, Pillow 13.0.0 refuses the
    repeated headers itself instead of looping over them."""
    data = _png_with_repeated_exif(60_000)
    reason, seconds = _timed_rejection(data, "image/png")
    assert reason == RejectionReason.CORRUPTED_IMAGE and seconds < 0.5


# --- M10/R1: cumulative metadata limit -----------------------------------------------


def _jpeg_metadata(data: bytes) -> int:
    """Sum of APPn/COM segment lengths before the first scan (as the pre-check counts)."""
    pos, total = 2, 0
    while True:
        marker, (length,) = data[pos + 1], struct.unpack_from(">H", data, pos + 2)
        if marker == 0xDA:
            return total
        if 0xE0 <= marker <= 0xEF or marker == 0xFE:
            total += length
        pos += 2 + length


def _com_segments_totalling(total: int) -> list[bytes]:
    segments = []
    while total > 0:
        size = min(total, 65_535)
        if 0 < total - size < 4:
            size -= 4  # keep the remainder a valid segment
        segments.append(_segment(0xFE, b"c" * (size - 2)))
        total -= size
    return segments


def test_jpeg_metadata_up_to_exactly_the_limit_is_accepted() -> None:
    base = jpeg_bytes((640, 480))
    data = _jpeg_insert(base, *_com_segments_totalling(MAX_METADATA_BYTES - _jpeg_metadata(base)))
    assert _jpeg_metadata(data) == MAX_METADATA_BYTES
    result = _ok(data)
    assert (result.width_px, result.height_px) == (640, 480) and b"cccc" not in result.jpeg


def test_jpeg_metadata_one_byte_over_the_limit_is_rejected(no_pillow_open: None) -> None:
    base = jpeg_bytes((640, 480))
    data = _jpeg_insert(base, *_com_segments_totalling(MAX_METADATA_BYTES + 1 - _jpeg_metadata(base)))
    assert _jpeg_metadata(data) == MAX_METADATA_BYTES + 1
    assert _rejected(data) == RejectionReason.IMAGE_TOO_LARGE


def test_repeated_small_jpeg_exif_segments_cannot_bypass_the_limit(no_pillow_open: None) -> None:
    """Each APP1 is small; together they exceed the cumulative limit."""
    app1 = _segment(0xE1, b"Exif\x00\x00" + b"\x00" * 4000)
    count = MAX_METADATA_BYTES // len(app1) + 1
    assert _rejected(_jpeg_insert(jpeg_bytes(), *([app1] * count))) == RejectionReason.IMAGE_TOO_LARGE


@pytest.mark.parametrize("kind", [b"tEXt", b"zTXt", b"iTXt", b"iCCP", b"eXIf", b"prVt"])
def test_png_metadata_chunks_count_towards_the_limit(kind: bytes, no_pillow_open: None) -> None:
    chunk = _chunk(kind, b"k\x00" + b"v" * 30_000)
    data = _png_insert(png_bytes(), chunk, chunk, chunk)  # each well under 64 KB, together over it
    assert _rejected(data, declared="image/png") == RejectionReason.IMAGE_TOO_LARGE


def test_png_text_metadata_within_the_limit_is_accepted_and_stripped() -> None:
    data = _png_insert(png_bytes(), _chunk(b"tEXt", b"Comment\x00" + b"x" * 60_000))
    result = _ok(data, declared="image/png")
    assert "Comment" not in Image.open(BytesIO(result.jpeg)).info and b"xxxx" not in result.jpeg


@pytest.mark.parametrize("orientation, size", [
    (1, (640, 400)), (2, (640, 400)), (3, (640, 400)), (4, (640, 400)),
    (5, (400, 640)), (6, (400, 640)), (7, (400, 640)), (8, (400, 640)),
])
def test_every_exif_orientation_is_applied_for_jpeg(orientation: int, size: tuple[int, int]) -> None:
    result = _ok(jpeg_bytes((640, 400), exif=gps_exif(orientation=orientation)))
    assert (result.width_px, result.height_px) == size


def test_exif_orientation_in_a_png_is_applied() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6
    out = BytesIO()
    Image.new("RGB", (640, 400), (1, 2, 3)).save(out, format="PNG", exif=exif.tobytes())
    result = _ok(out.getvalue(), declared="image/png")
    assert (result.width_px, result.height_px) == (400, 640)


# --- M10/R1: dimensions -----------------------------------------------------------------


def test_the_limit_is_12_megapixels() -> None:
    assert MAX_PIXELS == 12_000_000


def test_an_image_of_exactly_12_megapixels_is_accepted() -> None:
    result = _ok(jpeg_bytes((4000, 3000), quality=50))
    assert (result.width_px, result.height_px) == (4000, 3000)


@pytest.mark.parametrize("size", [(4000, 3001), (4032, 3024), (3465, 3465)])
def test_images_above_12_megapixels_are_rejected_before_decoding(size: tuple[int, int],
                                                                  no_pillow_open: None) -> None:
    assert _rejected(_jpeg_claiming(*size)) == RejectionReason.IMAGE_TOO_LARGE
    assert _rejected(_png_header_only(*size), declared="image/png") == RejectionReason.IMAGE_TOO_LARGE


@pytest.mark.parametrize("size", [(65_535, 65_535), (2**31 - 1, 2**31 - 1), (1, 2**31 - 1)])
def test_huge_declared_dimensions_are_rejected_before_decoding(size: tuple[int, int],
                                                               no_pillow_open: None) -> None:
    if max(size) <= 65_535:
        assert _rejected(_jpeg_claiming(*size)) == RejectionReason.IMAGE_TOO_LARGE
    assert _rejected(_png_header_only(*size), declared="image/png") == RejectionReason.IMAGE_TOO_LARGE


@pytest.mark.parametrize("size", [(0, 400), (400, 0), (2**31, 400), (2**32 - 1, 2**32 - 1)])
def test_invalid_declared_png_dimensions_are_rejected_as_corrupted(size: tuple[int, int],
                                                                   no_pillow_open: None) -> None:
    assert _rejected(_png_header_only(*size), declared="image/png") == RejectionReason.CORRUPTED_IMAGE


@pytest.mark.parametrize("size", [(0, 400), (400, 0)])
def test_zero_jpeg_dimensions_are_rejected_as_corrupted(size: tuple[int, int], no_pillow_open: None) -> None:
    assert _rejected(_jpeg_claiming(*size)) == RejectionReason.CORRUPTED_IMAGE


def test_a_tiny_bomb_png_under_the_byte_limit_is_rejected_before_decoding(no_pillow_open: None) -> None:
    out = BytesIO()
    Image.new("1", (4000, 3001)).save(out, format="PNG")
    assert len(out.getvalue()) < 100_000
    assert _rejected(out.getvalue(), declared="image/png") == RejectionReason.IMAGE_TOO_LARGE


# --- M10/R1: malformed and truncated input --------------------------------------------


@pytest.mark.parametrize("mutate", [
    lambda png: png[:20],                                              # truncated inside IHDR
    lambda png: png[: len(png) // 2],                                  # truncated inside IDAT
    lambda png: png[:-12],                                             # IEND missing
    lambda png: PNG_SIG + _chunk(b"tEXt", b"a\x00b") + png[8:],        # IHDR not first
    lambda png: PNG_SIG + b"\x7f\xff\xff\xff" + png[12:],              # absurd chunk length
    lambda png: PNG_SIG,                                               # signature only
])
def test_malformed_and_truncated_pngs_are_rejected(mutate, no_pillow_open: None) -> None:  # type: ignore[no-untyped-def]
    assert _rejected(mutate(png_bytes()), declared="image/png") == RejectionReason.CORRUPTED_IMAGE


@pytest.mark.parametrize("mutate", [
    lambda jpeg: jpeg[:3],                                             # signature only
    lambda jpeg: jpeg[:jpeg.index(b"\xff\xc0") + 4],                   # truncated inside SOF
    lambda jpeg: jpeg[:jpeg.index(b"\xff\xda")],                       # no scan at all
    lambda jpeg: jpeg[:2] + b"\xff\xd9",                               # SOI then EOI
    lambda jpeg: jpeg[:2] + b"\xff\xe1\x00\x01" + jpeg[2:],            # segment length < 2
    lambda jpeg: jpeg[:2] + b"\xff\xe1\xff\xff" + b"\x00" * 10,        # segment past the end
    lambda jpeg: jpeg.replace(b"\xff\xc0", b"\xff\xfe", 1),            # SOF removed (no frame)
])
def test_malformed_and_truncated_jpegs_are_rejected(mutate, no_pillow_open: None) -> None:  # type: ignore[no-untyped-def]
    assert _rejected(mutate(jpeg_bytes())) == RejectionReason.CORRUPTED_IMAGE


def test_truncated_pixel_data_is_still_rejected_by_the_full_decode() -> None:
    jpeg = jpeg_bytes((640, 480), color=(10, 200, 30))
    assert _rejected(jpeg[: jpeg.index(b"\xff\xda") + 40]) == RejectionReason.CORRUPTED_IMAGE
    png = png_bytes((640, 480), (1, 2, 3, 4))
    idat = png.index(b"IDAT") - 4
    (length,) = struct.unpack_from(">I", png, idat)
    cut = _chunk(b"IDAT", png[idat + 8: idat + 8 + max(1, length // 3)])
    assert _rejected(png[:idat] + cut + _chunk(b"IEND", b""), declared="image/png") == RejectionReason.CORRUPTED_IMAGE


@pytest.mark.parametrize("data", [
    b"\xff\xd8",                          # too short for the JPEG signature
    b"\x89PNG\r\n\x1a",                   # incomplete PNG signature
    b"BM" + b"\x00" * 100,                # BMP
    b"II*\x00" + b"\x00" * 100,           # TIFF
    b"\x00\x00\x00\x0cjP  \r\n\x87\n",    # JPEG 2000
    b"\xff\xd9\xff\xd8" + b"\x00" * 50,   # markers in the wrong order
])
def test_invalid_signatures_are_rejected(data: bytes) -> None:
    assert _rejected(data) == RejectionReason.UNSUPPORTED_FORMAT


# --- M10/R1: colour modes and encodings (Pillow 13.0.0 output) ----------------------


def _mean(jpeg: bytes) -> tuple[float, ...]:
    return tuple(ImageStat.Stat(Image.open(BytesIO(jpeg)).convert("RGB")).mean)


def _close(actual: tuple[float, ...], expected: tuple[int, ...], tolerance: float = 3.0) -> bool:
    return all(abs(a - e) <= tolerance for a, e in zip(actual, expected, strict=True))


def test_cmyk_jpeg_is_converted_to_rgb() -> None:
    out = BytesIO()
    Image.new("CMYK", (640, 480), (0, 0, 0, 0)).save(out, format="JPEG", quality=95)
    result = _ok(out.getvalue())
    assert Image.open(BytesIO(result.jpeg)).mode == "RGB" and _close(_mean(result.jpeg), (255, 255, 255))


def test_progressive_jpeg_is_accepted_and_re_encoded_as_baseline() -> None:
    out = BytesIO()
    Image.new("RGB", (640, 480), (200, 120, 40)).save(out, format="JPEG", quality=95, progressive=True)
    assert Image.open(BytesIO(out.getvalue())).info.get("progressive")
    result = _ok(out.getvalue())
    assert not Image.open(BytesIO(result.jpeg)).info.get("progressive")
    assert _close(_mean(result.jpeg), (200, 120, 40))


def test_grayscale_jpeg_becomes_rgb() -> None:
    out = BytesIO()
    Image.new("L", (640, 480), 128).save(out, format="JPEG", quality=95)
    assert _close(_mean(_ok(out.getvalue()).jpeg), (128, 128, 128))


def test_16_bit_grayscale_png_is_accepted() -> None:
    out = BytesIO()
    Image.new("I;16", (640, 480), 40_000).save(out, format="PNG")
    result = _ok(out.getvalue(), declared="image/png")
    assert Image.open(BytesIO(result.jpeg)).mode == "RGB" and (result.width_px, result.height_px) == (640, 480)


def test_16_bit_rgba_png_is_accepted_as_opaque_rgb() -> None:
    result = _ok(_png16_rgba((640, 480)), declared="image/png")
    assert _close(_mean(result.jpeg), (0x12, 0x56, 0x9A), tolerance=4)


@pytest.mark.parametrize("transparent", [False, True])
def test_palette_png_is_converted(transparent: bool) -> None:
    image = Image.new("P", (640, 480), 1)
    image.putpalette([255, 255, 255, 10, 140, 220] + [0] * 762)
    out = BytesIO()
    image.save(out, format="PNG", **({"transparency": 1} if transparent else {}))
    result = _ok(out.getvalue(), declared="image/png")
    # A transparent palette entry becomes white; an opaque one keeps its colour.
    assert _close(_mean(result.jpeg), (255, 255, 255) if transparent else (10, 140, 220))


def test_multi_frame_jpeg_mpo_is_rejected_as_animated() -> None:
    frames = [Image.new("RGB", (640, 480), c) for c in ((255, 0, 0), (0, 0, 255))]
    out = BytesIO()
    frames[0].save(out, format="MPO", save_all=True, append_images=frames[1:])
    assert out.getvalue().startswith(b"\xff\xd8\xff")
    assert _rejected(out.getvalue()) == RejectionReason.ANIMATED_IMAGE


# --- M10/R1: decode concurrency ------------------------------------------------------


@pytest.fixture
def slots(monkeypatch: pytest.MonkeyPatch) -> threading.BoundedSemaphore:
    """A fresh 2-slot semaphore for this test (the process-wide one is untouched)."""
    semaphore = threading.BoundedSemaphore(2)
    monkeypatch.setattr(processing, "_decode_slots", semaphore)
    return semaphore


def _free_slots(semaphore: threading.BoundedSemaphore) -> int:
    taken = 0
    while semaphore.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        semaphore.release()
    return taken


def test_the_process_allows_two_concurrent_decodes() -> None:
    assert processing.MAX_CONCURRENT_DECODES == 2 and _free_slots(processing._decode_slots) == 2


def test_concurrent_uploads_never_decode_more_than_the_limit(slots: threading.BoundedSemaphore,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    lock, state = threading.Lock(), {"now": 0, "max": 0}
    real_decode = processing._decode

    def observed(*args: Any) -> Any:
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        try:
            return real_decode(*args)
        finally:
            with lock:
                state["now"] -= 1

    monkeypatch.setattr(processing, "_decode", observed)
    results: list[Any] = []
    data = jpeg_bytes()

    def upload() -> None:
        results.append(process_image(data, declared_content_type="image/jpeg", max_bytes=MAX))

    threads = [threading.Thread(target=upload) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert state["max"] == 2 and len(results) == 10
    assert all(isinstance(r, ProcessedImage) for r in results) and len({r.sha256 for r in results}) == 1
    assert _free_slots(slots) == 2


def test_a_slot_is_released_when_decoding_raises(slots: threading.BoundedSemaphore,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(*_: Any) -> Any:
        raise MemoryError("simulated")

    monkeypatch.setattr(processing, "_decode", crash)
    for _ in range(5):
        with pytest.raises(MemoryError):
            process_image(jpeg_bytes(), declared_content_type="image/jpeg", max_bytes=MAX)
    assert _free_slots(slots) == 2


def test_a_waiting_upload_times_out_as_busy_and_never_decodes(slots: threading.BoundedSemaphore,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    decoded: list[bool] = []
    monkeypatch.setattr(processing, "_decode", lambda *_: decoded.append(True))
    monkeypatch.setattr(processing, "DECODE_SLOT_TIMEOUT_SECONDS", 0.05)
    assert slots.acquire() and slots.acquire()  # both slots busy
    try:
        with pytest.raises(ImageProcessingBusy):
            process_image(jpeg_bytes(), declared_content_type="image/jpeg", max_bytes=MAX)
    finally:
        slots.release()
        slots.release()
    assert decoded == [] and _free_slots(slots) == 2


def test_rejections_by_the_pre_check_do_not_need_a_slot(slots: threading.BoundedSemaphore,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(processing, "DECODE_SLOT_TIMEOUT_SECONDS", 0.05)
    assert slots.acquire() and slots.acquire()
    try:
        assert _rejected(_apng_claiming(14_000, 14_000), declared="image/png") == RejectionReason.IMAGE_TOO_LARGE
    finally:
        slots.release()
        slots.release()


def test_decode_slot_is_re_entrant_within_a_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    single = threading.BoundedSemaphore(1)
    monkeypatch.setattr(processing, "_decode_slots", single)
    monkeypatch.setattr(processing, "DECODE_SLOT_TIMEOUT_SECONDS", 0.05)
    with decode_slot():  # the caller's slot (as `complete_upload` takes it)
        assert isinstance(process_image(jpeg_bytes(), declared_content_type="image/jpeg", max_bytes=MAX),
                          ProcessedImage)
    assert _free_slots(single) == 1


def test_decode_slot_is_released_after_an_exception_in_the_caller(slots: threading.BoundedSemaphore) -> None:
    with pytest.raises(RuntimeError), decode_slot():
        raise RuntimeError("storage read failed")
    assert _free_slots(slots) == 2
