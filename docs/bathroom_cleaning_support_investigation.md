# Bathroom Cleaning: full-support investigation

Status: **investigation only.** Nothing was changed. `bathroom_cleaning_customer_enabled`
stays `False` (`app/core/config.py:73`), and no code, config or flag was touched.
Date: 2026-11-11. Builds on `docs/bathroom_cleaning_packages.md` (Phase 8B-1).

## 1. Summary

The customer half of Bathroom Cleaning already exists behind the flag. That covers the
versioned package catalog, provisional durations, provisional placeholder prices, package
booking, quote, price freeze, package checklists on the server, and re-clean reuse. The
operations half does not exist. Every operations, worker and admin path is keyed on one
four-entry registry, `app/eligibility/catalog.py:6-11` `SERVICES`, and Bathroom Cleaning
is deliberately left out of it. A booked package job therefore fails Operations validation
with `service_unknown` (`app/customers/service.py:399-400`). It cannot have a skill or
qualification written for it (`app/eligibility/service.py:101-105`), it does not appear in
territory coverage or intelligence, and it never reaches dispatch.

Adding `"bathroom cleaning"` to `SERVICES` would mostly work for dispatch. Matching is
already generic: it goes from service category to service id to skill and qualification
(`app/eligibility/service.py:53-60`, `app/dispatch/service.py:250-265`), and capacity is a
job count that ignores the service (`app/availability/service.py:92-103`). **But it is not
safe on its own.** `SERVICES` is also the customer catalog and the legacy-form allow-list
(see Risk R1), so the change would publish Bathroom Cleaning to customers with the flag off.
The main backend change is to split "services operations can run" from "services customers
can see or book by free text". After that, most of the remaining work is content and Owner
decisions, not code.

## 2. Per-layer gap table

Effort: S = under a day, M = 1–3 days, L = over 3 days or cross-app with Owner dependencies.

### 2.1 Backend (`instant/ecohomely_backend`)

