"""Synthetic IMAP interruption/recovery and allowlisted diagnostics; no sockets."""

import imaplib
import json
import logging
import ssl
import threading

import pytest

from backend.app import create_app
from backend.diagnostics import CURRENT, ERROR_TYPES, REASONS, STAGES, SyncAttempt
from backend.models import ProviderError
from backend.provider import YandexImapAdapter
from backend.storage import Store
from test_backend import OWN, FakeSecrets, TestClient
from test_p1_fixes import state

PRIVATE = "synthetic-password TOKEN alice@private.test PrivateSubject PrivateBody RAW-IMAP-RESPONSE"


def raw(uid):
    return (
        f"From: alice@example.test\r\nTo: {OWN}\r\nSubject: PrivateSubject\r\n"
        f"Message-ID: <m{uid}@example.test>\r\nDate: Mon, 02 Nov 2026 10:00:00 +0000\r\n"
        f"Content-Type: text/plain\r\n\r\nPrivateBody {uid}"
    ).encode()


class Peer:
    def __init__(self):
        self.fault_stage = None
        self.fault = None
        self.fault_folder = None
        self.extra = False
        self.large_history = False
        self.logout_broken = False
        self.clients = []
        self.connections = 0

    def hit(self, operation, folder=None):
        if self.fault_stage == operation and (self.fault_folder is None or self.fault_folder == folder):
            if isinstance(self.fault, Exception):
                raise self.fault
            return self.fault
        return None

    def connect(self, host, port, ssl_context, timeout):
        self.connections += 1
        assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert timeout == 20
        self.hit("connect")
        client = Client(self)
        self.clients.append(client)
        return client


class Client:
    def __init__(self, peer):
        self.peer = peer
        self.folder = None
        self.closed = False
        self.logout_called = False

    def login(self, email, password):
        self.peer.hit("authenticate")
        return "OK", []

    def list(self):
        result = self.peer.hit("list_folders")
        return result if result is not None else ("OK", [b'() "/" "INBOX"', b'(\\Sent) "/" "Sent"'])

    def select(self, name, readonly):
        assert readonly is True
        self.folder = name.strip('"')
        result = self.peer.hit("select_folder", self.folder)
        return result if result is not None else ("OK", [b"2"])

    def response(self, name):
        assert name == "UIDVALIDITY"
        result = self.peer.hit("uidvalidity", self.folder)
        return result if result is not None else (name, [b"123"])

    def uid(self, command, *args):
        if command == "search":
            result = self.peer.hit("search", self.folder)
            inventory = (
                b" ".join(str(uid).encode() for uid in range(1, 52))
                if self.peer.large_history
                else b"1 2"
                if self.peer.extra
                else b"1"
            )
            return result if result is not None else ("OK", [inventory])
        assert command == "fetch"
        uid, query = args
        operation = (
            "fetch_size"
            if query == "(RFC822.SIZE)"
            else "fetch_flags"
            if query == "(UID FLAGS)"
            else "fetch_body"
        )
        result = self.peer.hit(operation, self.folder)
        if result is not None:
            return result
        if operation == "fetch_size":
            return "OK", [f"1 (UID {uid} RFC822.SIZE {len(raw(uid))})".encode()]
        if operation == "fetch_flags":
            return "OK", [f"1 (UID {uid} FLAGS (\\Seen))".encode()]
        assert query == "(UID FLAGS INTERNALDATE BODY.PEEK[])"
        return "OK", [
            (f'1 (UID {uid} FLAGS () INTERNALDATE "02-Nov-2026 10:00:00 +0000")'.encode(), raw(uid)),
            b")",
        ]

    def logout(self):
        self.logout_called = True
        if self.peer.logout_broken:
            raise imaplib.IMAP4.abort(PRIVATE)
        return "BYE", []

    def shutdown(self):
        self.closed = True


@pytest.fixture
def live_double(tmp_path, monkeypatch, caplog):
    peer = Peer()
    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", peer.connect)
    app = create_app(store=Store(tmp_path / "cache.db"), secret_store=FakeSecrets(), token="test-local-token")
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer test-local-token"})
    account = client.post("/api/accounts", json={"email": OWN, "password": "synthetic-password"}).json()["id"]
    path = f"/api/accounts/{account}/sync"
    assert client.post(path, json={"limit": 1}).status_code == 200
    chats, buckets = app.state.store.projections(account)
    chat = chats[0]["id"]
    app.state.store.set_thread(account, chat, buckets[chat][0]["thread_id"])
    caplog.set_level(logging.INFO, logger="email_messenger.sync")
    caplog.clear()
    return peer, client, app, account, path


