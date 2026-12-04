"""Text email construction and a separate TLS SMTP transport. No automatic retry."""

import re
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.headerregistry import Address, HeaderRegistry, UniqueUnstructuredHeader
from email.errors import HeaderParseError
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from .provider_config import YANDEX, ProviderProfile


class ThreadingHeader(UniqueUnstructuredHeader):
    def fold(self, *, policy):
        # Python's default 78-column unstructured folding RFC2047-encodes a
        # long msg-id. Encoded words are not valid msg-id syntax. Preserve
        # whole ASCII tokens, folding References only between identifiers.
        return super().fold(policy=policy.clone(max_line_length=998))


THREAD_HEADERS = HeaderRegistry()
THREAD_HEADERS.map_to_type("In-Reply-To", ThreadingHeader)
THREAD_HEADERS.map_to_type("References", ThreadingHeader)
SEND_POLICY = policy.SMTP.clone(header_factory=THREAD_HEADERS)


MAX_OUTGOING_MIME = 15 * 1024 * 1024
MAX_ENVELOPE_RECIPIENTS = 20  # bounded RCPT work; not a provider limit


class SendError(Exception):
    def __init__(self, message, reason="invalid_send", status="failed"):
        super().__init__(message)
        self.reason = reason
        self.status = status


def check_mime_size(wire: bytes, limit=MAX_OUTGOING_MIME):
    effective = min(limit, MAX_OUTGOING_MIME)
    if len(wire) > effective:
        if effective < MAX_OUTGOING_MIME:
            raise SendError("Письмо превышает ограничение restricted QA.", "qa_message_too_large")
        raise SendError("Письмо превышает лимит 15 МиБ после MIME-кодирования.", "outgoing_mime_too_large")


def recipients(to, cc=(), bcc=()):
    """First visible occurrence wins. Never move a Bcc address into a header."""
    result, seen = [], set()
    for group in (to, cc, bcc):
        values = []
        for item in group:
            value = address(item)
            if value not in seen:
                seen.add(value)
                values.append(value)
        result.append(values)
    if not seen or len(seen) > MAX_ENVELOPE_RECIPIENTS:
        raise SendError("Укажите от 1 до 20 получателей.", "invalid_recipient")
    return result


def address(value: str) -> str:
    if not isinstance(value, str) or len(value) > 320 or any(c in value for c in "\r\n\x00"):
        raise SendError("Некорректный адрес получателя.", "invalid_recipient")
    # Only a single bare addr-spec; no lists, display-name injection or groups.
    if not value.isascii() or not re.fullmatch(
        r'[^\s<>(),;:\[\]"\\@]+@[^\s<>(),;:\[\]"\\@]+\.[^\s<>(),;:\[\]"\\@]+', value
    ):
        raise SendError("Укажите один корректный email-адрес.", "invalid_recipient")
    try:
        parsed = Address(addr_spec=value)
        if not parsed.username or not parsed.domain:
            raise ValueError
    except (ValueError, HeaderParseError):
        raise SendError("Некорректный адрес получателя.", "invalid_recipient") from None
    return parsed.username + "@" + parsed.domain.lower()


@dataclass
class PreparedMail:
    sender: str
    to: list[str]
    cc: list[str]
    wire: bytes
    message_id: str
    bcc: list[str] = field(default_factory=list)

    @property
    def envelope_recipients(self):
        return recipients(self.to, self.cc, self.bcc)


def valid_message_id(value):
    if (
        not isinstance(value, str)
        or len(value) > 985
        or not value.isascii()
        or not re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", value)
    ):
        return False
    probe = EmailMessage(policy=policy.SMTP)
    probe["Message-ID"] = value
    return not probe["Message-ID"].defects


def original_header_values(target, name):
    return [
        value
        for key, values in target.get("headers", {}).items()
        if key.lower() == name.lower()
        for value in values
    ]


def validate_parent_id(target):
    mid = target.get("message_id")
    if not valid_message_id(mid):
        raise SendError(
            "У выбранного письма нет корректного Message-ID. Создайте новую тему.", "missing_reply_id"
        )
    if "headers" in target:
        originals = original_header_values(target, "Message-ID")
        if len(originals) != 1:
            raise SendError("Message-ID выбранного письма неоднозначен.", "ambiguous_reply_id")
        # Headerregistry may silently truncate the rendered value of a malformed
        # multi-ID field. Normalize preserves its original raw field for this check.
        value = re.sub(r"\r?\n[ \t]+", " ", originals[0])
        try:
            probe = EmailMessage(policy=policy.SMTP)
            probe["Message-ID"] = value
            if probe["Message-ID"].defects or re.findall(r"<[^<>\s]+@[^<>\s]+>", value) != [mid]:
                raise ValueError
        except (ValueError, HeaderParseError):
            raise SendError("Некорректный исходный Message-ID.", "invalid_reply_headers") from None
    return mid


