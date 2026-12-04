"""SMTP-001: real adapter logic + synthetic IMAP/SMTP, no sockets/secrets."""

import ssl
import threading
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime
from email import policy
from email.parser import BytesParser
from uuid import uuid4

import pytest

from backend.app import create_app
from backend.models import FolderSnapshot
from backend.normalize import normalize
from backend.storage import Store
from test_backend import OWN, FakeSecrets, TestClient, message, snap


class Server:
    def __init__(self):
        self.messages, self.smtp_wires, self.append_wires = {}, [], []
        self.folder = "Outbound.Archive"
        self.uid = 100
        self.auto_copy = False
        self.mode = "ok"
        self.hidden = False
        self.special_use = True
        self.extended_only = False
        self.uidplus = True
        self.ack_throws = False
        self.rewrite = None
        self.search_barrier = None
        self.append_entered, self.append_release = threading.Event(), threading.Event()
        self.pause_append = False
        self.commands = []
        self.clients = []
        self.smtp_calls = 0
        self.inbox = [
            message("1", mid="<root-a@example.test>", subject="Same"),
            message("2", mid="<root-b@example.test>", subject="Same"),
        ]

    def add(self, wire):
        self.uid += 1
        self.messages[str(self.uid)] = self.rewrite(wire) if self.rewrite else wire
        return str(self.uid)

    def smtp(self, email, password):
        server = self

        class Transport:
            def send(self, prepared):
                server.smtp_calls += 1
                server.smtp_wires.append(prepared.wire)
                if server.auto_copy:
                    server.add(prepared.wire)

        return Transport()

    def reader(self, email, password):
        server = self

        class Reader:
            def check_connection(self):
                pass

            def fetch(self, limit, cached=None):
                normalized = [
                    normalize(wire, OWN, server.folder, "10", uid, ["\\Seen"], "sent")
                    for uid, wire in server.messages.items()
                ]
                return [
                    snap(server.inbox),
                    FolderSnapshot(server.folder, "sent", "10", list(server.messages), normalized[-limit:]),
                ]

        return Reader()

    def ssl(self, host, port, ssl_context, timeout):
        assert (host, port, timeout) == ("imap.yandex.com", 993, 20)
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED and ssl_context.check_hostname
        client = Client(self)
        self.clients.append(client)
        return client


class Client:
    capabilities = (b"IMAP4rev1", b"SPECIAL-USE", b"UIDPLUS")

    def __init__(self, server):
        self.server = server
        self.closed = False

    def login(self, email, password):
        return "OK", []

    def list(self, *args):
        s = self.server
        special = s.special_use and (not s.extended_only or bool(args))
        s.commands.append("LIST_EXTENDED" if args else "LIST")
        return "OK", [b'() "/" "INBOX"', f'({chr(92) + "Sent" if special else ""}) "/" "{s.folder}"'.encode()]

    def select(self, folder, readonly=False):
        assert readonly is True
        assert folder == '"' + self.server.folder + '"'
        self.server.commands.append("EXAMINE")
        return "OK", [str(len(self.server.messages)).encode()]

    def response(self, code):
        if code == "UIDVALIDITY":
            return code, [b"10"]
        assert code == "APPENDUID"
        if self.server.ack_throws:
            raise OSError("private raw ack")
        return code, [f"10 {self.server.uid}".encode()] if self.server.uidplus else None

    def uid(self, command, *args):
        s = self.server
        if command == "search":
            s.commands.append("SEARCH")
            if s.search_barrier:
                s.search_barrier.wait(timeout=3)
            values = []
            if not s.hidden:
                for uid, wire in list(s.messages.items()):
                    mail = BytesParser(policy=policy.default).parsebytes(wire)
                    # Production query uses only exact correlation header values;
                    # emulate IMAP substring HEADER search, then adapter validates.
                    if args == (None, "ALL") or any(
                        str(mail.get(args[i + 1], "")).find(args[i + 2].strip('"')) >= 0
                        for i, arg in enumerate(args)
                        if arg == "HEADER"
                    ):
                        values.append(uid)
            return "OK", [" ".join(values).encode()]
        assert command == "fetch"
        uid, query = args
        wire = s.messages[uid]
        s.commands.append("FETCH_PEEK" if "BODY.PEEK[]" in query else "FETCH_SIZE")
        if "RFC822.SIZE" in query:
            return "OK", [f"1 (UID {uid} RFC822.SIZE {len(wire)})".encode()]
        if "HEADER.FIELDS" in query:
            mail = BytesParser(policy=policy.default).parsebytes(wire)
            headers = (
                "".join(
                    f"{key}: {mail[key]}\r\n"
                    for key in ("Message-ID", "X-Email-Messenger-Send-ID")
                    if key in mail
                ).encode()
                + b"\r\n"
            )
            return "OK", [(f"1 (UID {uid} BODY[HEADER.FIELDS]".encode(), headers), b")"]
        assert "BODY.PEEK[]" in query
        return "OK", [(f"1 (UID {uid} FLAGS (\\Seen) BODY[] {{{len(wire)}}}".encode(), wire), b")"]

    def append(self, folder, flags, date_time, wire):
        s = self.server
        assert folder == '"' + s.folder + '"' and flags == "(\\Seen)"
        assert isinstance(date_time, datetime) and date_time.tzinfo is not None
        s.commands.append("APPEND")
        s.append_wires.append(wire)
        s.append_entered.set()
        if s.pause_append:
            assert s.append_release.wait(timeout=5)
        if s.mode == "reject":
            return "NO", [b"private response mailbox/credentials"]
        if s.mode == "timeout":
            raise TimeoutError("private raw response")
        s.add(wire)
        if s.mode == "lost_ack":
            raise ConnectionResetError("private raw response")
        return "OK", [b"append completed"]

    def logout(self):
        return "BYE", []

    def shutdown(self):
        self.closed = True


