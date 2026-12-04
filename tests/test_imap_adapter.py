"""Scripted IMAP peer exercises production adapter, without sockets or credentials."""

import ssl

import pytest

from backend.models import ProviderError
from backend.provider import YandexImapAdapter

RAW = b"From: alice@example.test\r\nTo: tester@yandex.ru\r\nSubject: Adapter\r\nMessage-ID: <adapter@example.test>\r\n\r\nBody"


class ScriptedImap:
    calls = []
    reject_login = False

    def __init__(self, host, port, ssl_context, timeout):
        assert host == "imap.yandex.com" and port == 993
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert ssl_context.check_hostname
        assert timeout > 0
        self.calls.append("connect")

    def login(self, username, password):
        if self.reject_login:
            import imaplib

            raise imaplib.IMAP4.error("remote response containing synthetic secret")
        return "OK", []

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\Sent) "/" "Sent"', b'(\\Noselect) "/" "Parent"']

    def select(self, folder, readonly=False):
        assert readonly is True
        self.calls.append("examine")
        return "OK", [b"1"]

    def response(self, name):
        assert name == "UIDVALIDITY"
        return name, [b"42"]

    def uid(self, command, *args):
        self.calls.append(command.lower())
        if command.lower() == "search":
            return "OK", [b"9"]
        assert command.lower() == "fetch"
        if "RFC822.SIZE" in args[-1]:
            return "OK", [f"1 (UID 9 RFC822.SIZE {len(RAW)})".encode()]
        assert "BODY.PEEK[]" in args[-1]
        return "OK", [(b'1 (UID 9 FLAGS (\\Seen) INTERNALDATE "02-Nov-2026 10:00:00 +0000"', RAW), b")"]

    def logout(self):
        self.calls.append("logout")
        return "BYE", []


@pytest.fixture
def peer(monkeypatch):
    ScriptedImap.calls = []
    ScriptedImap.reject_login = False
    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", ScriptedImap)
    return ScriptedImap


def test_adapter_tls_folders_fetch_headers_and_repeat_identity(peer):
    adapter = YandexImapAdapter("tester@yandex.ru", "synthetic-only")
    adapter.check_connection()
    assert len(adapter.list_folders()) == 2
    first, second = adapter.fetch(50), adapter.fetch(50)
    assert len(first) == 2
    assert first[0].messages[0].id == second[0].messages[0].id
    assert first[0].messages[0].id != first[1].messages[0].id
    assert first[0].messages[0].subject == "Adapter"
    assert first[0].messages[0].message_id == "<adapter@example.test>"
    assert first[0].messages[0].flags == ["\\Seen"]
    assert "examine" in peer.calls
    assert not {"store", "append", "expunge", "select"} & set(peer.calls)


def test_adapter_never_surfaces_raw_login_error(peer):
    peer.reject_login = True
    with pytest.raises(ProviderError) as error:
        YandexImapAdapter("tester@yandex.ru", "synthetic-only").check_connection()
    assert "synthetic secret" not in str(error.value)
