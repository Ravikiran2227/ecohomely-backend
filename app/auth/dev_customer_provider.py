"""DEVELOPMENT/TEST ONLY customer identity (Module 55E-1 seam over Module 54).

The `dev-customer-account:<customer_id>` principal of `app/auth/dev_actors.py`
as a `CustomerIdentityProvider`, with exactly the Module 54 answers the
customer routes gave before (`get_actor` + `customers.router.get_current_customer`):

- unrecognised token → 401; a dev WORKER token → 403 "Workers cannot record
  customer or quality decisions.";
- any other dev principal (operations, quality, per-job `dev-customer:`)
  → 403 "Only a customer account may use this endpoint.";
- otherwise the customer account id, resolved (401 unknown / 403 inactive)
  by `customers.identity.resolve_customer`.

Unsigned: anyone can claim any account. `create_app` builds it only beside
the dev actor provider, which exists only with dev auth outside production,
and refuses it outright when APP_ENV=production.
"""

from app.auth.dev_actors import ActorProvider, ActorRole
from app.auth.identity import AuthProvider
from app.customers.identity import (
    CustomerCredentialsForbidden, CustomerCredentialsInvalid, VerifiedCustomerIdentity,
)


class DevCustomerIdentityProvider:
    name = "dev"

    def __init__(self, actor_provider: ActorProvider, worker_provider: AuthProvider | None) -> None:
        self._actors = actor_provider
        self._workers = worker_provider

    def verify(self, token: str, *, check_revoked: bool = False) -> VerifiedCustomerIdentity:
        # `check_revoked`: dev principals are unsigned and have no session to
        # revoke; this provider never exists in production (see above).
        actor = self._actors.authenticate(token)
        if actor is None:
            if self._workers is not None and self._workers.authenticate(token):
                raise CustomerCredentialsForbidden("Workers cannot record customer or quality decisions.")
            raise CustomerCredentialsInvalid
        if actor.role != ActorRole.CUSTOMER_ACCOUNT:
            raise CustomerCredentialsForbidden("Only a customer account may use this endpoint.")
        return VerifiedCustomerIdentity(provider="dev", subject=actor.subject)