@pytest.fixture
def env(tmp_path, monkeypatch):
    server = Server()
    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", server.ssl)
    store = Store(tmp_path / "smtp001.db")
    app = create_app(
        store=store,
        provider_factory=server.reader,
        secret_store=FakeSecrets(),
        token="test-token",
        sending_enabled=True,
        transport_factory=server.smtp,
    )
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer test-token"})
    account = client.post("/api/accounts", json={"email": OWN, "password": "synthetic-only"}).json()["id"]
    client.post(f"/api/accounts/{account}/sync", json={})
    chat = client.get(f"/api/accounts/{account}/chats").json()["chats"][0]["id"]
    return server, store, app, client, account, chat


def payload(chat, **changes):
    return {
        "request_id": str(uuid4()),
        "chat_id": chat,
        "mode": "new",
        "subject": "Same",
        "body": "Привет SMTP-001",
        **changes,
    }


def send(env, *, writes=False, **changes):
    server, store, app, client, account, chat = env
    data = payload(chat, **changes)
    if writes:
        app.state.sent_service.scope = (account, data["request_id"])
    result = client.post(f"/api/accounts/{account}/send", json=data)
    return data, result


def sent(env, data, action="check", **extra):
    return env[3].post(
        f"/api/accounts/{env[4]}/sends/{data['request_id']}/sent", json={"action": action, **extra}
    )


def history(env):
    return env[3].get(f"/api/accounts/{env[4]}/chats/{env[5]}").json()


def test_smtp_acceptance_auto_server_copy_found_without_append(env):
    env[0].auto_copy = True
    data, result = send(env, writes=True)
    assert result.status_code == 202
    assert result.json()["send"]["status"] == "accepted"
    assert result.json()["send"]["sent_persistence"] == "persisted"
    assert not env[0].append_wires and env[0].smtp_calls == 1
    assert len(history(env)["messages"]) == 3


def test_absent_copy_appends_original_mime_to_provider_flagged_folder(env):
    server, store, app, client, account, _ = env
    data, result = send(env, writes=True)
    assert result.status_code == 202
    assert result.json()["send"]["sent_persistence"] == "persisted"
    assert server.append_wires == server.smtp_wires
    assert len(server.messages) == 1 and server.folder != "Sent"
    assert server.commands.index("SEARCH") < server.commands.index("APPEND")
    assert all(c.closed for c in server.clients)
    for _ in range(3):
        client.post(f"/api/accounts/{account}/sync", json={})
        sent(env, data, "persist")
    assert len(server.append_wires) == server.smtp_calls == 1
    assert len(history(env)["messages"]) == 3
    assert (
        store.db.execute("SELECT count(*) FROM messages WHERE folder=?", (server.folder,)).fetchone()[0] == 1
    )