def events(caplog):
    records = [record for record in caplog.records if record.name == "email_messenger.sync"]
    result = []
    for record in records:
        assert record.exc_info is None and record.args == ()
        value = json.loads(record.getMessage())
        assert set(value) == {
            "event",
            "attempt_id",
            "outcome",
            "stage",
            "error_type",
            "reason_code",
            "duration_ms",
        }
        assert (
            value["stage"] in STAGES
            and value["reason_code"] in REASONS
            and value["error_type"] in ERROR_TYPES
        )
        assert value["duration_ms"] >= 0
        assert len(value["attempt_id"]) == 32
        for secret in [
            OWN,
            "synthetic-password",
            "test-local-token",
            "alice@private.test",
            "PrivateSubject",
            "PrivateBody",
            "RAW-IMAP-RESPONSE",
        ]:
            assert secret not in record.getMessage()
        result.append(value)
    return result


@pytest.mark.parametrize(
    "operation,exception,kind,reason",
    [
        ("connect", TimeoutError(PRIVATE), "timeout", "network_timeout"),
        ("connect", ssl.SSLCertVerificationError(PRIVATE), "tls", "tls_verification_failed"),
        ("connect", ssl.SSLError(PRIVATE), "tls", "tls_failed"),
        ("authenticate", imaplib.IMAP4.error(PRIVATE), "authentication", "authentication_failed"),
        ("list_folders", imaplib.IMAP4.abort(PRIVATE), "connection", "connection_lost"),
        ("select_folder", ConnectionResetError(PRIVATE), "connection", "connection_lost"),
        ("uidvalidity", EOFError(PRIVATE), "connection", "connection_lost"),
        ("search", TimeoutError(PRIVATE), "timeout", "network_timeout"),
        ("fetch_size", BrokenPipeError(PRIVATE), "connection", "connection_lost"),
        ("fetch_body", imaplib.IMAP4.abort(PRIVATE), "connection", "connection_lost"),
        ("fetch_flags", EOFError(PRIVATE), "connection", "connection_lost"),
    ],
)
def test_interruption_preserves_cache_and_next_attempt_reconnects(
    live_double, caplog, operation, exception, kind, reason
):
    peer, client, app, account, path = live_double
    before = state(app.state.store)
    previous_connections = peer.connections
    peer.extra, peer.fault_stage, peer.fault = True, operation, exception
    peer.large_history = operation == "fetch_flags"
    response = client.post(path, json={"limit": 1})
    assert response.status_code == 502 and PRIVATE not in response.text
    assert peer.connections == previous_connections + 1  # no automatic retries
    after = state(app.state.store)
    for table in ("messages", "folders", "thread_ids", "chat_settings"):
        assert after[table] == before[table]
    assert app.state.store.account(account)["last_sync"] == before["accounts"][0][3]
    assert app.state.store.account(account)["coverage"] == "stale"
    assert all(instance.closed for instance in peer.clients)
    failure = events(caplog)[-1]
    assert (failure["stage"], failure["error_type"], failure["reason_code"]) == (operation, kind, reason)
    assert response.headers["X-Sync-Attempt-ID"] == failure["attempt_id"]
    peer.fault_stage, peer.fault = None, None
    recovered = client.post(path, json={"limit": 1})
    assert recovered.status_code == 200 and recovered.json()["freshness"] == "current"
    success = events(caplog)[-1]
    assert success["outcome"] == "success"
    assert success["attempt_id"] != failure["attempt_id"]
    assert recovered.headers["X-Sync-Attempt-ID"] == success["attempt_id"]
    assert peer.connections == previous_connections + 2
    # One physical copy per supported folder and UID; repeat sync adds none.
    count = app.state.store.db.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert count == (102 if peer.large_history else 4)
    assert client.post(path, json={"limit": 1}).status_code == 200
    assert app.state.store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == count
    assert state(app.state.store)["chat_settings"] == before["chat_settings"]
    assert CURRENT.get() is None


