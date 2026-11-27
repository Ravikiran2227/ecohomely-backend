# Operations Job Read API (Module 47A)

**Read-only Operations visibility of jobs and their complete history. These
endpoints only read: they never reconcile, expire, dispatch, assign,
transition or record anything.**

Code:

- `app/jobs/operations_router.py` — new;
- `app/main.py` — mounts it with the other dev/operations routers.

Tests: `tests/test_operations_job_read_api.py`. No model, table,
migration, status or event type added.

## 1. Endpoints

| Method | Path | Returns |
|---|---|---|
| GET | `/api/v1/dev/operations/jobs` | a page of jobs |
| GET | `/api/v1/dev/operations/jobs/{job_id}` | one job |
| GET | `/api/v1/dev/operations/jobs/{job_id}/events` | the job's complete event history |

They are mounted only when dev auth is active, like every
`/dev/operations` route. This does not clash with the existing
`PUT /dev/operations/jobs/{job_id}/territory` (Module 30), which uses a
different method.

## 2. Authorization

The existing `OperationsActor` (`dev-operations:<operator_id>` bearer token)
is required:

| Caller | Result |
|---|---|
| operations | 200 |
| worker token, including the job's own worker | 403 `forbidden` |
| customer token, including the job's customer | 403 `forbidden` |
| quality reviewer | 403 `forbidden` |
| no token / unrecognised token | 401 `unauthorized` |

## 3. Query parameters (list only)

| Param | Type | Default | Rules |
|---|---|---|---|
| `limit` | int | 50 | 1–100 (`MAX_LIMIT`) |
| `offset` | int | 0 | ≥ 0 |
| `status` | job status | none | one of the backend's exact `JobStatus` values (`ready_for_dispatch`, `offered`, …) |
| `territory_id` | string | none | 1–64 characters |

Invalid values (for example `limit=0`, `limit=101`, `offset=-1`,
`status=cancelled`, or an upper-case status) return the normal 422
`validation` error. No status is normalised or reinterpreted.

## 4. Pagination

Pagination uses offset and limit, applied **in the database**: one
`COUNT(*)` with the same filters, then one page query with
`ORDER BY … LIMIT … OFFSET`. The assigned worker is joined into the page
query (the existing eager relationship), so there are no per-job queries.

- `total` is the number of jobs matching the filters, across all pages.
- `has_more` is `offset + len(items) < total`.
- An offset past the end returns `items: []`, `has_more: false`.

Offset pages can shift if jobs are created between page requests. This is
accepted for this foundation.

## 5. Filters

`status` and `territory_id` are optional and can be combined (AND). An
unknown `territory_id` matches nothing; that is an empty page, not a 404.
There are no other filters and no search.

## 6. Ordering

`created_at DESC, id DESC`: newest first, with ties broken by id. It is
deterministic. Users cannot change the sort order.

## 7. Response shape

Job (list items and detail): the **existing `JobResponse`**, unchanged,
plus `territory_id`. That is an existing `jobs` column, Operations-only
since Module 30.

```json
{
  "id": "job-1002",
  "assigned_worker_id": "w-2002",
  "assigned_workforce_type": "employee",
  "customer_name": "Arjun Nair",
  "service_category": "Electrical",
  "package_name": "Fan & Switchboard Repair",
  "instructions": "Check the tripping main switch too.",
  "address": "45 Palm Grove Apartments",
  "area": "Indiranagar",
  "latitude": 12.9719,
  "longitude": 77.6412,
  "scheduled_at": "2026-10-08T10:00:00+00:00",
  "estimated_duration_minutes": 90,
  "priority": "high",
  "status": "assigned",
  "created_at": "…+00:00",
  "updated_at": "…+00:00",
  "territory_id": null
}
```

- `assigned_workforce_type` comes from the assigned worker (null when
  unassigned).
- Timestamps are UTC ISO-8601 with an explicit offset.
- Nothing calculated is added: no dispatchability, eligibility, capacity,
  candidates or metrics.

List:

```json
{"items": [<job>, …], "limit": 50, "offset": 0, "total": 5, "has_more": false}
```

Events: the **existing `JobEventListResponse` / `JobEventResponse`**.

```json
{"items": [{"id": 1, "job_id": "job-x", "event_type": "offered",
            "from_status": "ready_for_dispatch", "to_status": "offered",
            "actor_type": "system", "actor_id": null,
            "created_at": "…+00:00", "metadata": {"offer_id": "…", "worker_id": "…", "requested_by": "ops-1"}}]}
```

Event types, actor types and statuses are the existing ones. Events that
don't change status have null `from_status` / `to_status`.

## 8. Errors

The existing envelope `{"error": {"code", "message", "details"}}`:

| Case | Status | Code / message |
|---|---|---|
| unknown job (detail or events) | 404 | `not_found` / "Job not found." |
| invalid query parameter | 422 | `validation` / "Request validation failed." |
| no / invalid token | 401 | `unauthorized` |
| non-operations principal | 403 | `forbidden` |
| database down | 503 | `unavailable` |

## 9. Event ordering and completeness

Events are ordered oldest first (`created_at`, then insertion order), via
the existing `events_for`.

The history is **complete**. Unlike `GET /worker/jobs/{id}/events`, which
hides events of other workers' offers and releases, the Operations view
hides nothing. A re-dispatched job shows every offer, rejection,
expiry-reopen, release and acceptance, for every worker. A job with no
events returns `{"items": []}`.

## 10. Read-only guarantee

The routes call only `select` queries, `load_job` (`db.get`) and
`events_for`.

They do **not** call:

- `DispatchService.reconcile` or `preview` (the dispatch preview is
  deliberately not reused);
- `expire_due_offers*` (lazy expiry);
- transitions or `compare_and_set`;
- assignment, schedule, availability or capacity code;
- `record_job_event`.

No locks are taken.

Tests prove it:

- every SQL statement executed by each endpoint is a `SELECT`, and full
  table snapshots (jobs, offers, events, workers, schedules) are identical
  before and after;
- with the clock moved past the seeded offers' expiry, all three endpoints
  leave those due offers `pending` and write no event. As a control, the
  existing worker offer list (a lazy-expiry path) does expire them;
- job status, assignment and `updated_at` are unchanged after repeated
  reads;
- **negative control:** a lazy expiry deliberately injected into the list
  endpoint makes the read-only tests fail.

The request session still ends with the standard `commit()` of `get_db`.
With only reads, it commits nothing.

## 11. Limitations

- Offset pagination: rows can shift between pages if jobs are created
  meanwhile.
- No index on `jobs.created_at`. Ordering is fine for current volumes; an
  index would be a later migration if needed.
- Only `status` and `territory_id` filters exist. There is no date range,
  worker, workforce, priority or text search.
- Like all Operations routes, these are dev/operations routes, available
  only with dev auth.
- Offers are not included. A job's current or past offers have no
  Operations read endpoint yet.
- The events endpoint is not paginated. Histories are short; it is bounded
  by one job.

## 12. Intentionally excluded

- Any write.
- Calculated fields: dispatchability, schedule or capacity eligibility,
  candidate counts, recommendations.
- User-controlled sorting.
- Offers / checklist / evidence / customer confirmation / quality review
  for Operations.
- Production authentication, and promotion out of `/dev`.
- Any change to dispatch (Module 45 locking, ranking, offers), acceptance,
  release, schedules, the Worker App, the Customer App or the Management
  App.