@pytest.mark.parametrize("mode", ["timeout", "lost_ack"])
def test_unknown_append_is_not_retried_on_absence_sync_or_restart(env, mode):
    server, store, app, client, account, _ = env
    server.mode = mode
    data, result = send(env, writes=True)
    assert result.status_code == 202 and result.json()["send"]["status"] == "accepted"
    assert result.json()["send"]["sent_persistence"] == "uncertain"
    assert len(server.append_wires) == 1
    server.hidden = True
    sent(env, data, "persist")
    assert len(server.append_wires) == 1
    assert len(history(env)["messages"]) == 3  # local outgoing retained
    restarted = create_app(
        store=Store(store.path),
        provider_factory=server.reader,
        secret_store=FakeSecrets(),
        token="restart",
        sent_append_scope=(account, data["request_id"]),
        transport_factory=server.smtp,
    )
    restarted.state.secrets.put(account, "synthetic-only")
    other = TestClient(restarted, "http://127.0.0.1:8765", {"Authorization": "Bearer restart"})
    result = other.post(
        f"/api/accounts/{account}/sends/{data['request_id']}/sent",
        json={"action": "persist", "retry_rejected": True},
    )
    assert result.json()["send"]["sent_persistence"] == "uncertain"
    assert len(server.append_wires) == server.smtp_calls == 1
    if mode == "lost_ack":
        server.hidden = False
        result = other.post(
            f"/api/accounts/{account}/sends/{data['request_id']}/sent", json={"action": "check"}
        )
        assert result.json()["send"]["sent_persistence"] == "persisted"
        assert len(server.append_wires) == server.smtp_calls == 1


def test_append_refusal_is_sent_failure_not_smtp_failure(env):
    server = env[0]
    server.mode = "reject"
    data, result = send(env, writes=True)
    assert result.status_code == 202 and result.json()["send"]["status"] == "accepted"
    assert result.json()["send"]["sent_persistence"] == "failed"
    assert result.json()["send"]["sent_reason_code"] == "append_rejected"
    assert history(env)["messages"][-1]["send_status"] == "accepted"
    sent(env, data, "persist")
    assert len(server.append_wires) == 1 and server.smtp_calls == 1
    server.mode = "ok"
    assert sent(env, data, "persist", retry_rejected=True).json()["send"]["sent_persistence"] == "persisted"
    assert len(server.append_wires) == 2 and server.smtp_calls == 1


def test_default_readonly_scope_and_smtp_flag_never_enable_append(env):
    server, store, app, client, account, _ = env
    data, result = send(env)
    assert result.json()["send"]["sent_persistence"] == "pending"
    assert not server.append_wires and not server.clients  # no extra IMAP sweep
    assert sent(env, data).json()["send"]["sent_persistence"] == "pending"
    assert sent(env, data, "persist").status_code == 403
    assert not server.append_wires
    other = payload(env[5])
    app.state.sent_service.scope = (account, other["request_id"])
    assert sent(env, data, "persist").status_code == 403
    assert not server.append_wires and server.smtp_calls == 1


def test_no_bulk_restore_of_two_preexisting_delivered_outbox_records(env):
    server, store, app, client, account, _ = env
    first, _ = send(env)
    second, _ = send(env)
    for _ in range(2):
        client.post(f"/api/accounts/{account}/sync", json={})
    assert len(history(env)["messages"]) == 4 and not server.append_wires
    assert store.db.execute("SELECT count(*) FROM sent_persistence").fetchone()[0] == 0
    restarted = create_app(
        store=Store(store.path), secret_store=FakeSecrets(), token="restart", transport_factory=server.smtp
    )
    assert restarted.state.send_service.outbox.get(account, first["request_id"])["status"] == "accepted"
    assert restarted.state.send_service.outbox.get(account, second["request_id"])["status"] == "accepted"
    assert not server.append_wires and server.smtp_calls == 2


def test_crash_after_claim_is_uncertain_and_never_replayed(env):
    server, store, app, client, account, _ = env
    data, _ = send(env)
    state = app.state.send_service.outbox.sent_state
    row = app.state.send_service.outbox.get(account, data["request_id"])
    state.ensure(row)
    assert state.claim(account, data["request_id"])
    restarted = create_app(
        store=Store(store.path),
        provider_factory=server.reader,
        secret_store=FakeSecrets(),
        token="restart",
        sent_append_scope=(account, data["request_id"]),
        transport_factory=server.smtp,
    )
    restarted.state.secrets.put(account, "synthetic-only")
    other = TestClient(restarted, "http://127.0.0.1:8765", {"Authorization": "Bearer restart"})
    result = other.post(
        f"/api/accounts/{account}/sends/{data['request_id']}/sent", json={"action": "persist"}
    )
    assert result.json()["send"]["sent_persistence"] == "uncertain"
    assert not server.append_wires and server.smtp_calls == 1


