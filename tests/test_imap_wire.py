"""Real imaplib over a controlled loopback TLS server, never a provider account."""

import shutil
import socket
import ssl
import subprocess
import threading
from pathlib import Path

import pytest

from backend.provider import YandexImapAdapter

RAW = (
    b"From: Alice <alice@example.test>\r\n"
    b"To: Tester <tester@example.test>\r\n"
    b"Subject: Controlled TLS mail\r\n"
    b"Message-ID: <wire-1@example.test>\r\n"
    b"Date: Mon, 02 Nov 2026 10:00:00 +0000\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n\r\nHello from controlled IMAP.\r\n"
)


@pytest.fixture
def imap_server(tmp_path: Path):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl required for controlled TLS integration test")
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    try:
        listener = socket.socket()
    except PermissionError:
        pytest.skip("Sandbox forbids network sockets; run this TLS integration test locally")
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    listener.settimeout(0.2)
    commands, errors = [], []
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                with tls.wrap_socket(connection, server_side=True) as conn:
                    conn.settimeout(3)
                    stream = conn.makefile("rwb", buffering=0)
                    stream.write(b"* OK Controlled IMAP ready\r\n")
                    while line := stream.readline():
                        tag, command = line.rstrip(b"\r\n").split(b" ", 1)
                        upper = command.upper()
                        # Record only command verbs, never LOGIN arguments.
                        commands.append(upper.split(b" ", 1)[0])
                        if upper.startswith(b"CAPABILITY"):
                            stream.write(b"* CAPABILITY IMAP4rev1\r\n")
                        elif upper.startswith(b"LOGIN"):
                            pass
                        elif upper.startswith(b"LIST"):
                            stream.write(b'* LIST (\\HasNoChildren) "/" "INBOX"\r\n')
                            stream.write(b'* LIST (\\Sent) "/" "Sent"\r\n')
                        elif upper.startswith(b"EXAMINE"):
                            stream.write(
                                b"* FLAGS (\\Seen)\r\n* 1 EXISTS\r\n* OK [UIDVALIDITY 101] stable\r\n"
                            )
                        elif upper.startswith(b"UID SEARCH"):
                            stream.write(b"* SEARCH 7\r\n")
                        elif upper.startswith(b"UID FETCH") and b"RFC822.SIZE" in upper:
                            stream.write(b"* 1 FETCH (UID 7 RFC822.SIZE " + str(len(RAW)).encode() + b")\r\n")
                        elif upper.startswith(b"UID FETCH"):
                            assert b"BODY.PEEK[]" in upper
                            prefix = b'* 1 FETCH (UID 7 FLAGS () INTERNALDATE "02-Nov-2026 10:00:00 +0000" BODY[] {'
                            stream.write(prefix + str(len(RAW)).encode() + b"}\r\n" + RAW + b")\r\n")
                        elif upper.startswith(b"LOGOUT"):
                            stream.write(
                                b"* BYE Controlled server closing\r\n" + tag + b" OK LOGOUT completed\r\n"
                            )
                            break
                        else:
                            stream.write(tag + b" BAD unsupported command\r\n")
                            continue
                        stream.write(tag + b" OK completed\r\n")
            except Exception as exc:
                if not stop.is_set():
                    errors.append(type(exc).__name__)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield listener.getsockname()[1], cert, commands, errors
    stop.set()
    listener.close()
    thread.join(timeout=4)


def test_actual_imap_tls_protocol_read_only(imap_server, monkeypatch):
    port, cert, commands, errors = imap_server
    trusted = ssl.create_default_context(cafile=str(cert))
    monkeypatch.setattr("backend.provider.ssl.create_default_context", lambda: trusted)
    adapter = YandexImapAdapter("tester@example.test", "synthetic-only-password")
    adapter.host, adapter.port = "127.0.0.1", port
    adapter.check_connection()
    assert {f["role"] for f in adapter.list_folders()} == {"inbox", "sent"}
    snapshots = adapter.fetch(50)
    assert len(snapshots) == 2
    inbox = next(s for s in snapshots if s.role == "inbox")
    assert inbox.uidvalidity == "101"
    assert inbox.all_uids == ["7"]
    assert inbox.messages[0].subject == "Controlled TLS mail"
    assert inbox.messages[0].message_id == "<wire-1@example.test>"
    assert "Hello from controlled IMAP." in inbox.messages[0].body
    assert inbox.messages[0].in_inbox
    assert b"EXAMINE" in commands
    assert not ({b"SELECT", b"STORE", b"APPEND", b"EXPUNGE"} & set(commands))
    assert errors == []
