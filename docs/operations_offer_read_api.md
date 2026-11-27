# Operations Offer Read API (Module 50)

**Read-only Operations visibility of dispatch offers. These endpoints only
read: they never expire, reconcile, reopen, transition or record anything.**

Code:

- `app/offers/operations_router.py` (new);
- `app/main.py`: mounts it with the other dev/operations routers.

Tests: `tests/test_operations_offer_read_api.py`. No model, table,
migration, offer status or event type was added.
`DispatchService` and the offer lifecycle (`app/offers/service.py`) are
unchanged.

| Method | Path | Returns |
|---|---|---|
| GET | `/api/v1/dev/operations/offers?limit=&offset=&status=&job_id=&worker_id=` | a page: `items`, `limit`, `offset`, `total`, `has_more` (default 50, max 100), ordered by `offered_at DESC, id DESC` |
| GET | `/api/v1/dev/operations/offers/{offer_id}` | one offer, or 404 `not_found` |

Each item is the existing `OfferResponse` plus:

- `due`: `pending` and `expires_at <= now`, the exact condition of the
  existing lazy expiry. It is reported, never applied;
- `worker_name`, `worker_workforce_type`, `worker_active`;
- `job_status`, `job_assigned_worker_id`: the job's current state.

Authorization: `OperationsActor`. Workers, customers and quality
reviewers get 403; a missing or invalid token gets 401.

The full contract, semantics and the Management UI are documented in
`ecohomely-admin/docs/management_offers_readonly.md`.

## Module 51 addition

- Each item also carries `rejectable`: the reject command's own refusal
  rules (`operations_rejection_refusal`) applied to the facts above. It is
  advisory.
- `POST /api/v1/dev/operations/offers/{offer_id}/reject` with
  `{"reason": "…"}` (the worker rejection's contract) runs the existing
  `record_rejection` for a live PENDING offer of a dispatched job.
- Module 41's refusal checks were extracted unchanged into
  `app/offers/service.py`.

Tests: `tests/test_operations_offer_rejection.py`. The full contract is in
`ecohomely-admin/docs/management_offer_rejection.md`.

## Module 53 addition

- Each item also carries `expirable`: the expire command's own refusal
  rules (`operations_expiry_refusal`) applied to the facts above — `due`,
  and a dispatched job still OFFERED. It is advisory, like `rejectable`.
  The GET routes remain SELECT-only.
- `POST /api/v1/dev/operations/offers/{offer_id}/expire` (no body) runs the
  existing lazy expiry (`_expire`, via the new one-offer entry point
  `expire_due_offer`) for an overdue PENDING offer of a dispatched job, with
  the operator as `requested_by` on its `dispatch_reopened` event.

Tests: `tests/test_operations_offer_expiry.py`. The full contract is in
`ecohomely-admin/docs/management_offer_expiry.md`.