def test_concurrent_reconciliation_claims_one_append(env):
    server, store, app, client, account, _ = env
    data, _ = send(env)
    app.state.sent_service.scope = (account, data["request_id"])
    server.search_barrier = threading.Barrier(2)
    server.pause_append = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(app.state.sent_service.process, account, data["request_id"], persist=True)
            for _ in range(2)
        ]
        try:
            done, _ = wait(futures, timeout=3, return_when=FIRST_COMPLETED)
            assert done and server.append_entered.wait(timeout=2)
            assert len(server.append_wires) == 1
        finally:
            server.append_release.set()
        results = [f.result(timeout=3) for f in futures]
    assert any(r["state"] == "persisted" for r in results)
    assert len(server.append_wires) == server.smtp_calls == 1


def test_same_subject_independent_threads_append_separately_with_headers_unchanged(env):
    server, store, app, client, account, chat = env
    details = history(env)
    root = next(m for m in details["messages"] if m["message_id"] == "<root-a@example.test>")
    reply_data, reply_result = send(
        env, writes=True, mode="reply", reply_message_id=root["id"], thread_id=root["thread_id"]
    )
    fresh_data, fresh_result = send(env, writes=True)
    assert reply_result.status_code == fresh_result.status_code == 202
    assert len(server.append_wires) == server.smtp_calls == 2
    for original, appended in zip(server.smtp_wires, server.append_wires):
        assert original == appended
    reply = BytesParser(policy=policy.default).parsebytes(server.append_wires[0])
    fresh = BytesParser(policy=policy.default).parsebytes(server.append_wires[1])
    assert str(reply["Subject"]) == str(fresh["Subject"]) == "Same"
    assert str(reply["In-Reply-To"]) == str(reply["References"]) == "<root-a@example.test>"
    assert fresh["References"] is None and fresh["In-Reply-To"] is None
    assert reply["Message-ID"] != fresh["Message-ID"]
    client.post(f"/api/accounts/{account}/sync", json={})
    sent_messages = [m for m in history(env)["messages"] if m["direction"] == "outgoing"]
    assert len(sent_messages) == 2 and len({m["thread_id"] for m in sent_messages}) == 2


@pytest.mark.parametrize("uidplus,ack_throws", [(False, False), (True, True)])
def test_tagged_ok_persists_even_without_appenduid_or_optional_ack_parse(env, uidplus, ack_throws):
    env[0].uidplus, env[0].ack_throws = uidplus, ack_throws
    data, result = send(env, writes=True)
    assert result.json()["send"]["sent_persistence"] == "persisted"
    assert sent(env, data, "persist").json()["send"]["sent_persistence"] == "persisted"
    assert len(env[0].append_wires) == 1


def test_special_use_extended_query_and_no_name_only_write(env):
    server = env[0]
    server.folder = "Sent"
    server.special_use = False
    data, result = send(env, writes=True)
    assert result.json()["send"]["sent_persistence"] == "failed"
    assert result.json()["send"]["sent_reason_code"] == "sent_folder_unresolved"
    assert not server.append_wires
    server.special_use, server.extended_only = True, True
    assert sent(env, data, "persist").json()["send"]["sent_persistence"] == "persisted"
    assert "LIST_EXTENDED" in server.commands and len(server.append_wires) == 1


def test_server_mime_date_and_id_rewrite_with_origin_marker_is_detected_without_append(env):
    server = env[0]

    def rewrite(wire):
        m = BytesParser(policy=policy.SMTP).parsebytes(wire)
        m.replace_header("Message-ID", "<rewritten@example.test>")
        m.replace_header("Date", "Mon, 02 Nov 2026 00:00:00 +0000")
        body = m.get_content()
        m.set_content(body, charset="utf-8", cte="base64")
        return m.as_bytes()

    server.auto_copy, server.rewrite = True, rewrite
    data, result = send(env, writes=True)
    assert result.json()["send"]["sent_persistence"] == "persisted"
    assert not server.append_wires and server.smtp_calls == 1
    assert len(history(env)["messages"]) == 3


def test_conflicting_candidate_is_uncertain_not_permission_to_append(env):
    server = env[0]

    def rewrite(wire):
        m = BytesParser(policy=policy.SMTP).parsebytes(wire)
        m.set_content("Different payload", charset="utf-8")
        return m.as_bytes()

    server.auto_copy, server.rewrite = True, rewrite
    data, result = send(env, writes=True)
    assert result.json()["send"]["sent_persistence"] == "uncertain"
    assert result.json()["send"]["sent_reason_code"] == "sent_candidate_mismatch"
    assert not server.append_wires and server.smtp_calls == 1