| Area | What exists | What's missing for Bathroom Cleaning | Effort |
|---|---|---|---|
| Service registry | `SERVICES` holds 4 services (`app/eligibility/catalog.py:6-11`). Package-only `PACKAGE_SERVICES = {"bathroom cleaning": ...}` (`app/packages/catalog.py:22-24`). The flag gates it in `launched_package_services` (`app/packages/catalog.py:91-93`). | An "operable services" registry, or a separate set for package services, that eligibility, training, coverage, dispatch and Ops validation read. It must not change the customer catalog or the legacy booking form (R1). Tests that pin the split must be updated: `tests/test_package_catalog.py:48-49`, `tests/test_customer_package_booking.py:112`, `tests/test_coverage_intelligence.py:246`. | M |
| Customer catalog | `GET /customer/catalog` lists `{**SERVICES, **launched}` (`app/customers/customer_router.py:171`) and adds `packages` only when the flag is on (`:163-167`). | Nothing new. It must keep working unchanged after the registry split. | S (regression only) |
| Package catalog / durations | Three v1 packages: 60 / 120 / 180 min first unit, no additional unit, max quantity 1 (`app/packages/catalog.py:41-51`). The durations are labelled "PROVISIONAL… NOT operationally validated" (`:41-43`). `duration_minutes` is at `:81-88`. | Owner-validated durations from timed trials, published as **new versions** (v2). Versions are immutable (`:12-13`). If multi-bathroom bookings are wanted, an additional-unit duration is also needed. | S code / Owner-blocked |
| Price book / GST | Placeholder prices 49,900 / 99,900 / 149,900 paise, `status="provisional"` (`app/pricing/price_book.py:40-45`), `PRICE_BOOK_VERSION = "instant-v1"` (`:25`). GST comes from `INSTANT_GST_RATE_BPS`, default 1800 (`app/core/config.py:154`). Production refuses pricing while any price is provisional (`app/core/config.py:260-265`). | Owner-final prices entered as `status="final"` for the exact package versions, and a bump of `PRICE_BOOK_VERSION`. Confirmation of the GST rate and treatment (the SAC/HSN classification is not modelled anywhere). Additional-unit prices if quantity goes above 1. **No prices are proposed here.** | S code / Owner-blocked |
| Booking validation | Package form: `service_unknown` / `package_unknown` / `package_inactive` / `quantity_out_of_range` / `duration_out_of_range` (`app/customers/service.py:240-254`). The legacy form is `package_required` for a launched package service (`:194-197`). `check_new_request` checks `SERVICES` (`:136-137`). | Keep `check_new_request` limited to free-text services, so Bathroom Cleaning must not pass the legacy form once it is operable (R1). | S |
| Ops validation (`service_unknown`) | `validation_failures` rejects any job whose `service_id_for(service_category)` is not in `SERVICES` (`app/customers/service.py:382-400`). Re-clean reuses the same checks (`app/reclean/service.py:33,50`). The admin label for this is "Cannot be fixed from Management". | Accept operable package services here: read the operable registry from the first row. The job's stored `service_category` is `"Bathroom Cleaning"` (`app/customers/service.py:267`), so `service_id_for` already yields `"bathroom cleaning"`. | S |
| Worker skills / qualifications | No database constraint on `service_id`; it is `String(100)` (`app/eligibility/models.py:54,69`). Writes are blocked by `require_known_service` (`app/eligibility/service.py:101-105`), which is called from `app/eligibility/router.py:136,172,182`. `worker_eligibility` iterates `SERVICES` (`app/eligibility/service.py:95`). | The registry change only. The eligibility rule (`:53-89`) is generic. An Owner decision is needed on whether existing `cleaning` skills carry over or a separate skill is required (O5). | S |
| Training / qualification gate | `COURSES` has 4 entries, and only cleaning, electrical and AC have a required course (`app/training/catalog.py:18-23`). The gate is `required_courses_for` (`:26-27`; used at `app/training/service.py:120,127`). | A `course-bathroom-cleaning-sop` entry (required) that mirrors the Worker App course id, plus approved course content (O5). Plumbing currently has no course, which is a precedent if the Owner chooses "no course". | S code / M content |
| Territories / coverage / intelligence | Coverage evaluates eligibility for every service in `SERVICES` (`app/territories/coverage.py:113-118`). Workforce preview runs `require_known_service` and dispatch (`:151-166`). Intelligence iterates `SERVICES` (`app/territories/intelligence.py:149-174`). Service-area verification rejects unknown `require_services` (`app/service_area/verify.py:97-99`). | The registry change only. Coverage grows by one service per territory, so admin fixtures and tests that assume 4 need updating. | S |
| Capacity / duration in dispatch | Capacity is a job-count ceiling and ignores the service (`app/availability/service.py:92-103`). Schedule coverage uses the job's `scheduled_at` plus `estimated_duration_minutes` window (`app/dispatch/service.py:241-248,278-279`). | None structurally. The 180-min Heavy-Duty package needs a long free window, so check real worker schedules (R5). | — |
| Dispatch matching | `evaluate_candidates(service_category, …)` → `eligibility_for` (`app/dispatch/service.py:250-265`). Ranking is service-agnostic (`app/dispatch/ranking.py:28`). | Nothing beyond the registry and skills. Dispatch is still manual (known gap; see the workspace notes on dispatch). | — |
| Checklists | Server package templates `bathroom-{basic,full-deep,heavy-duty}-v1` with 16 items `bath-01..bath-16` (`app/jobs/checklist_catalog.py:67-102`). They are labelled "PROVISIONAL INTERNAL titles… no instructions" (`:57-64`). Templates are selected by package version (`:115-125`). Required-item enforcement is at `app/jobs/completion.py:89-108`. | Owner-approved titles, instructions and required flags, published as new template versions (for example `bathroom-*-v2`) referenced by new package versions. There is no "not applicable / blocked" state; optional items are the workaround (`:62-63`). | S code / Owner-blocked |
| Evidence | Service-agnostic: at least one `before` and one `after` (`app/jobs/completion.py:46,135-161`), with `EvidenceType` before/after/other (`app/jobs/enums.py:52-55`). | If the Owner wants per-surface or per-package evidence (for example toilet, shower and floor after photos), there is no per-service evidence rule today. That would be new logic: a per-package minimum count or required tags. Otherwise nothing. | none / M if per-package rules |
| Quality review / re-clean | Generic: the packet shows `service_category` and `package_name` (`app/quality/router.py:89-107`). The issue types are generic (`app/jobs/enums.py:70-75`). Re-clean copies the package version and checks it still exists unchanged (`app/reclean/service.py:21-28,92-98`). | Possibly a reviewer rubric for bathroom work. None exists for any service. Old package versions must never be deleted, or re-cleans of them break. | none / M if rubric |
| Worker payout | The offer `payout` is `None` until a payout rule exists (`app/offers/schemas.py:33,42`). | A per-package payout rule (Owner input). This is not specific to Bathroom Cleaning, but it blocks a real launch. | Owner-blocked |
| Config / flag | Flag at `app/core/config.py:70-73`, reported at `app/core/config_check.py:147`. The contract scenario turns it on for tests only (`tests/contract/scenario.py:81,208-209`). | None until launch approval. | — |

