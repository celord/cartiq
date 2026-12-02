"""Real Gmail Mailbox adapter: one Gmail label per Store, as ynab_updater does.

``GmailMailbox`` implements the ``Mailbox`` interface (see ``cartiq.mailbox``)
over a Gmail API service object, so the ingestion pipeline works unchanged
with either the fake or the real mailbox. The service is injected; tests pass
a fake with the same ``users().messages()/labels()`` shape.

The first ``messages()`` call lists every message already under the Store
labels, which is what makes the first run a full backfill.
"""

import base64
import logging
import os
from email import message_from_bytes
from pathlib import Path
from typing import Any

from cartiq.config import GmailSettings
from cartiq.mailbox import Message

log = logging.getLogger(__name__)

PROCESSED_LABEL = "cartiq/processed"
ERROR_LABEL = "cartiq/error"


class GmailMailbox:
    """Mailbox over the Gmail API.

    Lists messages under each Store label that lack the processed/error
    labels, keeps the first XML attachment of each, adds labels by name
    (creating the ``cartiq/*`` ones when missing) and builds Gmail links.
    Messages without an XML attachment are skipped with a warning.
    """

    def __init__(
        self,
        service: Any,
        *,
        store_labels: list[str] | tuple[str, ...],
        processed_label: str = PROCESSED_LABEL,
        error_label: str = ERROR_LABEL,
    ):
        self._service = service
        self._store_labels = [str(label) for label in store_labels]
        self._processed_label = processed_label
        self._error_label = error_label
        self._label_ids: dict[str, str] | None = None

    def messages(self) -> list[Message]:
        label_ids = self._ensure_label_ids()
        excluded = {label_ids[self._processed_label], label_ids[self._error_label]}
        query = f'-label:"{self._processed_label}" -label:"{self._error_label}"'
        messages_api = self._service.users().messages()
        messages: list[Message] = []
        seen: set[str] = set()
        for store_label in self._store_labels:
            page_token = None
            while True:
                request: dict[str, Any] = {
                    "userId": "me",
                    "labelIds": [label_ids[store_label]],
                    "q": query,
                }
                if page_token is not None:
                    request["pageToken"] = page_token
                response = messages_api.list(**request).execute()
                for listed in response.get("messages", []):
                    message_id = listed["id"]
                    if message_id in seen:
                        continue  # The message carries two Store labels.
                    seen.add(message_id)
                    fetched = messages_api.get(
                        userId="me", id=message_id, format="raw"
                    ).execute()
                    # The query above excludes them server-side; re-check the
                    # labels so a changed query syntax can never re-ingest.
                    if excluded & set(fetched.get("labelIds", [])):
                        continue
                    xml = xml_attachment(fetched["raw"])
                    if xml is None:
                        log.warning(
                            "Message %s has no XML attachment; skipping", message_id
                        )
                        continue
                    messages.append(Message(message_id, xml))
                page_token = response.get("nextPageToken")
                if not page_token:
                    break
        return messages

    def add_label(self, message_id: str, label: str) -> None:
        label_ids = self._ensure_label_ids()
        self._service.users().messages().modify(
            userId="me", id=message_id, body={"addLabelIds": [label_ids[label]]}
        ).execute()

    def link(self, message_id: str) -> str:
        return f"https://mail.google.com/mail/u/0/#all/{message_id}"

    def _ensure_label_ids(self) -> dict[str, str]:
        """Resolve every label name to its id, creating the cartiq/* ones."""
        if self._label_ids is None:
            labels_api = self._service.users().labels()
            response = labels_api.list(userId="me").execute()
            found = {label["name"]: label["id"] for label in response.get("labels", [])}
            missing_stores = [name for name in self._store_labels if name not in found]
            if missing_stores:
                raise ValueError(
                    "Store label(s) not found in Gmail: "
                    + ", ".join(repr(name) for name in missing_stores)
                    + " (create them in Gmail or fix 'store_labels' in config.toml)"
                )
            for name in (self._processed_label, self._error_label):
                if name not in found:
                    created = labels_api.create(
                        userId="me",
                        body={
                            "name": name,
                            "labelListVisibility": "labelShow",
                            "messageListVisibility": "show",
                        },
                    ).execute()
                    found[name] = created["id"]
                    log.info("Created Gmail label %r", name)
            self._label_ids = found
        return self._label_ids


def xml_attachment(raw_b64: str) -> bytes | None:
    """Return the first XML attachment of a Gmail ``raw`` message, if any.

    *raw_b64* is the base64url-encoded RFC 822 message from
    ``messages().get(format="raw")``; missing padding is tolerated.
    """
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    for part in message_from_bytes(base64.urlsafe_b64decode(padded)).walk():
        filename = part.get_filename() or ""
        if filename.lower().endswith(".xml"):
            payload = part.get_payload(decode=True)
            if payload is not None:
                return payload
    return None


def build_gmail_service(settings: GmailSettings) -> Any:
    """Authenticate and build the Gmail API service, as ynab_updater does.

    Reuses the stored token, refreshes it when expired, and otherwise runs
    the browser-based OAuth flow once and saves the token (chmod 600). The
    Google libraries are imported lazily so tests with a fake service never
    load them. Secret contents are never logged.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    scopes = list(settings.scopes)
    token_file = Path(settings.token_file)
    creds = None
    if token_file.is_file():
        creds = Credentials.from_authorized_user_file(str(token_file), scopes)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            credentials_file = Path(settings.credentials_file)
            if not credentials_file.is_file():
                raise FileNotFoundError(
                    f"Gmail credentials file not found: {credentials_file}"
                    " (see the README for Gmail setup)"
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(credentials_file), scopes
            )
            creds = flow.run_local_server(port=0)
        token_file.write_text(creds.to_json(), encoding="utf-8")
        os.chmod(token_file, 0o600)
    return build("gmail", "v1", credentials=creds)