def test_no_sensitive_imap_exception_logging(env, caplog, monkeypatch):
    data, _ = send(env)

    def broken(*args, **kwargs):
        raise OSError("SECRET password alice@example.test raw subject/body/imap")

    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", broken)
    result = sent(env, data)
    assert result.status_code == 200 and result.json()["send"]["status"] == "accepted"
    assert result.json()["send"]["sent_persistence"] == "failed"
    assert "SECRET" not in result.text and "SECRET" not in caplog.text
    assert not env[0].append_wires and env[0].smtp_calls == 1


def test_late_probe_error_or_pending_result_never_downgrades_positive_ack(env):
    server, store, app, client, account, _ = env
    data, _ = send(env, writes=True)
    state = app.state.send_service.outbox.sent_state
    assert state.mark(account, data["request_id"], "failed", "sent_probe_failed")["state"] == "persisted"
    assert (
        state.mark(account, data["request_id"], "uncertain", "append_result_unknown")["state"] == "persisted"
    )
    assert state.mark(account, data["request_id"], "pending", "sent_not_found")["state"] == "persisted"
    assert len(server.append_wires) == 1


def test_stale_read_only_probe_cannot_release_an_append_claim(env):
    server, store, app, client, account, _ = env
    data, _ = send(env)
    state = app.state.send_service.outbox.sent_state
    state.ensure(app.state.send_service.outbox.get(account, data["request_id"]))
    assert state.claim(account, data["request_id"])
    assert state.mark(account, data["request_id"], "pending", "sent_not_found")["state"] == "persisting"
    assert state.mark(account, data["request_id"], "failed", "sent_probe_failed")["state"] == "persisting"
    assert not state.claim(account, data["request_id"])


def test_sent_bookkeeping_exception_never_reports_a_confirmed_smtp_as_failed(env, monkeypatch):
    server, store, app, client, account, _ = env

    def fail(*args, **kwargs):
        raise OSError("PRIVATE raw details")

    monkeypatch.setattr(app.state.sent_service, "process", fail)
    data, response = send(env, writes=True)
    assert response.status_code == 202
    assert response.json()["send"]["status"] == "accepted"
    assert response.json()["send"]["sent_persistence"] == "uncertain"
    assert "PRIVATE" not in response.text
    assert not server.append_wires and server.smtp_calls == 1


def test_normal_reader_rediscovers_extended_only_sent_after_persistence(env, monkeypatch):
    from backend.provider import YandexImapAdapter

    server = env[0]
    server.extended_only = True
    data, result = send(env, writes=True)
    assert result.json()["send"]["sent_persistence"] == "persisted"
    original_select = Client.select

    def select(self, folder, readonly=False):
        if folder == '"INBOX"' and readonly:
            return "OK", [b"0"]
        return original_select(self, folder, readonly)

    monkeypatch.setattr(Client, "select", select)
    snapshots = YandexImapAdapter(OWN, "synthetic").fetch(50)
    assert {folder.name for folder in snapshots} == {"INBOX", server.folder}
    assert next(folder for folder in snapshots if folder.name == server.folder).role == "sent"
    assert len(server.append_wires) == 1


@pytest.mark.parametrize(
    "fault,expected_type,status",
    [
        ("NO", "protocol", "NO"),
        ("BAD", "protocol", "BAD"),
        ("missing", "response", "OK"),
        ("none", "response", "OK"),
        ("text", "response", "OK"),
        ("timeout", "timeout", "none"),
        ("abort", "connection", "none"),
        ("bad_exception", "protocol", "none"),
    ],
)
def test_search_failure_diagnostics_and_readonly_recovery(
    env, monkeypatch, caplog, fault, expected_type, status
):
    import imaplib
    import json
    import logging

    caplog.set_level(logging.INFO, logger="email_messenger.sync")
    data, _ = send(env)
    original = Client.uid
    before = [m["id"] for m in history(env)["messages"]]

    def failing(self, command, *args):
        if command != "search":
            return original(self, command, *args)
        if fault in ("NO", "BAD"):
            return fault, [b"PRIVATE raw response address@example.test"]
        if fault == "missing":
            return "OK", []
        if fault == "none":
            return "OK", [None]
        if fault == "text":
            return "OK", ["private"]
        error = {"timeout": TimeoutError, "abort": imaplib.IMAP4.abort, "bad_exception": imaplib.IMAP4.error}[
            fault
        ]
        raise error("PRIVATE raw query message-id@example.test")

    monkeypatch.setattr(Client, "uid", failing)
    response = sent(env, data)
    result = response.json()["send"]
    assert (
        result["status"],
        result["sent_persistence"],
        result["sent_reason_code"],
        result["sent_attempt_count"],
    ) == ("accepted", "failed", "sent_search_failed", 0)
    event = [json.loads(r.message) for r in caplog.records if '"event":"sent_probe"' in r.message][-1]
    assert (event["stage"], event["error_type"], event["imap_status"]) == (
        "sent_search",
        expected_type,
        status,
    )
    assert len(event["attempt_id"]) == 32 and event["duration_ms"] >= 0
    assert "PRIVATE" not in caplog.text and "@example.test" not in caplog.text
    assert before == [m["id"] for m in history(env)["messages"]]
    monkeypatch.setattr(Client, "uid", original)
    recovery = sent(env, data).json()["send"]
    assert recovery["sent_persistence"] == "pending" and recovery["sent_reason_code"] == "sent_not_found"
    assert recovery["sent_attempt_count"] == 0
    assert len(env[0].clients) >= 2 and all(c.closed for c in env[0].clients)
    assert not env[0].append_wires and env[0].smtp_calls == 1


