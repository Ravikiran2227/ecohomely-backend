# M10 / R1 — Pillow security remediation

Status: **implemented locally, awaiting Owner review** (2026-11-09). Nothing was
committed, pushed, deployed or published. Owner decision: Option B (upgrade +
image-processing safeguards). Task source: `docs/m9c3_3_dependency_remediation_task.md` (R1).

## 1. What was vulnerable

Pillow 12.3.0 had 39 advisories (pip-audit; 41 Trivy records), all fixed in
13.0.0. Pillow is used in one production module, `app/evidence/processing.py`,
reached only through `POST /api/v1/worker/jobs/{job_id}/evidence/uploads/{upload_id}/complete`
(an authenticated worker assigned to the job, while the job accepts evidence;
≤ 10 MiB by default). Customers never upload images.

The M10/R1 investigation classified every advisory against that code path:

| Class | Count | Advisories |
|---|---|---|
| **Reachable, confirmed locally** | 2 | CVE-2026-112399 / GHSA-5xm2-6676-qcp9 (APNG background disposal allocates the full canvas before the decompression-bomb check); PYSEC-2026-4342 / CVE-2026-96643 (repeated EXIF headers, quadratic or worse, reached through a PNG `eXIf` chunk and `ImageOps.exif_transpose`) |
| Not reachable while the code keeps its shape | 4 | PYSEC-2026-4332 / CVE-2026-112403 (JPEG decoder overflow; needs `draft()`/`thumbnail()`), PYSEC-2026-4339 (multi-frame stale storage), PYSEC-2026-4337 (MPO/DCX seek bomb), CVE-2026-96778 (JPEG encoder COM after ICC) |
| Not reachable | 33 | format not accepted (TIFF, GIF, PDF, EPS, BMP, …) or API not used (filters, fonts, transforms, TIFF/PDF save, …) |

Measured on Pillow 12.3.0 with synthetic, locally generated files (never against a server):

| Sample | Size | Pillow 12.3.0 result |
|---|---|---|
| APNG claiming 10000×10000, one 1×1 frame | 126 B | ≈ 383 MB committed, then rejected |
| APNG claiming 14000×14000 | 126 B | ≈ 750 MB committed, then rejected |
| PNG + 1 MB `eXIf` of repeated `Exif\0\0` headers | 1.0 MB | 6.4 s CPU, **accepted** |
| PNG + 2 MB `eXIf` of repeated headers | 2.0 MB | **136 s** CPU, **accepted** |

**Root cause.** Both are "work before the limit" bugs: Pillow allocated the
APNG canvas in `PngImageFile._open` before the decompression-bomb check ran,
and parsed attacker-sized metadata during the EXIF orientation step. Our own
`MAX_PIXELS` check and Pillow's bomb check both ran after `Image.open` had
already done the expensive work. Decoding also had no concurrency bound, so
several large decodes at once could exhaust the container's memory.

### Correction to the M9c.3.3 reachability note

`docs/m9c3_3_dependency_remediation_task.md` listed the JPEG decoder heap
overflow (CVE-2026-112403) as "plausibly reachable". It is **not**: it needs
`draft()`/`thumbnail()` downscaling, which this code never requests. The
JPEG comment/ICC write path is not reachable either (the re-encoded image
carries neither). The two advisories that were reachable are the APNG and
EXIF ones above.

## 2. Fix

### 2.1 Dependency

| | Before | After |
|---|---|---|
| `requirements.txt` | `pillow>=12,<13` | `pillow>=13,<14` |
| `constraints.txt` | `pillow==12.3.0` | `pillow==13.0.0` |

Pillow 13.0.0: released 2026-10-16, `Requires-Python >= 3.11`, no runtime
dependencies; manylinux and Windows wheels bundle libjpeg-turbo 3.2.0 and
zlib(-ng) 1.3.1, so the Dockerfile and OS packages are unchanged. No other
package changed (`pip freeze` differs in this one line; `pip check` clean;
`scripts/ci/check_constraints.py` consistent).

Pillow 13.0.0 alone already defeats both samples (APNG: ≈ 1 MB; repeated
EXIF headers: rejected in 0.01 s). The safeguards below make the limits
independent of Pillow internals.

### 2.2 Image-processing safeguards (`app/evidence/processing.py`)

**Pre-decode structural check (`_inspect`)**, on the raw bytes, before
`Image.open` — Pillow never opens a file that fails it:

