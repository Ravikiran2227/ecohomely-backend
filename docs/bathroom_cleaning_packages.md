# Bathroom Cleaning packages (Phase 8B-1)

Backend foundation only. **Not launched.** No customer can see or book
Bathroom Cleaning while `BATHROOM_CLEANING_CUSTOMER_ENABLED=false` (the
default). Do not enable it in any environment until the launch
prerequisites below are met.

## Not available yet

- **Operations:** Bathroom Cleaning is a package-only service
  (`app/packages/catalog.py`), deliberately **not** in
  `app/eligibility/catalog.py` `SERVICES`. Until a later cross-app phase adds
  it there (together with the Worker App), operations cannot validate its
  jobs (they would fail with `service_unknown`), assign its skill or
  qualification, see it in territory/workforce coverage, or dispatch it.
- **Worker App:** its checklist catalog has no bathroom templates, so a
  worker could not complete a bathroom job.
- **Management App:** no package or quantity visibility.
- **Content:** no customer descriptions, inclusions, exclusions or
  limitations are published (not approved). No prices, GST, payments, slots
  or photos.
- No skill or qualification is assigned and nothing is dispatched
  automatically.

## Catalog (code-defined, versioned)

| Package id | Version | Name | First unit | Additional unit | Max quantity |
|---|---|---|---|---|---|
| `bathroom-basic` | 1 | Basic Bathroom Cleaning | 60 min | — | 1 |
| `bathroom-full-deep` | 1 | Full Deep Bathroom Cleaning | 120 min | — | 1 |
| `bathroom-heavy-duty` | 1 | Heavy-Duty Bathroom Cleaning | 180 min | — | 1 |

Durations are **provisional and not operationally validated**. There is no
additional-unit duration until timed trials, so quantity is limited to 1.
A version never changes once defined: add a new version instead.

## Customer API (only when the flag is on)

- `GET /api/v1/customer/catalog` appends `{"id": "bathroom cleaning",
  "name": "Bathroom Cleaning"}` and a `packages` list (id, version,
  service_id, name, first_unit_minutes, additional_unit_minutes,
  maximum_quantity). With the flag off, `packages` is omitted and the
  response is unchanged.
- `POST /api/v1/customer/jobs` accepts, besides the unchanged Module 54
  request, a package request: `service_id`, `package_id`, `quantity`
  (strict integer), `scheduled_at`, `address`, `area`, `latitude`,
  `longitude`, `instructions`. `package_name` and
  `estimated_duration_minutes` are server-owned (sending them is
  `extra_forbidden`). A body with `package_id` is the package form; any
  other body is validated exactly as before (same errors).
- Duration = `first_unit_minutes + (quantity - 1) * additional_unit_minutes`,
  then the unchanged lead-time, horizon, 30–480 minute and same-local-date
  rules.
- Errors (422, `loc`/`msg`/`type`): `service_unknown`, `package_unknown`,
  `package_inactive`, `quantity_out_of_range`, `duration_out_of_range`, and
  `package_required` (the Module 54 form for a launched package service,
  also on `/api/v1/dev/customer/jobs`).
- Idempotency is unchanged: the fingerprint is of the client request; a
  replay returns the original job (also after deactivation or with the
  flag turned off); a different package or quantity under the same key is
  409.
- A package job's response adds `package_id`, `package_version` and
  `quantity`; a legacy job's response is unchanged.

## Jobs and migration `0014_job_package_fields`

Nullable `jobs.package_id`, `package_version`, `quantity` (all set or all
null; quantity ≥ 1). Legacy jobs keep them null; `package_name` and
`estimated_duration_minutes` stay the snapshot. Downgrade refuses while
package jobs exist unless run with `-x discard_job_package_fields=true`
(offline: always required).

## Checklists

A package job uses its booked version's template (`bathroom-*-v1`);
every other job keeps its category template. Titles are **provisional
internal titles** (Phase 8A-3), not approved for customers, with no
instructions. Surface-dependent tasks are optional items (left unticked with
a note); there is no blocked/not-applicable state. Evidence and confirmation
rules are unchanged.

## Launch prerequisites (not part of this phase)

Bathroom Cleaning added to `SERVICES` together with the Worker App
(service and checklist copies); Management App visibility; production
operations tooling; approved content, checklist titles and durations
(timed trials); worker skills and qualifications; safety procedures and an
escalation channel; approval to enable the flag.