@pytest.mark.parametrize(
    "operation,status,reason",
    [
        ("list_folders", "NO", "list_failed"),
        ("select_folder", "NO", "select_failed"),
        ("search", "NO", "search_failed"),
        ("search", "BAD", "search_failed"),
        ("fetch_size", "NO", "fetch_size_failed"),
        ("fetch_body", "NO", "fetch_body_failed"),
        ("fetch_body", "BAD", "fetch_body_failed"),
        ("fetch_flags", "NO", "fetch_flags_failed"),
    ],
)
def test_no_bad_status_is_visible_without_partial_commit(live_double, caplog, operation, status, reason):
    peer, client, app, _, path = live_double
    before = state(app.state.store)
    peer.extra, peer.fault_stage, peer.fault = True, operation, (status, [PRIVATE.encode()])
    peer.large_history = operation == "fetch_flags"
    response = client.post(path, json={"limit": 1})
    assert response.status_code == 502 and PRIVATE not in response.text
    assert state(app.state.store)["messages"] == before["messages"]
    failure = events(caplog)[-1]
    assert failure["stage"] == operation and failure["reason_code"] == reason
    assert failure["error_type"] == "protocol"


@pytest.mark.parametrize("inventory", [None, [], [None], [b"garbage"], [b"1 1"], [b"0"]])
def test_invalid_search_response_never_means_empty_folder(live_double, caplog, inventory):
    peer, client, app, _, path = live_double
    before = state(app.state.store)
    peer.fault_stage, peer.fault = "search", ("OK", inventory)
    assert client.post(path, json={}).status_code == 502
    assert state(app.state.store)["messages"] == before["messages"]
    assert events(caplog)[-1]["reason_code"] == "search_invalid"


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        [None],
        [(b"UID 2 FLAGS ()",)],
        [(b"UID 999 FLAGS ()", raw("999"))],
        [(b"UID 1 FLAGS ()", None)],
    ],
)
def test_incomplete_or_wrong_uid_fetch_is_rejected(live_double, caplog, payload):
    peer, client, app, _, path = live_double
    before = state(app.state.store)
    peer.fault_stage, peer.fault = "fetch_body", ("OK", payload)
    assert client.post(path, json={}).status_code == 502
    assert state(app.state.store)["messages"] == before["messages"]
    assert events(caplog)[-1]["reason_code"] == "fetch_body_failed"


def test_unsolicited_literal_does_not_replace_requested_uid(live_double):
    peer, client, app, _, path = live_double
    peer.fault_stage, peer.fault = (
        "fetch_body",
        ("OK", [(b"2 (UID 999 FLAGS ())", raw("999")), (b"1 (UID 1 FLAGS ())", raw("1"))]),
    )
    assert client.post(path, json={"limit": 1}).status_code == 200
    bodies = [json.loads(r[0])["body"] for r in app.state.store.db.execute("SELECT payload FROM messages")]
    assert all(body == "PrivateBody 1" for body in bodies)


def test_late_sent_failure_and_broken_logout_preserve_primary_stage(live_double, caplog):
    peer, client, app, _, path = live_double
    before = state(app.state.store)
    peer.extra, peer.logout_broken = True, True
    peer.fault_stage, peer.fault_folder, peer.fault = "search", "Sent", TimeoutError(PRIVATE)
    assert client.post(path, json={"limit": 1}).status_code == 502
    assert state(app.state.store)["messages"] == before["messages"]
    assert peer.clients[-1].closed
    logged = events(caplog)
    assert logged[-2]["event"] == "sync_cleanup_error"
    assert logged[-2]["stage"] == "cleanup"
    assert logged[-1]["stage"] == "search" and logged[-1]["reason_code"] == "network_timeout"
    assert logged[-2]["attempt_id"] == logged[-1]["attempt_id"]
    peer.fault_stage, peer.logout_broken = None, False
    assert client.post(path, json={"limit": 1}).status_code == 200


def test_broken_logout_always_forces_local_shutdown(monkeypatch):
    peer = Peer()
    peer.logout_broken = True
    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", peer.connect)
    YandexImapAdapter(OWN, "synthetic-password").check_connection()
    assert peer.clients[-1].logout_called and peer.clients[-1].closed


