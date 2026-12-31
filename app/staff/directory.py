"""Staff sign-in accounts for "Add staff member" (console PM-03). NEW / RECONSTRUCTED.

The server creates (or prepares) the person's Firebase account and marks it as staff. It never sees or sends a
password: a new or taken-over account gets a random one that is thrown away, and Firebase e-mails the person a link to
set their own. Needs STAFF_ADMIN_FIREBASE_KEY, a service account key of
the staff Firebase project with the Firebase Authentication Admin role. Without it the route answers 503.

Errors never carry the e-mail address or anything from the key."""

import json
import secrets
from typing import Any, Protocol
from uuid import uuid4

CLAIMS = {"eh_v": 1, "eh_role": "staff"}


class EmailInUse(Exception):
    """The address belongs to a customer or partner account, which never becomes a staff account."""


class DirectoryUnavailable(Exception):
    """Not configured, or Firebase refused or could not be reached."""


class StaffDirectory(Protocol):
    def ensure_staff_account(self, email: str, display_name: str) -> tuple[str, str]:
        """(uid, password e-mail: `sent` | `not_sent` | `not_needed`) of the staff account for this address, created or
        prepared as needed."""

    def emails(self, uids: list[str]) -> dict[str, str]:
        """uid -> sign-in e-mail, for the accounts that exist (read only, for the Super Admin's staff list)."""


class FirebaseStaffDirectory:
    def __init__(self, project_id: str, key_json: str) -> None:
        import firebase_admin
        from firebase_admin import credentials

        try:
            info = json.loads(key_json)
            if info.get("project_id") != project_id:
                raise DirectoryUnavailable
            credential = credentials.Certificate(info)
        except (ValueError, AttributeError):
            raise DirectoryUnavailable from None
        self._project_id, self._info = project_id, info
        self._app = firebase_admin.initialize_app(
            credential=credential, options={"projectId": project_id}, name=f"ecohomely-staff-directory-{uuid4().hex}")

    def _send_password_email(self, email: str) -> str:
        """Best effort: the account exists either way, and the e-mail can be sent again from the Firebase console."""
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        try:
            credential = service_account.Credentials.from_service_account_info(
                self._info, scopes=["https://www.googleapis.com/auth/identitytoolkit"])
            reply = AuthorizedSession(credential).post(
                f"https://identitytoolkit.googleapis.com/v1/projects/{self._project_id}/accounts:sendOobCode",
                json={"requestType": "PASSWORD_RESET", "email": email}, timeout=15)
            return "sent" if reply.status_code == 200 else "not_sent"
        except Exception:  # noqa: BLE001 - nothing about the address or the key may reach a log
            return "not_sent"

    def emails(self, uids: list[str]) -> dict[str, str]:
        import google.auth.exceptions
        from firebase_admin import auth, exceptions

        try:
            found: dict[str, str] = {}
            for start in range(0, len(uids), 100):  # Firebase reads at most 100 accounts at once
                batch = [auth.UidIdentifier(u) for u in uids[start:start + 100]]
                found.update({u.uid: u.email for u in auth.get_users(batch, app=self._app).users if u.email})
            return found
        except (exceptions.FirebaseError, google.auth.exceptions.GoogleAuthError, ValueError):
            raise DirectoryUnavailable from None

    def ensure_staff_account(self, email: str, display_name: str) -> tuple[str, str]:
        import google.auth.exceptions
        from firebase_admin import auth, exceptions

        app = self._app
        try:
            try:
                user: Any = auth.get_user_by_email(email, app=app)
            except auth.UserNotFoundError:
                user = auth.create_user(email=email, display_name=display_name, password=secrets.token_urlsafe(32),
                                        email_verified=True, app=app)
                auth.set_custom_user_claims(user.uid, dict(CLAIMS), app=app)
                return user.uid, self._send_password_email(email)
            claims = dict(user.custom_claims or {})
            role = claims.get("eh_role")
            if role == "staff":
                return user.uid, "not_needed"
            if role is not None or user.phone_number:
                raise EmailInUse
            # An account nobody marked as staff: whoever made it may know its password, so it is replaced.
            auth.update_user(user.uid, password=secrets.token_urlsafe(32), email_verified=True, app=app)
            auth.revoke_refresh_tokens(user.uid, app=app)
            auth.set_custom_user_claims(user.uid, {**claims, **CLAIMS}, app=app)
            return user.uid, self._send_password_email(email)
        except (exceptions.FirebaseError, google.auth.exceptions.GoogleAuthError, ValueError):
            raise DirectoryUnavailable from None