### 2.2 Worker app (`instant/worker/ecohomely_worker`)

| Area | What exists | What's missing | Effort |
|---|---|---|---|
| Service list | `MockServiceCatalog.services` has 4 entries (`lib/features/eligibility/data/models/service_reference.dart:25-30`). `findByName` matches on lower-cased id (`:36-42`). | Add `ServiceReference(id: 'bathroom cleaning', name: 'Bathroom Cleaning')`. Until then, the job-details eligibility row is silently hidden for bathroom jobs (`lib/features/jobs/presentation/screens/job_details_screen.dart:245-249`). | S |
| Eligibility (remote) | Backend-fed: `GET /worker/eligibility` returns `service_id`/`service_name` (`lib/features/eligibility/data/repositories/remote_service_eligibility_repository.dart:27-43,53-64`). | Nothing. It appears automatically once the backend registry includes it. The mock repo uses `MockServiceCatalog` (`mock_service_eligibility_repository.dart:29`). | — |
| Checklists | Remote: items come from `GET /worker/jobs/{id}/checklist`, so server package templates are used (`lib/features/jobs/data/repositories/remote_checklist_repository.dart:12-14`). Mock: `ChecklistCatalog` keyed by category, with no bathroom templates; unknown categories fall back to generic (`lib/features/jobs/data/mock/checklist_catalog.dart:13-16,28-93`). | Mirror the approved bathroom templates in `ChecklistCatalog`, keyed by package template, since mock mode has no `package_id` on `Job`. Keep in sync with `app/jobs/checklist_catalog.py:1-3`. | S–M |
| Training / courses | Course list and content are **local mocks even in remote mode** (`lib/app/app.dart:427-437`). There are 4 courses (`lib/features/training/data/repositories/mock_training_course_repository.dart:12-48`) and content in `mock_training_content_repository.dart:9-74`. | A bathroom SOP course with approved steps and content (O5), with an id equal to the backend `COURSES` entry. Course tiles fall back to the raw service id until the catalog is updated (`training_assignment_tile.dart:46`, `training_detail_screen.dart:88`). | M (content-bound) |
| Job / offer display | Jobs parse `service_category` and `package_name` (`lib/features/jobs/data/repositories/job_api_mapping.dart:58-59`). Offers parse `package_name` (`lib/features/job_offers/data/models/offer_job_summary.dart:91`). No `package_id` or `quantity`. | Fine while quantity is 1. Show quantity once more than one unit is allowed. | S (later) |
| Tests | `test/features/eligibility/eligibility_models_test.dart:126-135` pins the catalog. | Update with the catalog. | S |

### 2.3 Admin app (`dashbord/ecohomely-admin`)

