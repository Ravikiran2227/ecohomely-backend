"""T2-M1: the consent ledger (COM-CNS-001; contract E-130, E-131). NEW / RECONSTRUCTED.

Append-only PostgreSQL ledger of consent decisions per subject, channel and purpose. The current state is the
newest row; nothing is ever updated in place (a PostgreSQL trigger refuses UPDATE). Non-transactional sends ask
`app.consent.service.is_allowed`, which fails closed."""
