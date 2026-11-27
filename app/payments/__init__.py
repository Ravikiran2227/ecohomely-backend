"""Payment provider layer (Instant contract v1, Cycle 1).

Providers only: no persistence, no endpoints, not wired into job creation.
`PAYMENT_PROVIDER` selects `mock` (default; deterministic and offline) or
`razorpay` (Razorpay semantics; needs RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET
and RAZORPAY_WEBHOOK_SECRET). See `docs/instant_api_contract_v1.md`."""
