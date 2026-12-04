"""In-process IMAP protocol-double checks; not a live integration claim."""

import ssl

import pytest

from backend.models import ProviderError
from backend.provider import YandexImapAdapter


RAW = b"From: alice@example.org\r\nTo: me@yandex.ru\r\nSubject: Hello\r\nMessage-ID: <x@example.org>\r\nDate: Mon, 02 Nov 2026 10:00:00 +0000\r\n\r\nBody"


class ImapDouble:
    instances = []
    oversized = False

    def __init__(self, host, port, ssl_context, timeout):
        assert host == "imap.yandex.com" and port == 993
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert ssl_context.check_hostname
        assert timeout == 20
        self.commands = []
        self.instances.append(self)

    def login(self, email, password):
        assert email == "me@yandex.ru" and password == "synthetic"

    def logout(self):
        self.commands.append("LOGOUT")

    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\Sent) "/" "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-"',
            b'(\\NoSelect) "/" "Container"',
        ]

    def select(self, name, readonly):
        assert readonly
        self.commands.append(("EXAMINE", name))
        return "OK", [b"2"]

    def response(self, name):
        assert name == "UIDVALIDITY"
        return name, [b"123"]

    def uid(self, command, *args):
        self.commands.append((command, args))
        if command == "search":
            return "OK", [b"1 2"]
        uid, query = args
        if query == "(RFC822.SIZE)":
            return "OK", [b"1 (RFC822.SIZE 11000000)" if self.oversized else b"1 (RFC822.SIZE 180)"]
        if query == "(UID FLAGS)":
            return "OK", [b"1 (UID 1 FLAGS (\\Seen))"]
        if "BODY.PEEK[HEADER]" in query:
            headers = RAW.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
            return "OK", [(b"1 (UID 2 FLAGS () RFC822.SIZE 11000000 BODY[HEADER]<0>", headers), b")"]
        assert query == "(UID FLAGS INTERNALDATE BODY.PEEK[])"
        return "OK", [
            (b'1 (UID 2 FLAGS () INTERNALDATE "02-Nov-2026 10:00:00 +0000" BODY[] {180}', RAW),
            b")",
        ]


def test_real_adapter_commands_tls_folder_roles_and_cached_flags(monkeypatch):
    ImapDouble.instances = []
    ImapDouble.oversized = False
    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", ImapDouble)
    adapter = YandexImapAdapter("me@yandex.ru", "synthetic")
    snapshots = adapter.fetch(1, cached={"INBOX": {"uidvalidity": "123", "uids": ["1"]}})
    assert [s.role for s in snapshots] == ["inbox", "sent"]
    assert snapshots[0].flags_by_uid == {"1": ["\\Seen"]}
    assert snapshots[0].messages[0].uidvalidity == "123"
    assert snapshots[0].messages[0].body == "Body"
    assert ImapDouble.instances[-1].commands[-1] == "LOGOUT"
    assert not any(
        command[0] in {"store", "append", "expunge"}
        for command in ImapDouble.instances[-1].commands
        if isinstance(command, tuple)
    )


def test_real_adapter_connection_error_does_not_echo_remote_text(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("synthetic-secret remote exception must not reach response")

    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", fail)
    with pytest.raises(ProviderError) as error:
        YandexImapAdapter("me@yandex.ru", "synthetic-secret").check_connection()
    assert "synthetic-secret" not in str(error.value)


def test_oversized_message_fetches_only_headers_and_logs_out(monkeypatch):
    ImapDouble.instances = []
    ImapDouble.oversized = True
    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", ImapDouble)
    try:
        snapshots = YandexImapAdapter("me@yandex.ru", "synthetic").fetch(1)
        assert snapshots[0].messages[0].body_state == "metadata_only"
        assert ImapDouble.instances[-1].commands[-1] == "LOGOUT"
        assert not any("BODY.PEEK[]" in str(c) for c in ImapDouble.instances[-1].commands)
    finally:
        ImapDouble.oversized = False
