# M6 — Pincode service area (Visakhapatnam pilot)

**Status: framework implemented, ACTIVATION BLOCKED.** Enforcement is off
by default. There is no real configuration in this repository: no
Owner-approved pincode list, no Ops coverage evidence and no verified
boundary dataset exist yet. Do not enable enforcement, and do not create a
real config, until all three exist and the Owner has approved them.

## What it does

| Enforcement | Behaviour |
|---|---|
| `SERVICE_AREA_ENFORCEMENT_ENABLED=false` (default) | The config is never read. Customer booking is exactly as before M6. |
| `true` | At startup the config and boundary files are validated in full. **Any problem refuses startup, in every environment.** It never falls back to accepting everywhere. Then every NEW customer booking (`POST /api/v1/customer/jobs`, package or not, and the dev `/api/v1/dev/customer/jobs`) must have its pin inside an **enabled** pincode whose territory (by code) exists and is active. |

A rejected booking is a 422 in the existing error envelope; nothing is created:

```json
{"error": {"code": "validation", "message": "Request validation failed.",
  "details": [{"loc": ["body", "location"],
               "msg": "This location is outside the enabled service area.",
               "type": "area_not_serviceable"}]}}
```

The Customer App maps `area_not_serviceable` to the Owner-approved text:
*"We don't serve this location yet. ECOHOMELY Instant is currently
available in selected areas of Visakhapatnam."*

**Unchanged:**

- The booking request fields, the response and the database schema. There is no migration.
- `territory_id` on new jobs is still `null`; Operations assigns it and validates as before.
- A replay of an existing `Idempotency-Key` returns the original job before any check, even if the area has changed since.
- Every existing error (schema, service, package, schedule) is reported before the area check.
- Regular Services, the Worker App and the Ops routes.

**Logs:**

- Each rejection is logged with its reason and, where there is one, the pincode.
- Coordinates and addresses are never logged.
- An enabled pincode whose territory is missing or inactive is logged at ERROR. Ops must fix this: until they do, every booking in that pincode is refused.

## Settings

```
SERVICE_AREA_ENFORCEMENT_ENABLED=false     # keep false until activation is approved
SERVICE_AREA_CONFIG_PATH=                  # required when true; the reviewed config JSON
```

## Files (to be created only at activation)

```
config/service_areas/
  visakhapatnam_pilot.json            the Owner-approved pincode list
  boundaries/
    visakhapatnam_pilot.geojson       boundaries of the listed pincodes only
    SOURCE.md                         dataset, URL, licence, retrieval date, original file SHA-256, extraction steps
```

### Config JSON (`schema_version` 1)

Unknown keys are errors. Placeholders are shown in `<>`; never commit
placeholder or invented values.

```json
{
  "schema_version": 1,
  "city": "Visakhapatnam",
  "approved_by": "<Owner>",
  "approved_on": "<YYYY-MM-DD>",
  "boundaries": {
    "file": "boundaries/visakhapatnam_pilot.geojson",
    "sha256": "<sha256 of that file, lowercase hex>",
    "source": "<dataset name + version>",
    "licence": "<licence name>"
  },
  "pincodes": [
    {
      "pincode": "<6 digits, as a string>",
      "territory_code": "<service_territories.code>",
      "enabled": false,
      "verified_by": "<Ops>",
      "verified_on": "<YYYY-MM-DD>",
      "evidence_ref": "<coverage report / ticket>",
      "notes": ""
    }
  ]
}
```

**Startup checks** (`app/service_area/config.py`):

- The file is readable UTF-8 JSON, and `schema_version` is 1.
- `city`, `approved_by` and `approved_on` (a real date) are present.
- The boundary `source` and `licence` are present.
- `boundaries.file` is a relative path inside the config folder.
- The boundary file's SHA-256 equals `boundaries.sha256`.
- Each pincode is `^[1-9][0-9]{5}$`, as a string, with no duplicates.
- Each **enabled** entry has `territory_code` (at most 32 characters), `verified_by`, `verified_on` and `evidence_ref`, and exactly one valid boundary.
- At least one pincode is enabled. (The Ops report below loads without this rule, to check pincodes before they are enabled.)