def test_unknown_exception_never_reaches_traceback_or_response(live_double, caplog, monkeypatch):
    _, client, app, _, path = live_double
    before = state(app.state.store)

    def fail(*args, **kwargs):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr("backend.provider.YandexImapAdapter.fetch", fail)
    response = client.post(path, json={})
    assert response.status_code == 500 and PRIVATE not in response.text
    assert state(app.state.store)["messages"] == before["messages"]
    assert events(caplog)[-1]["reason_code"] == "unexpected_error"


def test_diagnostic_allowlist_rejects_arbitrary_error_metadata(caplog):
    caplog.set_level(logging.INFO, logger="email_messenger.sync")
    with pytest.raises(ProviderError):
        with SyncAttempt():
            raise ProviderError(PRIVATE, reason_code=PRIVATE, error_type=PRIVATE)
    logged = events(caplog)[-1]
    assert logged["error_type"] == "provider" and logged["reason_code"] == "provider_error"


def test_busy_attempt_has_own_id_and_does_not_reconnect(live_double, caplog):
    peer, client, app, account, path = live_double
    lock = app.state.sync_locks.setdefault(account, threading.Lock())
    lock.acquire()
    before = peer.connections
    try:
        response = client.post(path, json={})
    finally:
        lock.release()
    assert response.status_code == 409 and peer.connections == before
    assert events(caplog)[-1]["reason_code"] == "sync_busy"
    assert response.headers["X-Sync-Attempt-ID"] == events(caplog)[-1]["attempt_id"]
    assert client.post(path, json={}).status_code == 200


def test_valid_empty_search_can_commit_an_authoritative_empty_folder(live_double, caplog):
    peer, client, app, _, path = live_double
    peer.fault_stage, peer.fault = "search", ("OK", [b""])
    assert client.post(path, json={}).status_code == 200
    assert app.state.store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    assert events(caplog)[-1]["outcome"] == "success"


def test_sql_failure_diagnostic_identifies_apply_stage_and_allows_recovery(live_double, caplog):
    _, client, app, _, path = live_double
    before = state(app.state.store)
    with app.state.store.db:
        app.state.store.db.execute(
            "CREATE TRIGGER qa_abort BEFORE INSERT ON messages BEGIN SELECT RAISE(ABORT,'PrivateBody'); END"
        )
    response = client.post(path, json={})
    assert response.status_code == 503 and "PrivateBody" not in response.text
    assert state(app.state.store)["messages"] == before["messages"]
    logged = events(caplog)[-1]
    assert (logged["stage"], logged["error_type"], logged["reason_code"]) == (
        "apply_snapshot",
        "storage",
        "cache_write_failed",
    )
    with app.state.store.db:
        app.state.store.db.execute("DROP TRIGGER qa_abort")
    assert client.post(path, json={}).status_code == 200


def test_failure_to_save_error_state_does_not_mask_primary_network_failure(live_double, caplog, monkeypatch):
    import sqlite3

    peer, client, app, account, path = live_double
    before = state(app.state.store)
    peer.fault_stage, peer.fault = "search", TimeoutError(PRIVATE)

    def unavailable(*args):
        raise sqlite3.OperationalError(PRIVATE)

    monkeypatch.setattr(app.state.store, "error", unavailable)
    response = client.post(path, json={})
    assert response.status_code == 502
    assert state(app.state.store)["messages"] == before["messages"]
    logged = events(caplog)
    assert logged[-2]["event"] == "sync_state_error"
    assert logged[-2]["reason_code"] == "cache_error_state_failed"
    assert logged[-1]["stage"] == "search" and logged[-1]["reason_code"] == "network_timeout"
    assert logged[-1]["attempt_id"] == logged[-2]["attempt_id"]
    assert client.get("/api/accounts").json()["accounts"][0]["freshness"] == "stale"
    assert account not in app.state.synced_accounts


def test_imap_abort_wrapping_timeout_keeps_safe_underlying_classification(live_double, caplog):
    peer, client, app, _, path = live_double
    before = state(app.state.store)
    wrapped = imaplib.IMAP4.abort(PRIVATE)
    wrapped.__cause__ = TimeoutError(PRIVATE)
    peer.fault_stage, peer.fault = "fetch_body", wrapped
    assert client.post(path, json={}).status_code == 502
    assert state(app.state.store)["messages"] == before["messages"]
    logged = events(caplog)[-1]
    assert logged["stage"] == "fetch_body"
    assert logged["error_type"] == "timeout" and logged["reason_code"] == "network_timeout"