| Area | What exists | What's missing | Effort |
|---|---|---|---|
| Service list | `SERVICES` mirror with 4 entries (`app/workforce/api.ts:23-28`). It is used by the skills form (`app/workforce/WorkerSetupSections.tsx:171,329`) and coverage (`app/routes/coverage.tsx:50,362`). | Add `bathroom cleaning`. | S |
| Course list | `COURSES` mirror (`app/workforce/api.ts:31-36`), used at `WorkerSetupSections.tsx:976,1014`. | Add the bathroom course id. | S |
| Vocabulary tests | `tests/backend-vocabularies.test.ts:67-75` explicitly asserts that `bathroom cleaning` is **not** in `SERVICES`. `:129-137` checks it against the territory contract fixture. | Flip the assertion and re-record the fixture. | S |
| Validation UI | `service_unknown` → "Service not in catalog / Cannot be fixed from Management" (`app/jobs/intake.ts:129`). | No change. The error disappears once the backend accepts the service. | — |
| Package visibility | Shows `package_name` only (`app/jobs/api.ts:19`, `app/routes/job-detail.tsx:108`, `app/routes/dispatch-queue.tsx:134`, `app/routes/quality-review.tsx:237`). There is a frozen `price` (`app/jobs/api.ts:40-55`). | Show `package_id`/`package_version`/`quantity` if Ops needs them, for example to tell Basic and Heavy-Duty apart beyond the name. | S |

### 2.4 Customer app (`instant/customer/ecohomely_customer`)

| Area | What exists | What's missing | Effort |
|---|---|---|---|
| Catalog / packages | Parses `packages` (`lib/features/new_booking/data/models/booking_catalog.dart:129-182`). Backend packages take precedence over temporary options (`lib/features/new_booking/data/package_choices.dart:10-19`). | — | — |
| Pricing display | `PackagePrice` with a `provisional`/`final` status (`lib/features/new_booking/data/models/package_price.dart:9-13,134-135`). It shows an "Estimated price" note while provisional (`:69`). Remote quote repo exists. | — (shows final prices once the backend has them). | — |
| Mock data | Sample bathroom packages in `mock_catalog_repository.dart:6,20-59`. | — | — |
| Content | No descriptions, inclusions, exclusions or limitations (not approved; `docs/bathroom_cleaning_packages.md`). | Approved customer copy, and probably a package-details UI to show it. | M (content-bound) |
| Vocabulary overlap | The temporary Cleaning options include **"Bathroom Deep Clean" 90 min** (`lib/features/new_booking/data/temporary_package_options.dart:53`). | Owner decision: retire or rename it once the real service launches (R3). | S |

## 3. Owner inputs required

None of these may be invented. Each one blocks the step shown.

| # | Input | Blocks | Current state |
|---|---|---|---|
| O1 | **Final prices** per package version (paise, excluding GST), and additional-unit prices if quantity goes above 1 | Pricing in production (`app/core/config.py:260-265`) | Provisional placeholders only (`app/pricing/price_book.py:40-45`) |
| O2 | **GST** rate and treatment for this service (confirm or replace 18% `INSTANT_GST_RATE_BPS`), and invoice classification | Pricing / payments | Default 1800 bps (`app/core/config.py:154`) |
| O3 | **Durations** from timed trials per package, plus an additional-unit duration (or confirm quantity stays 1) | Package v2 | 60/120/180 provisional (`app/packages/catalog.py:41-51`) |
| O4 | **Checklist**: approved titles, instructions, required vs optional per package, and handling of surfaces that don't apply | Checklist v2 (backend and Worker App) | 16 provisional internal items (`app/jobs/checklist_catalog.py:67-102`) |
| O5 | **Worker qualification**: a separate skill or reuse of `cleaning`; minimum skill level; required course (yes/no); course content; chemical-safety requirement (the existing optional course is `course-chemical-safety`, `app/training/catalog.py:22`) | Skills, training, dispatch | None |
| O6 | **Evidence**: minimum photos, required areas (toilet, basin, shower, floor), before/after per area or overall | Evidence rule (only if stricter than before+after) | Generic before+after (`app/jobs/completion.py:46`) |
| O7 | **Safety procedures** and escalation (chemicals, ventilation, slippery floors, mould, damaged fixtures) | Launch | Listed as a prerequisite in `docs/bathroom_cleaning_packages.md` |
| O8 | **Customer content**: descriptions, inclusions, exclusions, limitations | Customer launch | Not approved |
| O9 | **Worker payout** per package | Real launch | `payout=None` (`app/offers/schemas.py:42`) |
| O10 | **Quality rubric / re-clean criteria** for bathrooms (optional) | Quality review consistency | Generic |
| O11 | The fate of the Cleaning temporary option **"Bathroom Deep Clean"** | Avoiding a duplicate offering | Present (`temporary_package_options.dart:53`) |
| O12 | **Launch approval**: environments and territories | Turning on the flag | Off |

