"""Defensive RFC email parsing with bounded, isolated HTML display projection."""

from .timing import timed
from .mail_html import sanitize, raster_uri, content_id, MAX_IMAGES, MAX_IMAGE, plain_projection

import hashlib
import re
from datetime import timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser

from .models import Address, Message
from .identity import direction as mail_direction


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"p", "br", "div", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def addresses(values) -> list[Address]:
    result = []
    try:
        for name, addr in getaddresses([str(v) for v in values]):
            if "@" in addr and not any(c in addr for c in "\r\n <>;"):
                # Do not strip plus tags or dots. Preserve local part case.
                local, domain = addr.rsplit("@", 1)
                result.append(Address(local + "@" + domain.lower(), name))
    except (ValueError, TypeError):
        pass
    return result


def ids(value: str) -> list[str]:
    return re.findall(r"<[^<>\s]+@[^<>\s]+>", value)


@timed("mime")
def normalize(
    raw: bytes,
    account: str,
    folder: str,
    uidvalidity: str,
    uid: str,
    flags: list[str],
    role: str,
    internal_date: str | None = None,
    *,
    provider: str | None = None,
) -> Message:
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    sender = addresses(mail.get_all("From", []))
    to = addresses(mail.get_all("To", []))
    cc = addresses(mail.get_all("Cc", []))
    bcc = addresses(mail.get_all("Bcc", []))
    direction = mail_direction(account, [a.email for a in sender], role, provider)
    try:
        date = parsedate_to_datetime(str(mail.get("Date", "")))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        date = date.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        date = internal_date or "1970-01-01T00:00:00+00:00"
    plain, html, attachments = [], [], []
    # Attached messages/multipart containers are a single attachment, not body
    # text. walk() descends into them and incorrectly mixes their children into
    # the parent message while omitting the container's attachment metadata.
    images, duplicates, image_bytes = {}, set(), 0
    rejected_images = {}
    pending = [mail]
    while pending:
        part = pending.pop()
        filename = part.get_filename()
        attachment = bool(filename) or part.get_content_disposition() == "attachment"
        attachment = attachment or part.get_content_type() == "message/rfc822"
        if part.is_multipart() and not attachment:
            pending.extend(reversed(list(part.iter_parts())))
            continue
        payload = part.get_payload(decode=True) or b""
        cid = content_id(part.get("Content-ID"))
        if cid:
            attachment = attachment or part.get_content_maintype() == "image"
            if cid in duplicates:
                images.pop(cid, None)
                rejected_images[cid] = "cid_ambiguous"
            else:
                duplicates.add(cid)
                if image_bytes + len(payload) <= MAX_IMAGES:
                    uri = raster_uri(payload, part.get_content_type())
                    if uri:
                        images[cid] = uri
                        image_bytes += len(payload)
                    else:
                        rejected_images[cid] = "resource_limit" if len(payload) > MAX_IMAGE else "unsupported_type" if part.get_content_type() not in {"image/png", "image/jpeg"} else "invalid_image"
                else:
                    rejected_images[cid] = "resource_limit"
        if attachment:
            if part.is_multipart():
                # A container has no scalar decoded payload. Use its serialized
                # MIME payload size as an estimate; do not persist those bytes.
                nested = part.get_payload()
                payload = b"\r\n".join(child.as_bytes(policy=policy.SMTP) for child in nested)
            attachments.append(
                {
                    "filename": filename or "attachment",
                    "content_type": part.get_content_type(),
                    "size": len(payload),
                }
            )
        elif part.get_content_type() in {"text/plain", "text/html"}:
            try:
                text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            (plain if part.get_content_type() == "text/plain" else html).append(text)
    if plain:
        body = "\n".join(plain)
    else:
        parser = TextExtractor()
        parser.feed("\n".join(html))
        body = "".join(parser.parts)
    message_ids = ids(str(mail.get("Message-ID", "")))
    reply_ids = ids(str(mail.get("In-Reply-To", "")))
    references = ids(str(mail.get("References", "")))
    key = hashlib.sha256(f"{account}\0{folder}\0{uidvalidity}\0{uid}".encode()).hexdigest()
    message = Message(
        key,
        folder,
        uidvalidity,
        uid,
        str(mail.get("Subject", "")),
        date,
        sender[0] if sender else Address("", "Неизвестный отправитель"),
        to,
        cc,
        bcc,
        body,
        message_ids[0] if message_ids else None,
        reply_ids[-1] if reply_ids else None,
        references,
        attachments,
        flags,
        direction,
        role == "inbox" and direction == "incoming" and "\\Deleted" not in flags,
        {
            key: [
                value.encode("utf-8", "replace").decode("utf-8")
                for name, value in mail.raw_items()
                if name.lower() == "message-id"
            ]
            if key.lower() == "message-id"
            else [str(v) for v in mail.get_all(key, [])]
            for key in mail.keys()
        },
        str(mail.get("List-ID")) if mail.get("List-ID") else None,
    )

    if html:
        message.html_body = sanitize("\n".join(html), images, remote_resources=message.remote_images, image_status=message.image_status, cid_rejections=rejected_images)
        if message.html_body and not plain:
            message.display_body = plain_projection(message.html_body)
    return message
