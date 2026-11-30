from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Message:
    id: str
    xml: bytes


class Mailbox(Protocol):
    def messages(self) -> list[Message]: ...

    def add_label(self, message_id: str, label: str) -> None: ...

    def link(self, message_id: str) -> str: ...


class FakeMailbox:
    """In-memory mailbox, for development and tests (not a Gmail adapter)."""

    def __init__(self, messages: list[Message]):
        self._messages = messages
        self.labels = {message.id: set() for message in messages}

    def messages(self) -> list[Message]:
        return [
            message
            for message in self._messages
            if not self.labels[message.id] & {"cartiq/processed", "cartiq/error"}
        ]

    def add_label(self, message_id: str, label: str) -> None:
        self.labels[message_id].add(label)

    def link(self, message_id: str) -> str:
        return f"https://mail.google.com/mail/u/0/#all/{message_id}"