A disabled entry may leave its territory, evidence and boundary empty while it waits.

### Boundary GeoJSON

- A `FeatureCollection`. Each `Feature` has `properties.pincode` (a 6-digit string) and a `Polygon` or `MultiPolygon` geometry. Holes are supported.
- Coordinates are WGS84, written as **`[longitude, latitude]`** (the GeoJSON order).
- Only listed pincodes may appear, and each at most once.
- Every outline must be closed, have at least 4 positions, use coordinates in range and enclose a non-zero area. Other properties are ignored.

**Edge rule:** a point exactly on a boundary (outer edge, vertex or hole edge) is inside. On the shared edge of two enabled pincodes, the lower pincode is used. Either way the booking is accepted only if that pincode's territory is active.

The boundaries must come from a documented dataset whose licence permits this use. Ops should review them on a map before approval: official pincode boundaries are approximate. **Synthetic or hand-drawn shapes must never be used for production.** The test suite's synthetic shapes (`tests/service_area_fixtures.py`, in the Atlantic Ocean) exist for tests only.

## Ops coverage report (read-only)

```
DATABASE_URL=<target database> python -m app.service_area.verify \
    --config config/service_areas/visakhapatnam_pilot.json \
    [--days 7] [--min-workers N] [--min-scheduled-days N] [--require-services cleaning,...]
```

For every listed pincode (enabled or not) the report gives:

- **Territory:** `active`, `inactive`, `missing` or `not_set`, with the territory's name.
- **Workers:** covering workers (active worker, active assignment and active territory, as in Module 31), split into employees and vendor workers.
- **Services:** for each catalog service, how many covering workers are eligible for it (Module 27).
- **Schedules:** how many of the next N local dates have at least one covering worker scheduled (Modules 34/35).

**Verdicts:** the thresholds are Owner decisions and have **no defaults**.
- With no thresholds, every verdict is `NOT_EVALUATED` (facts only).
- With thresholds, each pincode gets `PASS` or `FAIL`, with the reasons.

The output is JSON on stdout. It includes the config and boundary hashes; the database URL is never printed. The command writes nothing: the session is read-only on PostgreSQL and is always rolled back.

## Activation procedure (not started)

1. The Owner supplies the approved pincode list, with each pincode's territory code.
2. The boundary dataset is obtained from a documented source. The Owner confirms the licence. `SOURCE.md` is written and the hash recorded.
3. The config is created with every entry `enabled: false`. Ops runs the coverage report against the target environment with the Owner's thresholds.
4. For each pincode that PASSes, a reviewed change sets `enabled: true` with `verified_by`, `verified_on` and `evidence_ref`. **The Owner approves the change.**
5. Deploy. Set `SERVICE_AREA_CONFIG_PATH`, then `SERVICE_AREA_ENFORCEMENT_ENABLED=true`. Startup validates everything.
6. **Rollback:** set `SERVICE_AREA_ENFORCEMENT_ENABLED=false` and restart. Booking returns to the pre-M6 behaviour.

## Open Owner inputs

- The pincode list and its territory codes.
- Coverage thresholds (minimum workers, days ahead, required services).
- The boundary dataset and its licence. A likely source is the Department of Posts pincode boundary data on data.gov.in. Its licence, how current it is and how accurate it is for Visakhapatnam have not been checked.
- Whether any pincode should be limited to certain services. Not implemented: every launched service is allowed in an enabled pincode.
- Whether to offer a contact or waitlist option on rejection. Not implemented: the message only.

## Tests

| File | Covers |
|---|---|
| `tests/test_service_area_geometry.py` | Inside, outside, edges, vertices, holes, multi-piece areas, latitude/longitude order, invalid shapes. |
| `tests/test_service_area_config.py` | Every config error; off by default; off never reads the file; on refuses startup in development, test and production. |
| `tests/test_service_area_booking.py` | Off is unchanged; inside and edge pins accepted; outside, hole, disabled, swapped and missing/inactive-territory pins refused with nothing written; package and dev routes; existing errors first; replays; no location in logs. |
| `tests/test_service_area_verify.py` | Report facts, threshold verdicts, read-only, no URL in output. |
