"""A fake Gmail API client for tests.

Mirrors the ``googleapiclient`` resource interface that ``GmailMailbox``
uses (``users().messages().list/get/modify``, ``users().labels().list/create``)
so the adapter is exercised against realistic request/response shapes without
touching the network. Emails are built as real RFC 822 MIME messages and
served base64url-encoded, exactly like the Gmail ``raw`` format.
"""

import base64
from dataclasses import dataclass, field
from email.message import EmailMessage


@dataclass
class FakeEmail:
    """One message in the fake inbox: label ids plus attachments."""

    id: str
    label_ids: list[str]
    attachments: list[tuple[str, bytes]] = field(default_factory=list)

    def raw(self) -> str:
        message = EmailMessage()
        message["Subject"] = f"Factura electronica {self.id}"
        message["From"] = "no-reply@tienda.example"
        message.set_content("Mensaje ficticio para pruebas.")
        for filename, data in self.attachments:
            subtype = "xml" if filename.lower().endswith(".xml") else "pdf"
            message.add_attachment(
                data, maintype="application", subtype=subtype, filename=filename
            )
        return base64.urlsafe_b64encode(message.as_bytes()).decode()


class _Request:
    def __init__(self, run):
        self._run = run

    def execute(self):
        return self._run()


class _Messages:
    def __init__(self, service):
        self._service = service

    def list(self, **kwargs):
        return _Request(lambda: self._service._list_messages(kwargs))

    def get(self, **kwargs):
        return _Request(lambda: self._service._get_message(kwargs))

    def modify(self, **kwargs):
        return _Request(lambda: self._service._modify_message(kwargs))


class _Labels:
    def __init__(self, service):
        self._service = service

    def list(self, **kwargs):
        return _Request(lambda: self._service._list_labels(kwargs))

    def create(self, **kwargs):
        return _Request(lambda: self._service._create_label(kwargs))


class _Users:
    def __init__(self, service):
        self._service = service

    def messages(self):
        return _Messages(self._service)

    def labels(self):
        return _Labels(self._service)


class FakeGmailService:
    """Fake Gmail service with an in-memory inbox.

    Like a naive server, ``messages().list`` filters only by ``labelIds``;
    the search query (``q``) is ignored but recorded in ``list_calls`` so
    tests can assert it. ``modify`` mutates the stored message, so a second
    pipeline run observes the labels the first run applied.
    """

    def __init__(
        self,
        emails: list[FakeEmail],
        labels: dict[str, str],
        page_size: int | None = None,
    ):
        self.emails = {email.id: email for email in emails}
        self.labels = dict(labels)  # label name -> label id
        self.page_size = page_size
        self.list_calls: list[dict] = []
        self.get_calls: list[dict] = []
        self.modify_calls: list[dict] = []
        self.create_calls: list[dict] = []
        self._created_count = 0

    def users(self):
        return _Users(self)

    def _list_messages(self, kwargs):
        self.list_calls.append(kwargs)
        wanted = set(kwargs.get("labelIds", []))
        matching = [
            email for email in self.emails.values() if wanted <= set(email.label_ids)
        ]
        start = int(kwargs.get("pageToken") or 0)
        stop = None if self.page_size is None else start + self.page_size
        page = matching[start:stop]
        response = {
            "messages": [{"id": email.id, "threadId": email.id} for email in page]
        }
        if stop is not None and stop < len(matching):
            response["nextPageToken"] = str(stop)
        return response

    def _get_message(self, kwargs):
        self.get_calls.append(kwargs)
        email = self.emails[kwargs["id"]]
        return {
            "id": email.id,
            "threadId": email.id,
            "labelIds": list(email.label_ids),
            "raw": email.raw(),
        }

    def _modify_message(self, kwargs):
        self.modify_calls.append(kwargs)
        email = self.emails[kwargs["id"]]
        body = kwargs.get("body", {})
        for label_id in body.get("addLabelIds", []):
            if label_id not in email.label_ids:
                email.label_ids.append(label_id)
        for label_id in body.get("removeLabelIds", []):
            if label_id in email.label_ids:
                email.label_ids.remove(label_id)
        return {"id": email.id, "labelIds": list(email.label_ids)}

    def _list_labels(self, kwargs):
        return {
            "labels": [
                {"id": label_id, "name": name} for name, label_id in self.labels.items()
            ]
        }

    def _create_label(self, kwargs):
        self.create_calls.append(kwargs)
        name = kwargs["body"]["name"]
        if name not in self.labels:
            self._created_count += 1
            self.labels[name] = f"Label_created_{self._created_count}"
        return {"id": self.labels[name], "name": name}


STORE_LABELS = {
    "facturas/walmart": "Label_walmart",
    "facturas/pricesmart": "Label_pricesmart",
    "cartiq/processed": "Label_processed",
    "cartiq/error": "Label_error",
}


def make_service(emails, labels=None, page_size=None) -> FakeGmailService:
    return FakeGmailService(
        emails, dict(STORE_LABELS if labels is None else labels), page_size=page_size
    )