| Check | PNG | JPEG | Result |
|---|---|---|---|
| Dimensions | `IHDR` must be the first chunk (13 bytes); width and height 1…2³¹−1 | every `SOFn` before the first scan; width and height ≥ 1 | invalid → `corrupted_image`; `width × height > 12,000,000` → `image_too_large` |
| Animation | any `acTL`, `fcTL` or `fdAT` chunk | (multi-frame MPO: still rejected by Pillow's `n_frames` check before any frame is decoded) | `animated_image` |
| Metadata (cumulative) | every chunk other than `IHDR`, `PLTE`, `IDAT`, `IEND`, `tRNS` (so `eXIf`, `tEXt`, `zTXt`, `iTXt`, `iCCP`, private chunks, …) | `APP0`–`APP15` and `COM` segments before the first scan (EXIF, XMP, ICC, IPTC, …) | total > 64 KiB → `image_too_large` |
| Structure | chunk walk to `IEND`; truncated chunk, missing `IEND`, length > 2³¹−1 | marker walk to `SOS`; truncated or short segments, `EOI` or `SOS` before a frame, non-marker bytes | `corrupted_image` |
| Work bound | ≤ 50,000 chunks | ≤ 1,000 segments | `corrupted_image` |

Metadata is never truncated: an image either stays within the budget (and is
processed exactly as before — orientation still applied, then all metadata
dropped) or is rejected. Every repeated block counts towards the total.

Existing rejection reasons are reused, so the database, the API contract and
the Worker App's messages are unchanged: the metadata limit uses
`image_too_large` ("The photo is too large. Take it again.").

**Limits**

| Constant | Value | Was |
|---|---|---|
| `MAX_PIXELS` | 12,000,000 (e.g. 4000×3000) | 40,000,000 |
| `MAX_METADATA_BYTES` | 65,536 (cumulative) | — |
| `MAX_CONCURRENT_DECODES` | 2 per API process | unbounded |
| `DECODE_SLOT_TIMEOUT_SECONDS` | 5 s | — |

The Worker App captures at `maxWidth/maxHeight 2560`, quality 85,
`requestFullMetadata: false` (`evidence_camera.dart`, read only, not
changed): at most ≈ 4.9 MP with minimal metadata, well inside both limits.
A full-resolution 12 MP phone image of 4032×3024 (12.19 MP) **is rejected**;
only a client that bypasses the Worker App's capture settings can send one.

### 2.3 Concurrency

- `decode_slot()` is a process-wide `threading.BoundedSemaphore(2)`.
- `complete_upload` takes the slot **before** reading the raw object from
  storage. A request waiting for a slot therefore holds no image bytes. Without this,
  the default AnyIO thread pool (40) × 10 MiB of waiting uploads could hold
  ≈ 400 MB.
- A request waits at most 5 s (the Worker App's request timeout is 10 s).
  It then gets **503** `{"reason": "evidence_processing_busy"}` with a
  generic message. No attempt is counted, nothing is written, the raw
  object is kept, and the client may retry.
- A waiting request cannot decode without a slot. The slot is released on
  every exit, including exceptions (context manager `finally`). The slot
  is re-entrant within a thread, so `process_image` inside the service does
  not take a second slot.
- Invalid images still return a recorded rejection. Unexpected decoder
  exceptions still return 503 `evidence_processing_failed` (fail closed,
  raw object kept). No exception text reaches the client.

## 3. Docker memory assessment

No deployed resource or IaC exists. The only sizing on record is the
planned staging Container App: **0.5 vCPU / 1 GiB, 0–1 replicas**
(`docs/phase2_9b_staging_assessment.md`). The Dockerfile sets no memory
limit and runs a single uvicorn process.

Measured in the R1 image (Linux, Python 3.12.15, Pillow 13.0.0) with
`docker run --memory 1g --memory-swap 1g --cpus 0.5`, using synthetic
images at exactly 12 MP:

| Measurement | Result |
|---|---|
| Idle API process (uvicorn, `/health` answered) | RSS ≈ 117 MB |
| One 12 MP decode, worst case (CMYK JPEG + EXIF rotation, RGBA PNG + rotation) | +≈ 165 MB peak; 0.7–1.2 s |
| 16 concurrent 12 MP uploads, limit 2 | max 2 in flight; process peak ≈ 550 MB; cgroup peak ≈ 552 MB |
| 4 concurrent, **no limit** | cgroup peak ≈ 819 MB |
| 8 concurrent, **no limit** | **OOM-killed** (exit 137, `OOMKilled=true`) |

Expected worst case with the limits: ≈ 117 MB idle + ≈ 445 MB decode working
set (two decodes plus allocator retention) ≈ **560 MB of 1 GiB**, leaving
≈ 450 MB for requests, database and SDK buffers. 12 MP with 2 concurrent
decodes is safe for a 1 GiB container. A 0.5 GiB container (the size of
the maintenance jobs, which do not decode images) would need
`MAX_CONCURRENT_DECODES = 1`.

## 4. Test evidence

- `tests/test_evidence_processing.py`: 21 → 100 tests. Covers:
  - the attack samples (APNG 10000² and 14000², repeated EXIF 250 KB / 1 MB / 2 MB; each rejected in < 0.5 s);
  - pre-check rejections proven to never call `Image.open`;
  - the metadata boundary (exactly 64 KiB accepted, +1 byte rejected, repeated small blocks summed, each PNG metadata chunk type);
  - all 8 EXIF orientations, and PNG `eXIf` orientation;
  - 12 MP boundary (4000×3000 accepted; 4000×3001, 4032×3024 and 3465² rejected), huge, zero and out-of-range dimensions;
  - malformed and truncated PNG/JPEG, invalid signatures;
  - CMYK, progressive, grayscale and 16-bit JPEG/PNG; palette PNG with and without transparency;
  - MPO multi-frame;
  - concurrency: max 2 in flight, release after exceptions, busy timeout without decoding, re-entrancy.
- `tests/test_evidence_raw_lifecycle.py`: +4 route-level tests (×2 with
  PostgreSQL):
  - busy → 503 with no storage read, no attempt and no audit row, then a retry verifies;
  - the three attack samples through the real HTTP route → `rejected/image_too_large`, quarantined.
- A mutation check (pre-check disabled in memory) makes 34 of the targeted tests fail.
- Authentication and ownership: the existing evidence lifecycle, access and authorization tests pass unchanged.
- Full suite results, scans and Docker verification: section 6.

## 5. Remaining limitations

- Decoding still runs in the API process. A future native decoder crash
  (memory corruption) would still take down that process. Pillow's CPU time
  per image is not time-limited, only bounded by the size limits. A separate
  image-processing service or subprocess with CPU/memory limits is the Owner's
  "future milestone" decision 7.
- The concurrency limit is per process. Running more uvicorn workers or
  replicas multiplies it; size each container for 2 decodes.
- Waiting requests still hold a thread and a database connection (with the
  upload row lock) for up to 5 s. Under sustained load, other requests can
  queue for the connection pool.
- GHSA-wqgw-9xfh-qf2g and GHSA-xcvg-w56q-r89m are listed in the 13.0.0
  release notes but were not published at the time of writing. The
  64 KiB metadata cap bounds the EXIF IFD input regardless.
- The pre-check is stricter than Pillow in two edge cases: junk bytes
  between JPEG segments, and PNGs with more than 64 KiB of private or
  text chunks. Both are rejected. Neither occurs with the Worker App's
  captures.
- Output JPEG bytes can differ from Pillow 12.3.0 for the same input (new
  libjpeg-turbo). No stored data exists yet. Duplicate detection also uses
  the source hash.

## 6. Verification results

All runs were local, with throwaway resources only (2026-11-09/10).

| Check | Result |
|---|---|
| `tests/test_evidence_processing.py` | 100 passed |
| Route-level R1 tests (`test_evidence_raw_lifecycle.py`) | pass on SQLite and PostgreSQL |
| `scripts/ci/check_constraints.py` | CONSISTENT (72 exact pins) |
| `scripts/ci/check_migrations_offline.py` | OK (head `0023_append_only_audit`) |
| `scripts/ci/check_config_profiles.py` | OK |
| `scripts/ci/check_migration_drift.py --expect-major 16` | NO DRIFT |
| **Full suite**, disposable PostgreSQL 16 (CI image digest) | **2,861 passed, 13 skipped, 0 failed** (2 h 09 min) |
| `scripts/ci/check_pg_coverage.py --min-tests 2700` | OK (skips: 10 live Azure, 1 contract fixtures, 2 dialect-specific) |
| `docker build` (Dockerfile unchanged) | OK; `ecohomely-api:r1`; Pillow 13.0.0, libjpeg-turbo 3.2.0, zlib 1.3.1, Python 3.12.15 |
| `scripts/ci/docker_smoke.sh` | RESULT: OK (1 existing warning: image Python 3.12.15 vs CI 3.12.4) |
| Attack samples in the Linux image (1 GiB, 0.5 vCPU) | APNG 10000², 14000², 6000² → `image_too_large`; APNG 3000² → `animated_image`; repeated EXIF 1 MB / 2 MB → `image_too_large`; each < 1 ms, no memory growth |
| pip-audit 2.10.1 (`security_scan.py --checks python-deps`) | **6** failing (was 45): certifi 1, pyasn1 4, pytest 1; **0 Pillow** |
| Trivy 0.76.1 (`--checks image`, `ecohomely-api:r1`) | **203** distinct advisories (was 244). Scanner tally by severity, fix available / no fix yet: CRITICAL 1/0 (was 6 critical), HIGH 8/47, MEDIUM 6/74, LOW 1/65, UNKNOWN 3/0. By package: Debian 194, pip 6, pyasn1 4, certifi 1. **0 Pillow** |

The overall scan still **FAILS**, by design, until R2–R5 (certifi, pyasn1,
pytest, base image) are done. R1 itself is cleared: no Pillow advisory
remains. The scan counts match the investigation's expectations exactly
(45 → 6, 244 → 203, CRITICAL 6 → 1). pip-audit's raw output lists certifi
and pytest twice (two advisory sources); the scanner de-duplicates them to 6.