@pytest.mark.parametrize(
    "operation,reason,stage",
    [
        ("connect", "connect_failed", "connect"),
        ("login", "authenticate_failed", "authenticate"),
        ("list", "sent_folder_discovery_failed", "sent_folder_discovery"),
        ("select", "sent_select_failed", "sent_select"),
        ("fetch", "sent_fetch_failed", "sent_fetch"),
    ],
)
def test_sent_stage_exceptions_are_distinguished(env, monkeypatch, caplog, operation, reason, stage):
    import json
    import logging

    caplog.set_level(logging.INFO, logger="email_messenger.sync")
    data, _ = send(env)
    env[0].add(env[0].smtp_wires[0])

    def broken(*args, **kwargs):
        raise TimeoutError("PRIVATE credentials message@example.test")

    if operation == "connect":
        monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", broken)
    elif operation == "fetch":
        original = Client.uid

        def uid(self, command, *args):
            if command == "fetch":
                return broken()
            return original(self, command, *args)

        monkeypatch.setattr(Client, "uid", uid)
    else:
        monkeypatch.setattr(Client, operation, broken)
    result = sent(env, data).json()["send"]
    assert result["sent_reason_code"] == reason and result["sent_attempt_count"] == 0
    event = [json.loads(r.message) for r in caplog.records if '"event":"sent_probe"' in r.message][-1]
    assert event["stage"] == stage and event["error_type"] == "timeout"
    assert "PRIVATE" not in caplog.text and "@example.test" not in caplog.text
    assert not env[0].append_wires


def test_search_query_is_imap_quoted_and_empty_ok_is_not_failure(env, monkeypatch):
    from backend.sent_adapter import YandexSentAdapter

    assert YandexSentAdapter.quote('a"b\\c') == '"a\\"b\\\\c"'
    for invalid in ("a\r\nb", "a\x00b"):
        with pytest.raises(Exception):
            YandexSentAdapter.quote(invalid)
    data, _ = send(env)
    original = Client.uid
    seen = []

    def uid(self, command, *args):
        if command == "search":
            seen.append(args)
            assert args[0] is None
            assert args[1:4] == ("OR", "HEADER", "Message-ID")
            assert args[5:7] == ("HEADER", "X-Email-Messenger-Send-ID")
            assert all(
                value.startswith('"') and value.endswith('"') and value.isascii()
                for value in (args[4], args[7])
            )
        return original(self, command, *args)

    monkeypatch.setattr(Client, "uid", uid)
    result = sent(env, data).json()["send"]
    assert result["sent_reason_code"] == "sent_not_found" and result["sent_persistence"] == "pending"
    assert len(seen) == 1 and not env[0].append_wires


