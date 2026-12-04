"""Read-only shared IMAP adapter. No STORE, APPEND, EXPUNGE or SMTP commands."""

import imaplib
import re
import ssl
from datetime import timezone
from email.utils import parsedate_to_datetime

from .models import FolderSnapshot, ProviderError
from .diagnostics import classify, cleanup_failure, metric, stage
from .normalize import normalize
from .provider_config import YANDEX, ProviderProfile
from .timing import span
from .metrics import counters


class ImapAdapter:
    def __init__(
        self, email: str, password: str, *, profile: ProviderProfile = YANDEX, connection_factory=None
    ):
        self.profile = profile
        self.connection_factory = connection_factory
        self.host, self.port = profile.imap_host, profile.imap_port
        self.metrics = counters()
        self.email = email
        self.password = password
        self._operation_stage = "connect"

    def _count(self, name, value=1):
        self.metrics[name] += value
        metric(name, value)

    def _call(self, client, command, *args, **kwargs):
        self._count("imap_command_count")
        phase = {
            "login": "imap_auth",
            "list": "folders",
            "uid": "search" if args and args[0].lower() == "search" else "fetch",
        }.get(command)
        with span(phase):
            result = getattr(client, command)(*args, **kwargs)
        if command == "uid" and args[0].lower() == "fetch":
            query = args[-1]
            counter = (
                "body_bytes_downloaded"
                if "BODY.PEEK[]" in query
                else "header_bytes_downloaded"
                if "BODY.PEEK[HEADER" in query
                else None
            )
            if counter:
                self._count(
                    counter,
                    sum(
                        len(v[1])
                        for v in result[1] or []
                        if isinstance(v, tuple) and len(v) == 2 and isinstance(v[1], bytes)
                    ),
                )
        return result

    def _stage(self, name):
        self._operation_stage = name
        stage(name)

    @staticmethod
    def _reject(message, reason, kind="response"):
        raise ProviderError(message, reason_code=reason, error_type=kind)

    def _connect(self):
        client = None
        try:
            self._stage("connect")
            self._count("connection_count")
            client = (self.connection_factory or imaplib.IMAP4_SSL)(
                self.host, self.port, ssl_context=ssl.create_default_context(), timeout=20
            )
            self._stage("authenticate")
            self._call(client, "login", self.email, self.password)
            return client
        except (OSError, imaplib.IMAP4.error, EOFError, UnicodeError, ValueError) as exc:
            if client:
                self._close(client)
            kind, reason = classify(exc, self._operation_stage)
            raise ProviderError(
                "Не удалось подключиться. Проверьте IMAP, адрес и пароль приложения.",
                reason_code=reason,
                error_type=kind,
            ) from None

    @staticmethod
    def _close(client):
        try:
            client.logout()
        except (OSError, imaplib.IMAP4.error, EOFError) as exc:
            cleanup_failure(exc)
        finally:
            # imaplib.logout() calls shutdown only after a successful command.
            # On abort/timeout always release local file/socket resources too.
            shutdown = getattr(client, "shutdown", None)
            if shutdown:
                try:
                    shutdown()
                except (OSError, imaplib.IMAP4.error, EOFError, ValueError) as exc:
                    cleanup_failure(exc)

    def check_connection(self):
        client = self._connect()
        self._close(client)

    def _folders(self, client, *, special_use=False):
        self._stage("list_folders")
        status, data = (
            self._call(client, "list", '""', '"*" RETURN (SPECIAL-USE)')
            if special_use
            else self._call(client, "list")
        )
        if status != "OK":
            self._reject("Не удалось получить папки почтового ящика.", "list_failed", "protocol")
        folders = []
        for raw in data or []:
            if not isinstance(raw, bytes):
                continue
            match = re.match(rb'\(([^)]*)\)\s+(?:"[^"]*"|NIL)\s+(.+)$', raw)
            if not match:
                continue
            flags, name = match.groups()
            if b"\\noselect" in flags.lower():
                continue
            # Preserve modified UTF-7 wire name. It is safe to roundtrip ASCII.
            wire = name.decode("ascii", errors="replace")
            if wire.startswith('"') and wire.endswith('"'):
                wire = wire[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            lowered = flags.lower()
            role = "inbox" if wire.upper() == "INBOX" else "sent" if b"\\sent" in lowered.split() else "other"
            if role == "other" and wire.lower() in {"sent", "sent messages", "sent items"}:
                role = "sent"
            folders.append(
                {
                    "name": wire,
                    "role": role,
                    "sent_source": "special_use"
                    if b"\\sent" in lowered.split()
                    else "name_hint"
                    if role == "sent"
                    else None,
                }
            )
        capabilities = {
            value.decode("ascii", "ignore").upper() if isinstance(value, bytes) else str(value).upper()
            for value in getattr(client, "capabilities", ())
        }
        if (
            not special_use
            and "SPECIAL-USE" in capabilities
            and not any(folder["sent_source"] == "special_use" for folder in folders)
        ):
            return self._folders(client, special_use=True)
        return folders

    def list_folders(self):
        client = self._connect()
        try:
            return self._folders(client)
        except ProviderError:
            raise
        except (OSError, imaplib.IMAP4.error, EOFError, UnicodeError, ValueError) as exc:
            kind, reason = classify(exc, self._operation_stage)
            raise ProviderError(
                "Не удалось прочитать папки. Повторите подключение.", reason_code=reason, error_type=kind
            ) from None
        finally:
            self._close(client)

    def fetch(self, limit: int, cached: dict | None = None):
        client = self._connect()
        snapshots = []
        try:
            folders = self._folders(client)
            for folder in folders:
                if folder["role"] not in {"inbox", "sent"}:
                    continue
                quoted = '"' + folder["name"].replace("\\", "\\\\").replace('"', '\\"') + '"'
                self._stage("select_folder")
                status, _ = self._call(client, "select", quoted, readonly=True)
                if status != "OK":
                    self._reject("Не удалось открыть папку для чтения.", "select_failed", "protocol")
                self._stage("uidvalidity")
                validity_data = client.response("UIDVALIDITY")[1]
                if (
                    not isinstance(validity_data, (list, tuple))
                    or len(validity_data) != 1
                    or not isinstance(validity_data[0], bytes)
                    or not validity_data[0].isdigit()
                    or int(validity_data[0]) < 1
                ):
                    self._reject("Сервер не сообщил корректный UIDVALIDITY папки.", "uidvalidity_missing")
                validity = validity_data[0].decode("ascii")
                self._stage("search")
                status, found = self._call(client, "uid", "search", None, "ALL")
                if status != "OK":
                    self._reject("Не удалось получить список писем.", "search_failed", "protocol")
                # [b""] means an authoritative empty folder; None/[]/[None]
                # means no usable inventory, never permission to purge cache.
                if not isinstance(found, (list, tuple)) or len(found) != 1 or not isinstance(found[0], bytes):
                    self._reject("Неполный ответ списка писем; кеш сохранён.", "search_invalid")
                tokens = found[0].split()
                if any(not token.isdigit() or int(token) < 1 for token in tokens) or len(set(tokens)) != len(
                    tokens
                ):
                    self._reject("Некорректный ответ списка писем; кеш сохранён.", "search_invalid")
                all_uids = [token.decode("ascii") for token in tokens]
                previous = (cached or {}).get(folder["name"], {})
                if previous.get("uidvalidity") == validity:
                    self._count("known_cached_uids", len(set(previous.get("uids", [])) & set(all_uids)))
                messages = []
                for uid in all_uids[-limit:]:
                    self._stage("fetch_size")
                    status, size_data = self._call(client, "uid", "fetch", uid, "(RFC822.SIZE)")
                    size_raw = b" ".join(x for x in size_data or [] if isinstance(x, bytes))
                    size_match = re.search(rb"RFC822.SIZE\s+(\d+)", size_raw)
                    if status != "OK" or not size_match:
                        self._reject(
                            "Не удалось проверить размер письма; повторите обновление.",
                            "fetch_size_failed",
                            "protocol" if status != "OK" else "response",
                        )
                    size = int(size_match.group(1))
                    metadata_only = size > 10 * 1024 * 1024
                    self._stage("fetch_headers" if metadata_only else "fetch_body")
                    query = (
                        "(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER]<0.65537>)"
                        if metadata_only
                        else "(UID FLAGS INTERNALDATE BODY.PEEK[])"
                    )
                    status, payload = self._call(client, "uid", "fetch", uid, query)
                    literals = []
                    for item in payload or []:
                        if (
                            isinstance(item, tuple)
                            and len(item) == 2
                            and isinstance(item[0], bytes)
                            and isinstance(item[1], bytes)
                        ):
                            returned_uid = re.search(rb"\bUID\s+(\d+)\b", item[0])
                            if returned_uid and returned_uid.group(1).decode("ascii") == uid:
                                literals.append(item)
                    if status != "OK" or len(literals) != 1:
                        # An expunge during fetch must not cause a partial commit.
                        self._reject(
                            "Письмо изменилось во время загрузки. Повторите обновление.",
                            "fetch_headers_failed" if metadata_only else "fetch_body_failed",
                            "protocol" if status != "OK" else "response",
                        )
                    metadata, raw = literals[0]
                    if metadata_only:
                        header_size = re.search(rb"RFC822.SIZE\s+(\d+)", metadata)
                        if (
                            len(raw) > 65536
                            or not raw.endswith((b"\r\n\r\n", b"\n\n"))
                            or not header_size
                            or int(header_size.group(1)) != size
                            or not re.search(rb"BODY\[HEADER\](?:<0>)?\s*(?:\{|$)", metadata)
                        ):
                            self._reject(
                                "Не удалось достоверно прочитать заголовки; кеш сохранён.",
                                "fetch_headers_failed",
                            )
                    flags_match = re.search(rb"FLAGS\s+\(([^)]*)\)", metadata)
                    if not flags_match:
                        self._reject(
                            "Сервер не сообщил флаги письма; повторите обновление.", "fetch_flags_failed"
                        )
                    flags = flags_match.group(1).decode("ascii", "replace").split()
                    date_match = re.search(rb'INTERNALDATE "([^"]+)"', metadata)
                    internal = None
                    if date_match:
                        try:
                            internal = (
                                parsedate_to_datetime(date_match.group(1).decode())
                                .astimezone(timezone.utc)
                                .isoformat()
                            )
                        except (ValueError, TypeError, OverflowError):
                            pass
                    self._stage("normalize")
                    message = normalize(
                        raw,
                        self.email,
                        folder["name"],
                        validity,
                        uid,
                        flags,
                        folder["role"],
                        internal,
                        provider=self.profile.id,
                    )
                    message.size_bytes = size
                    if metadata_only:
                        message.display_body = None
                        message.html_body = None
                        message.remote_images = {}
                        message.image_status = {}
                        message.body = ""
                        message.attachments = []  # MIME parts were not fetched or inventoried.
                        message.body_state = "metadata_only"
                        message.body_unavailable_reason = "message_too_large"
                    messages.append(message)
                flags_by_uid = {}
                previous = (cached or {}).get(folder["name"], {})
                if previous.get("uidvalidity") == validity:
                    for uid in set(previous.get("uids", [])) & set(all_uids) - set(all_uids[-limit:]):
                        self._stage("fetch_flags")
                        status, updates = self._call(client, "uid", "fetch", uid, "(UID FLAGS)")
                        matching = []
                        for item in updates or []:
                            if isinstance(item, bytes):
                                returned_uid = re.search(rb"\bUID\s+(\d+)\b", item)
                                if returned_uid and returned_uid.group(1).decode("ascii") == uid:
                                    matching.append(item)
                        wire = b" ".join(matching)
                        match = re.search(rb"FLAGS\s+\(([^)]*)\)", wire)
                        if status != "OK" or not match:
                            self._reject(
                                "Не удалось обновить состояние кешированного письма.",
                                "fetch_flags_failed",
                                "protocol" if status != "OK" else "response",
                            )
                        flags_by_uid[uid] = match.group(1).decode("ascii", "replace").split()
                snapshots.append(
                    FolderSnapshot(folder["name"], folder["role"], validity, all_uids, messages, flags_by_uid)
                )
            if not any(s.role == "inbox" for s in snapshots):
                self._stage("list_folders")
                self._reject("Сервер не сообщил папку Входящие.", "inbox_missing")
            return snapshots
        except ProviderError:
            raise
        except (
            OSError,
            imaplib.IMAP4.error,
            EOFError,
            UnicodeError,
            ValueError,
            TypeError,
            IndexError,
        ) as exc:
            kind, reason = classify(exc, self._operation_stage)
            raise ProviderError(
                "Ошибка чтения почты. Локальные данные сохранены; повторите обновление.",
                reason_code=reason,
                error_type=kind,
            ) from None
        finally:
            self._close(client)


# Compatibility export; not a second implementation.
YandexImapAdapter = ImapAdapter