def build_mail(sender, to, cc, subject, body, *, target=None, send_id=None, bcc=()):
    sender = address(sender)
    to, cc, bcc = recipients(to, cc, bcc)
    if not isinstance(subject, str) or len(subject) > 10000 or any(c in subject for c in "\r\n\x00"):
        raise SendError("Тема должна быть одной строкой допустимой длины.", "invalid_subject")
    if not isinstance(body, str) or not body.strip() or len(body) > 100000 or "\x00" in body:
        raise SendError("Введите текст сообщения до 100000 символов.", "invalid_body")
    mail = EmailMessage(policy=SEND_POLICY)
    mail["From"], mail["To"], mail["Subject"] = sender, ", ".join(to), subject
    if cc:
        mail["Cc"] = ", ".join(cc)
    mail["Date"] = format_datetime(datetime.now(timezone.utc))
    mail["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[1])
    if send_id:
        mail["X-Email-Messenger-Send-ID"] = send_id
    if target is not None:
        mid = validate_parent_id(target)
        refs = list(target.get("references", []))
        if not refs and target.get("in_reply_to"):
            parent_replies = original_header_values(target, "In-Reply-To")
            if parent_replies and (
                len(parent_replies) != 1
                or re.findall(r"<[^<>\s]+@[^<>\s]+>", parent_replies[0]) != [target["in_reply_to"]]
            ):
                raise SendError("Неоднозначный In-Reply-To исходного письма.", "invalid_reply_headers")
            refs.append(target["in_reply_to"])
        if mid not in refs:
            refs.append(mid)
        if any(not valid_message_id(ref) for ref in refs):
            raise SendError("Некорректные заголовки выбранной цепочки.", "invalid_reply_headers")
        mail["In-Reply-To"], mail["References"] = mid, " ".join(refs)
    mail.set_content(body, charset="utf-8", cte="quoted-printable")
    wire = mail.as_bytes()
    check_mime_size(wire)
    return PreparedMail(sender, to, cc, wire, str(mail["Message-ID"]), bcc)


class SMTPTransport:
    def __init__(self, email, password, *, profile: ProviderProfile = YANDEX, connection_factory=None):
        self.profile = profile
        self.connection_factory = connection_factory
        self.host, self.port = profile.smtp_host, profile.smtp_port
        self.email, self.password = email, password

    def check_connection(self):
        client = None
        try:
            client = (self.connection_factory or smtplib.SMTP_SSL)(
                self.host, self.port, timeout=20, context=ssl.create_default_context()
            )
            client.set_debuglevel(0)
            client.login(self.email, self.password)
        finally:
            if client is not None:
                try:
                    client.quit()
                except Exception:
                    pass
                finally:
                    client.close()

    def send(self, prepared: PreparedMail):
        # Before connect/MAIL/RCPT/DATA, including restored immutable wire.
        check_mime_size(prepared.wire)
        to, cc, bcc = prepared.envelope_recipients
        client, data_started = None, False
        try:
            client = (self.connection_factory or smtplib.SMTP_SSL)(
                self.host, self.port, timeout=20, context=ssl.create_default_context()
            )
            client.set_debuglevel(0)
            client.login(self.email, self.password)
            code, _ = client.mail(prepared.sender)
            if code != 250:
                raise SendError("SMTP отклонил отправителя.", "smtp_sender_rejected")
            for recipient in to + cc + bcc:
                code, _ = client.rcpt(recipient)
                if code not in (250, 251):
                    # No DATA if any recipient failed: no partial-recipient retry.
                    raise SendError("SMTP отклонил получателя. Проверьте адрес.", "smtp_recipient_rejected")
            data_started = True
            code, _ = client.data(prepared.wire)
            if code != 250:
                if 400 <= code < 600:
                    raise SendError("SMTP отклонил письмо.", "smtp_data_rejected")
                raise SendError(
                    "Результат SMTP не подтверждён. Проверьте Отправленные.",
                    "smtp_result_unknown",
                    "uncertain",
                )
        except SendError:
            raise
        except smtplib.SMTPAuthenticationError:
            raise SendError(
                "SMTP: неверный пароль приложения или доступ запрещён.", "smtp_auth_failed"
            ) from None
        except smtplib.SMTPDataError as exc:
            if 400 <= exc.smtp_code < 600:
                raise SendError("SMTP отклонил письмо.", "smtp_data_rejected") from None
            raise SendError("Результат SMTP не подтверждён.", "smtp_result_unknown", "uncertain") from None
        except ssl.SSLError:
            raise SendError(
                "Ошибка защищённого SMTP-соединения. Проверка TLS обязательна.",
                "smtp_tls_failed",
                "uncertain" if data_started else "failed",
            ) from None
        except (OSError, smtplib.SMTPServerDisconnected):
            raise SendError(
                "Сетевая ошибка SMTP. Проверьте состояние отправки перед повтором.",
                "smtp_network_error",
                "uncertain" if data_started else "failed",
            ) from None
        except smtplib.SMTPException:
            raise SendError(
                "Ошибка SMTP. Проверьте состояние отправки.",
                "smtp_protocol_error",
                "uncertain" if data_started else "failed",
            ) from None
        except Exception:
            raise SendError(
                "Не удалось подтвердить результат отправки.", "smtp_result_unknown", "uncertain"
            ) from None
        finally:
            if client is not None:
                try:
                    client.quit()
                except Exception:
                    pass
                finally:
                    try:
                        client.close()
                    except Exception:
                        pass


YandexSMTPTransport = SMTPTransport  # compatibility alias
