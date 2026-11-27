"""DEVELOPMENT/TEST ONLY authentication.

Accepts bearer tokens of the form ``dev:<worker_id>:<workforce_type>``,
e.g. ``dev:w-1001:vendor_worker``. No signature, no secret: anyone can
claim any identity. It is only wired up when ``ENABLE_DEV_AUTH=true`` and
``APP_ENV`` is not ``production`` (enforced by `Settings`).
"""

import re

from app.auth.identity import AuthenticatedWorker, WorkforceType

_TOKEN = re.compile(r"^dev:(?P<worker_id>[A-Za-z0-9_-]{1,64}):(?P<workforce>[a-z_]+)$")


class DevTokenAuthProvider:
    def authenticate(self, token: str) -> AuthenticatedWorker | None:
        match = _TOKEN.match(token)
        if match is None:
            return None
        try:
            workforce_type = WorkforceType(match["workforce"])
        except ValueError:
            return None
        return AuthenticatedWorker(worker_id=match["worker_id"], workforce_type=workforce_type)