@pytest.mark.parametrize(
    "rejected,copy",
    [
        (set(), False),
        (set(), True),
        ({"Message-ID"}, False),
        ({"Message-ID"}, True),
        ({"Message-ID", "X-Email-Messenger-Send-ID"}, False),
        ({"Message-ID", "X-Email-Messenger-Send-ID"}, True),
    ],
)
def test_header_or_no_uses_complete_alternative_searches(env, monkeypatch, caplog, rejected, copy):
    import json
    import logging

    caplog.set_level(logging.INFO, logger="email_messenger.sync")
    data, _ = send(env)
    if copy:
        env[0].add(env[0].smtp_wires[0])
    original, criteria = Client.uid, []

    def uid(self, command, *args):
        if command == "search":
            if args[1] == "OR":
                criteria.append("or")
                return "NO", [b"PRIVATE response"]
            if args[1] == "HEADER":
                criteria.append(args[2])
                if args[2] in rejected:
                    return "NO", [b"PRIVATE response"]
            if args[1] == "ALL":
                criteria.append("all")
        return original(self, command, *args)

    monkeypatch.setattr(Client, "uid", uid)
    result = sent(env, data).json()["send"]
    assert result["sent_persistence"] == ("persisted" if copy else "pending")
    assert result["sent_reason_code"] == ("sent_observed" if copy else "sent_not_found")
    assert result["sent_attempt_count"] == 0 and not env[0].append_wires
    assert criteria[:3] == ["or", "Message-ID", "X-Email-Messenger-Send-ID"]
    assert criteria.count("all") == (2 if rejected else 0)
    events = [json.loads(r.message) for r in caplog.records if '"event":"sent_probe"' in r.message]
    assert events[-1]["phase"] == "summary" and events[-1]["outcome"] == "success"
    assert any(e["query_kind"] == "header_or" and e["imap_status"] == "NO" for e in events)
    assert any(e["query_kind"] == "header_message_id" for e in events)
    assert any(e["query_kind"] == "header_marker" for e in events)
    assert len({e["attempt_id"] for e in events}) == 1
    assert "PRIVATE" not in caplog.text
    assert env[0].smtp_calls == 1


@pytest.mark.parametrize(
    "failure", ["all_no", "too_many", "header_fetch_no", "inventory_changed", "generation_changed", "budget"]
)
def test_incomplete_inventory_never_authorizes_append_and_next_check_recovers(env, monkeypatch, failure):
    data, _ = send(env)
    server, _, app, _, account, _ = env
    app.state.sent_service.scope = (account, data["request_id"])
    # Remote copy outside any hypothetical recent-mail window.
    server.add(server.smtp_wires[0])
    original_uid, original_response, calls = Client.uid, Client.response, []

    def uid(self, command, *args):
        if command == "search":
            if args[1] != "ALL":
                return "NO", [b"PRIVATE"]
            calls.append("all")
            if failure == "all_no":
                return "NO", [b"PRIVATE"]
            if failure == "too_many":
                return "OK", [b" ".join(str(i).encode() for i in range(1, 102))]
            if failure == "inventory_changed" and len(calls) == 2:
                return "OK", [b""]
        if command == "fetch" and "HEADER.FIELDS" in args[1]:
            if failure == "header_fetch_no":
                return "NO", []
        return original_uid(self, command, *args)

    monkeypatch.setattr(Client, "uid", uid)
    if failure == "generation_changed":

        def response(self, code):
            if code == "UIDVALIDITY" and len(calls) >= 1:
                return code, [b"11"]
            return original_response(self, code)

        monkeypatch.setattr(Client, "response", response)
    if failure == "budget":
        import time

        original_time = time.monotonic
        monkeypatch.setattr(
            "backend.sent_adapter.time.monotonic", lambda: original_time() + (40 if calls else 0)
        )
    result = sent(env, data, "persist").json()["send"]
    assert result["status"] == "accepted" and result["sent_persistence"] == "failed"
    assert result["sent_attempt_count"] == 0 and not server.append_wires
    monkeypatch.setattr(Client, "uid", original_uid)
    monkeypatch.setattr(Client, "response", original_response)
    if failure == "budget":
        monkeypatch.setattr("backend.sent_adapter.time.monotonic", original_time)
    result = sent(env, data).json()["send"]
    assert result["sent_persistence"] == "persisted" and result["sent_attempt_count"] == 0
    assert server.smtp_calls == 1 and not server.append_wires


def test_inventory_checks_all_headers_not_only_recent_and_unions_duplicate_uids(env, monkeypatch):
    data, _ = send(env)
    server = env[0]
    server.add(server.smtp_wires[0])  # oldest existing copy
    other = BytesParser(policy=policy.SMTP).parsebytes(server.smtp_wires[0])
    other.replace_header("Message-ID", "<other@example.test>")
    del other["X-Email-Messenger-Send-ID"]
    other.set_content("Unrelated")
    for _ in range(5):
        server.add(other.as_bytes())
    original, fetched = Client.uid, []

    def uid(self, command, *args):
        if command == "search" and args[1] != "ALL":
            return "NO", []
        if command == "fetch" and "HEADER.FIELDS" in args[1]:
            fetched.append(args[0])
        return original(self, command, *args)

    monkeypatch.setattr(Client, "uid", uid)
    assert sent(env, data).json()["send"]["sent_persistence"] == "persisted"
    assert set(fetched) == set(server.messages) and len(fetched) == 6
    assert not server.append_wires


