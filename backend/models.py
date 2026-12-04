"""Transport-independent mail data and future send contracts."""

from dataclasses import asdict, dataclass, field
from typing import Literal, Protocol


@dataclass
class Address:
    email: str
    name: str = ""


@dataclass
class Message:
    id: str
    folder: str
    uidvalidity: str
    uid: str
    subject: str
    date: str
    sender: Address
    to: list[Address]
    cc: list[Address]
    bcc: list[Address]
    body: str
    message_id: str | None
    in_reply_to: str | None
    references: list[str]
    attachments: list[dict]
    flags: list[str]
    direction: str
    in_inbox: bool
    headers: dict[str, list[str]] = field(default_factory=dict)
    list_id: str | None = None
    body_state: Literal["loaded", "metadata_only"] = "loaded"
    body_unavailable_reason: str | None = None
    size_bytes: int | None = None

    html_body: str | None = None
    display_body: str | None = None

    remote_images: dict = field(default_factory=dict)
    image_status: dict = field(default_factory=dict)

    def dump(self):
        data = asdict(self)
        if data.get("html_body") is None:
            data.pop("html_body", None)
        if data.get("display_body") is None:
            data.pop("display_body", None)
        for field_name in ("remote_images", "image_status"):
            if not data[field_name]:
                data.pop(field_name)
        data["from"] = data.pop("sender")
        return data


@dataclass
class FolderSnapshot:
    name: str
    role: str
    uidvalidity: str
    all_uids: list[str]
    messages: list[Message]
    flags_by_uid: dict[str, list[str]] = field(default_factory=dict)
    inventory_complete: bool = True


@dataclass
class SyncResult:
    """Only provider-authoritative evidence may acknowledge folder changes.

    Plain lists remain supported and make no rename/deletion claims. Yandex's
    current LIST adapter does not infer this evidence from absent folder names.
    """

    snapshots: list[FolderSnapshot]
    renamed_folders: dict[str, str] = field(default_factory=dict)
    deleted_folders: set[str] = field(default_factory=set)


class ProviderError(Exception):
    """Safe user-facing error with optional allowlisted diagnostic codes."""

    def __init__(self, message, *, reason_code="provider_error", error_type="provider"):
        super().__init__(message)
        self.reason_code = reason_code
        self.error_type = error_type


class ProviderAdapter(Protocol):
    def check_connection(self) -> None: ...
    def list_folders(self) -> list[dict]: ...
    def fetch(self, limit: int, cached: dict | None = None) -> list[FolderSnapshot] | SyncResult: ...


@dataclass
class SendIntent:
    """Low-level intent contract. Sprint 2 API derives personal-chat recipients."""

    mode: Literal["new", "reply", "continue"]
    chat_id: str
    to: list[str]
    cc: list[str]
    body: str
    subject: str | None = None
    thread_id: str | None = None
    reply_message_id: str | None = None

    def validate(self) -> None:
        if not self.to:
            raise ValueError("Recipients required")
        if self.mode == "new" and self.subject is None:
            raise ValueError("Choose a subject before sending")
        if self.mode == "reply" and not self.reply_message_id:
            raise ValueError("An exact reply target is required")
        if self.mode == "continue" and not self.thread_id:
            raise ValueError("Choose an existing thread")