## 4. Suggested implementation order

1. **Collect Owner inputs O3–O5 first.** Durations, checklist and qualification determine
   the package and checklist versions. Prices (O1/O2) can follow, but must come before any
   production pricing.
2. **Backend registry split.** Introduce an operable-services set (SERVICES plus operable
   package services) for eligibility, training, coverage, intelligence, service-area verify
   and Ops validation. Leave the customer catalog and `check_new_request` on the free-text
   set. Add regression tests showing that with the flag off the catalog is unchanged and the
   legacy form still returns `service_unknown`.
3. **Backend content versions.** Add package v2 (validated durations) → checklist
   `bathroom-*-v2` (approved items) → price entries `final` for v2 and a
   `PRICE_BOOK_VERSION` bump → `COURSES` bathroom entry. Keep all v1 definitions so that
   existing jobs and re-cleans still resolve.
4. **Optional backend rules:** per-package evidence minimums (O6) and a payout rule (O9).
5. **Worker app.** Update `MockServiceCatalog`, the training course and content,
   `ChecklistCatalog` mirrors, and tests.
6. **Admin app.** Update `SERVICES`/`COURSES` mirrors, flip the vocabulary test, re-record
   the contract fixtures, and optionally show package fields.
7. **Ops dry run in staging with the flag still off.** Create skills and qualifications for
   pilot workers. Use the dev or contract path to book package jobs and run validate →
   dispatch → checklist → evidence → quality review → re-clean end to end.
8. **Customer app content** (O8), and the decision on "Bathroom Deep Clean" (O11).
9. **Launch decision (O12).** Only then enable the flag per environment. This step is not
   part of this investigation.

## 5. Risks

- **R1: catalog leak through the shared registry (high).** `SERVICES` is reused by the
  customer catalog (`app/customers/customer_router.py:171`) and by the legacy free-text
  booking check (`app/customers/service.py:136`). Adding `"bathroom cleaning"` there would
  list Bathroom Cleaning to every customer **with the flag off**. It would also let
  customers book it through the Module 54 form with an arbitrary `package_name` and
  duration, because `package_required` only fires when the flag is on (`:194-197`). The
  registries must be split first.
- **R2: three-way sync drift.** Each app keeps a hand-maintained mirror with "keep in sync"
  comments: backend (`app/eligibility/catalog.py:1-4`, `app/training/catalog.py:1-3`,
  `app/jobs/checklist_catalog.py:1-3`), Worker (`service_reference.dart`,
  `mock_training_course_repository.dart`, `checklist_catalog.dart`) and Admin
  (`app/workforce/api.ts:16-36`). A partial rollout gives hidden UI rows or raw-id labels.
  The Worker training course list stays local even in remote mode (`lib/app/app.dart:427-437`).
- **R3: duplicate offering.** "Bathroom Deep Clean" under Cleaning and Bathroom Cleaning
  packages would coexist. That creates customer confusion and makes skills ambiguous (a
  `cleaning` worker can already be dispatched to the former).
- **R4: immutability.** Package, checklist and price entries are keyed by version. Editing
  v1 in place silently changes booked jobs and breaks re-clean's "unchanged definition"
  check (`app/reclean/service.py:26-28,92-98`). Always add versions.
- **R5: long windows.** The 180-minute Heavy-Duty package must fit inside one local date
  and inside a worker's schedule block. Coverage may be thin, and capacity counts jobs, not
  minutes.
- **R6: provisional values leaking.** The placeholder prices and durations look plausible.
  The production guard covers prices (`app/core/config.py:260-265`) but not durations or
  checklist titles. Launch review must confirm that every value is Owner-final.
- **R7: no per-service evidence or rubric.** Bathroom quality disputes, such as the
  contract scenario's declined "mirror was not cleaned" (`tests/contract/scenario.py:400`),
  rely on generic before/after photos only.
- **R8: operational gaps outside this service.** Dispatch is manual, there are no
  notifications and there is no payout rule. These limit any launch, not just this one.