def test_independent_header_union_fetches_same_candidate_once(env, monkeypatch):
    data, _ = send(env)
    env[0].add(env[0].smtp_wires[0])
    original, fetched = Client.uid, []

    def uid(self, command, *args):
        if command == "search" and args[1] == "OR":
            return "NO", []
        if command == "fetch" and "BODY.PEEK[]" in args[1]:
            fetched.append(args[0])
        return original(self, command, *args)

    monkeypatch.setattr(Client, "uid", uid)
    assert sent(env, data).json()["send"]["sent_persistence"] == "persisted"
    assert len(fetched) == 1 and not env[0].append_wires


def test_fallback_ambiguous_candidates_block_append(env, monkeypatch):
    data, _ = send(env)
    server, _, app, _, account, _ = env
    app.state.sent_service.scope = (account, data["request_id"])
    m = BytesParser(policy=policy.SMTP).parsebytes(server.smtp_wires[0])
    m.set_content("Conflicting independent payload")
    server.add(m.as_bytes())
    m.set_content("Another conflicting payload")
    server.add(m.as_bytes())
    original = Client.uid

    def uid(self, command, *args):
        if command == "search" and args[1] == "OR":
            return "NO", []
        return original(self, command, *args)

    monkeypatch.setattr(Client, "uid", uid)
    result = sent(env, data, "persist").json()["send"]
    assert result["sent_persistence"] == "uncertain" and result["sent_attempt_count"] == 0
    assert not server.append_wires and server.smtp_calls == 1


def test_complete_empty_inventory_is_required_before_fake_append(env, monkeypatch):
    data, _ = send(env)
    server, _, app, _, account, _ = env
    app.state.sent_service.scope = (account, data["request_id"])
    original, checks = Client.uid, []

    def uid(self, command, *args):
        if command == "search":
            if args[1] != "ALL":
                return "NO", []
            checks.append("complete_inventory")
        return original(self, command, *args)

    monkeypatch.setattr(Client, "uid", uid)
    result = sent(env, data, "persist").json()["send"]
    assert result["sent_persistence"] == "persisted"
    assert checks == ["complete_inventory", "complete_inventory"] and len(server.append_wires) == 1
    assert server.smtp_calls == 1
    assert sent(env, data).json()["send"]["sent_persistence"] == "persisted"
    assert len(server.append_wires) == 1


def test_inventory_reexamines_before_consuming_uidvalidity_again(env, monkeypatch):
    data, _ = send(env)
    original_uid, original_select, original_response = Client.uid, Client.select, Client.response
    available = {}

    def select(self, folder, readonly=False):
        available[id(self)] = True
        return original_select(self, folder, readonly)

    def response(self, code):
        if code == "UIDVALIDITY":
            if not available.get(id(self)):
                return code, [None]
            available[id(self)] = False
        return original_response(self, code)

    def uid(self, command, *args):
        if command == "search" and args[1] != "ALL":
            return "NO", []
        return original_uid(self, command, *args)

    monkeypatch.setattr(Client, "select", select)
    monkeypatch.setattr(Client, "response", response)
    monkeypatch.setattr(Client, "uid", uid)
    result = sent(env, data).json()["send"]
    assert result["sent_reason_code"] == "sent_not_found"
    assert env[0].commands.count("EXAMINE") == 3 and not env[0].append_wires


def test_reply_threading_headers_survive_smtp_outbox_and_append_exactly(env):
    server, store, _, client, account, chat = env
    server.inbox = [message("1", mid="<" + "long-parent" * 12 + "@example.test>")]
    assert client.post(f"/api/accounts/{account}/sync", json={}).status_code == 200
    target = history(env)["messages"][0]
    data, result = send(
        env, writes=True, mode="reply", reply_message_id=target["id"], thread_id=target["thread_id"]
    )
    assert result.json()["send"]["sent_persistence"] == "persisted"
    stored = store.db.execute(
        "SELECT wire FROM outgoing WHERE account_id=? AND request_id=?", (account, data["request_id"])
    ).fetchone()[0]
    assert stored == server.smtp_wires[0] == server.append_wires[0]
    for wire in (stored, server.smtp_wires[0], server.append_wires[0]):
        mail = BytesParser(policy=policy.default).parsebytes(wire)
        assert str(mail["In-Reply-To"]) == target["message_id"] != target["id"]
        assert str(mail["References"]) == target["message_id"]
        assert str(mail["Subject"]) == target["subject"]
