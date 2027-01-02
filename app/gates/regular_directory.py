"""Gate 1 list: the Regular partners, READ ONLY from the Regular app's Firestore (`servicemen`, one document per
sign-in uid). Off by default (REGULAR_PARTNER_DIRECTORY_ENABLED). Only the name and phone fields are read; the phone
leaves this module masked. Nothing is ever written to Firestore."""

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)
COLLECTION = "servicemen"
FIELDS = ("name", "phone", "phoneNumber", "mobile")


class DirectoryUnavailable(Exception):
    pass


class FirestoreRegularPartners:
    def __init__(self, key_json: str, project_id: str) -> None:
        from google.cloud import firestore
        from google.oauth2 import service_account

        info = json.loads(key_json)
        if info.get("project_id") != project_id:  # never read another project than the partners sign in to
            raise DirectoryUnavailable
        credentials = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/datastore"])
        self._client = firestore.Client(project=project_id, credentials=credentials)

    def page(self, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        """`limit` partners in document-id order from `offset`, and how many there are."""
        collection = self._client.collection(COLLECTION)
        total = int(collection.count().get()[0][0].value)
        documents = collection.order_by("__name__").select(list(FIELDS)).offset(offset).limit(limit).stream()
        rows = []
        for document in documents:
            data = document.to_dict() or {}
            phone = next((str(data[f]) for f in FIELDS[1:] if data.get(f)), None)
            rows.append({"uid": document.id, "name": str(data.get("name") or "").strip() or None, "phone": phone})
        return rows, total


def directory_of(state: Any) -> Any:
    """The reader, built on first use and kept on the app. Raises `DirectoryUnavailable` when off or not configured."""
    settings = state.settings
    if not settings.regular_partner_directory_enabled:
        raise DirectoryUnavailable
    if getattr(state, "regular_partner_directory", None) is None:
        key, project = settings.staff_admin_firebase_key, (settings.worker_firebase_project_id or "").strip()
        if key is None or not project:
            raise DirectoryUnavailable
        try:
            state.regular_partner_directory = FirestoreRegularPartners(key.get_secret_value(), project)
        except (ValueError, KeyError) as error:  # a malformed key: say so without echoing any of it
            logger.error("Regular partner directory: the key cannot be used (%s).", type(error).__name__)
            raise DirectoryUnavailable from None
    return state.regular_partner_directory
