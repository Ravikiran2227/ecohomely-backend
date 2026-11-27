# Workforce Coverage Decision Intelligence (Module 33)

## Purpose

A read-only operations layer that says, for each territory and catalog
service, how strong the workforce coverage is and — when it is weak — why.
It explains; it never recommends an action. It does not assign workers,
create offers, change jobs, change ranking or write audit events.

Code: `app/territories/intelligence.py` (`CoverageIntelligenceService`),
routes in `app/territories/router.py`.

## Three separate layers

| Layer | Meaning | Source |
|---|---|---|
| Structural | active worker + active territory + active worker-territory assignment | `TerritoryCoverageService` (Module 31) |
| Service-capable (`eligible`) | structural + active service skill + approved qualification (Module 27 rule) | `TerritoryCoverageService` |
| Currently dispatchable | the existing dispatch evaluation finds no exclusion reason (availability, capacity, every other rule) | `DispatchService.evaluate_candidates` (the same code dispatch uses) |

A territory can be service-capable without being currently dispatchable
(e.g. every qualified worker is unavailable or at capacity). These are
never collapsed into one flag.

## Labels

These are reporting labels only — not job statuses, not stored.

**`status`** — the deepest gap, checked in this order:

| Label | When |
|---|---|
| `NO_TERRITORY_WORKFORCE` | no structural worker |
| `NO_SERVICE_SKILL` | structural workers exist; none has an active skill for the service (no skill, or an inactive one) |
| `TRAINING_OR_QUALIFICATION_GAP` | at least one structural worker has an active skill, but nobody has an approved qualification (`training_required`) |
| `STRUCTURAL_COVERAGE_ONLY` | service-capable workers exist; none is currently dispatchable |
| `CURRENTLY_DISPATCHABLE` | at least one worker is currently dispatchable |

**`workforce_coverage`** — which workforce source gives service-capable
coverage: `BOTH_WORKFORCE_SOURCES_COVERED`, `EMPLOYEE_ONLY_COVERAGE`,
`VENDOR_ONLY_COVERAGE`, or `null` when neither does. A fact, not a verdict.

## Gap reasons

`reason_counts` counts the **existing** dispatch exclusion reasons
(`ExclusionReason`) over the workers actively assigned to the territory
(an active territory), inactive workers included. Only reasons the dispatch
evaluation already produces appear: `worker_inactive`, `not_eligible` (no
skill), `skill_inactive`, `training_required`, `availability_not_set`,
`unavailable`, `capacity_not_set`, `at_capacity`. No reason is invented;
`previously_offered` and `workforce_type_not_requested` never appear (there
is no job and no workforce request).

`reasons` are plain-language statements built from the label and the
counts, for example:

- "No active workforce covers this territory."
- "Active workforce covers this territory, but none has an active Plumbing skill."
- "1 worker(s) have an active Plumbing skill but no approved qualification."
- "1 qualified worker(s) cover Cleaning here, but none is currently dispatchable."
- "1 assigned worker(s) are unavailable or on break."
- "Employee coverage exists but no employee worker is currently dispatchable."

## Workforce segmentation

Workforce type is read from the worker record (`employee`,
`vendor_worker`). Every result has counts split into `workers`,
`employees`, `vendors` per layer, and `workforce.{type}` with that
segment's own `status` and counts. Both sources are first-class: no
preference, ratio or target is applied.

`?workforce_type=` restricts the status, counts, reasons and `workforce`
to that segment. `workforce_coverage` is always about both sources.

## API

Dev auth only, `dev-operations:<id>` token; workers, customers and quality
get 403, no token 401. Unknown territory or service: 404. Invalid
`workforce_type` or `status`: 422.

| Endpoint | Filters |
|---|---|
| `GET /api/v1/dev/operations/coverage-intelligence` | `territory_id`, `service_id`, `workforce_type`, `status` |
| `GET /api/v1/dev/operations/territories/{territory_id}/coverage-intelligence` | `service_id`, `workforce_type`, `status` |
| `GET /api/v1/dev/operations/territories/{territory_id}/services/{service_id}/coverage-intelligence` | `workforce_type` |

`status` matches either label. Lists cover active territories (or the
territory given, active or not) × catalog services, ordered deepest gap
first (the `status` order above), then territory code, then catalog order —
the order to investigate in.

Example — `GET .../territories/t-mdw/services/cleaning/coverage-intelligence`
with one approved employee who is unavailable:

```json
{
  "territory_id": "t-mdw",
  "territory_name": "Madhurawada",
  "territory_code": "MDW",
  "territory_active": true,
  "service_id": "cleaning",
  "service_name": "Cleaning",
  "status": "STRUCTURAL_COVERAGE_ONLY",
  "workforce_coverage": "EMPLOYEE_ONLY_COVERAGE",
  "structural": {"workers": 1, "employees": 1, "vendors": 0},
  "eligible": {"workers": 1, "employees": 1, "vendors": 0},
  "currently_dispatchable": {"workers": 0, "employees": 0, "vendors": 0},
  "reason_counts": {"unavailable": 1},
  "workforce": {
    "employee": {"status": "STRUCTURAL_COVERAGE_ONLY", "structural": 1, "eligible": 1, "currently_dispatchable": 0},
    "vendor_worker": {"status": "NO_TERRITORY_WORKFORCE", "structural": 0, "eligible": 0, "currently_dispatchable": 0}
  },
  "reasons": [
    "1 qualified worker(s) cover Cleaning here, but none is currently dispatchable.",
    "1 assigned worker(s) are unavailable or on break.",
    "Employee coverage exists but no employee worker is currently dispatchable."
  ]
}
```

## Non-goals

No recommendations or instructions, no automatic assignment or dispatch,
no ranking change, no workforce preference or ratio, no stored or cached
coverage, no migration, no audit events, no notifications, no Flutter
changes.

## Known limitations

- Current dispatchability has no job, so job-specific exclusions
  (`previously_offered`) do not apply.
- Every catalog service is reported for every territory (the catalog has
  no active/inactive flag); there is no notion of which services a
  territory is meant to offer.
- The dispatch evaluation runs once per territory × service; it is not
  shared across combinations.
- Labels assume the two existing workforce types.
