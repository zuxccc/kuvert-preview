"""Shared production transports against deterministic, isolated fake peers."""

import json
import ssl
import subprocess
import types
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from time import perf_counter
from uuid import uuid4

import pytest

from backend.app import create_app
from backend.diagnostics import SyncAttempt
from backend.provider import ImapAdapter
from backend.provider_config import PROFILES, get_profile
from backend.sending import SMTPTransport, SendError, build_mail
from backend.storage import Store
from test_backend import FakeSecrets, TestClient
from test_sent_persistence import Client, Server


def wire(own, number):
    mail = EmailMessage(policy=policy.SMTP)
    mail["From"], mail["To"] = "contact@example.test", own
    mail["Subject"] = "Одинаковая тема"
    mail["Message-ID"] = f"<root-{number}@example.test>"
    mail["Date"] = f"Mon, 02 Nov 2026 10:0{number}:00 +0000"
    mail.set_content(f"Синтетическое письмо {number}")
    return mail.as_bytes()


class Peer(Server):
    def __init__(self, profile):
        super().__init__()
        self.profile = profile
        # Intentionally not a provider domain: routing must use account.provider.
        self.own, self.password = f"{profile.id}@example.test", f"synthetic-{profile.id}"
        self.folder = f"Archive.{profile.id}.Outgoing"
        self.incoming = {str(n): wire(self.own, n) for n in (1, 2)}
        self.logins = []
        self.fail_login = False
        self.fail_read = False

    def ssl(self, host, port, ssl_context, timeout):
        assert (host, port, timeout) == (self.profile.imap_host, 993, 20)
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED and ssl_context.check_hostname
        client = ReadClient(self)
        self.clients.append(client)
        return client

    def smtp_ssl(self, host, port, context, timeout):
        assert (host, port, timeout) == (self.profile.smtp_host, 465, 20)
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        peer = self

        class SMTP:
            def set_debuglevel(self, level):
                assert level == 0

            def login(self, email, password):
                assert (email, password) == (peer.own, peer.password)

            def mail(self, sender):
                assert sender == peer.own
                return 250, b""

            def rcpt(self, recipient):
                assert recipient == "contact@example.test"
                return 250, b""

            def data(self, raw):
                peer.smtp_calls += 1
                peer.smtp_wires.append(raw)
                if peer.auto_copy:
                    peer.add(raw)
                return 250, b""

            def quit(self):
                pass

            def close(self):
                pass

        return SMTP()


class ReadClient(Client):
    def login(self, email, password):
        import imaplib

        assert (email, password) == (self.server.own, self.server.password)
        self.server.logins.append((email, password))
        if self.server.fail_login:
            raise imaplib.IMAP4.error("PRIVATE authentication response")
        return "OK", []

    def select(self, folder, readonly=False):
        self.selected = folder
        if folder == '"INBOX"':
            assert readonly
            return "OK", [str(len(self.server.incoming)).encode()]
        return super().select(folder, readonly)

    def uid(self, command, *args):
        if self.server.fail_read:
            raise ConnectionResetError("PRIVATE response")
        if self.selected != '"INBOX"':
            return super().uid(command, *args)
        if command == "search":
            assert args == (None, "ALL")
            return "OK", [" ".join(self.server.incoming).encode()]
        assert command == "fetch"
        uid, query = args
        raw = self.server.incoming[uid]
        if "RFC822.SIZE" in query:
            return "OK", [f"1 (UID {uid} RFC822.SIZE {len(raw)})".encode()]
        if "BODY.PEEK[]" in query:
            return "OK", [(f"1 (UID {uid} FLAGS () BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        assert query == "(UID FLAGS)"
        return "OK", [f"1 (UID {uid} FLAGS ())".encode()]


@pytest.fixture
def world(tmp_path, monkeypatch):
    peers = {key: Peer(profile) for key, profile in PROFILES.items()}
    monkeypatch.setattr(
        "backend.provider.imaplib.IMAP4_SSL",
        lambda host, *a, **kw: next(peer for peer in peers.values() if peer.profile.imap_host == host).ssl(
            host, *a, **kw
        ),
    )
    monkeypatch.setattr(
        "backend.sending.smtplib.SMTP_SSL",
        lambda host, *a, **kw: next(
            peer for peer in peers.values() if peer.profile.smtp_host == host
        ).smtp_ssl(host, *a, **kw),
    )
    store = Store(tmp_path / "two-providers.db")
    secrets = FakeSecrets()
    app = create_app(store=store, secret_store=secrets, token="synthetic", sending_enabled=True)
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer synthetic"})
    accounts = {}
    for key, peer in peers.items():
        result = client.post(
            "/api/accounts",
            json={
                "email": peer.own,
                "password": peer.password,
                "provider": key,
            },
        )
        assert result.status_code == 201
        account = accounts[key] = result.json()["id"]
        assert client.post(f"/api/accounts/{account}/sync", json={}).status_code == 200
    return peers, store, secrets, app, client, accounts


def detail(world, provider):
    client, account = world[4], world[5][provider]
    chats = client.get(f"/api/accounts/{account}/chats").json()["chats"]
    assert len(chats) == 1
    return client.get(f"/api/accounts/{account}/chats/{chats[0]['id']}").json()


def submit(world, provider, mode="new", request=None):
    history = detail(world, provider)
    target = history["messages"][0]
    body = {
        "request_id": request or str(uuid4()),
        "chat_id": history["chat"]["id"],
        "mode": mode,
        "subject": "Новая тема",
        "body": "Привет 👋",
    }
    if mode in {"reply", "continue"}:
        body["thread_id"] = target["thread_id"]
    if mode == "reply":
        body["reply_message_id"] = target["id"]
    response = world[4].post(f"/api/accounts/{world[5][provider]}/send", json=body)
    assert response.status_code == 202
    return body, response.json()["send"], target


@pytest.mark.parametrize("provider", PROFILES)
@pytest.mark.parametrize("mode", ["new", "reply", "continue"])
def test_full_shared_routing_original_wire_and_no_duplicate(world, provider, mode):
    peers, store, secrets, app, client, accounts = world
    account = accounts[provider]
    app.state.send_service.auto_accounts = app.state.sent_service.auto_accounts = frozenset({account})
    data, record, parent = submit(world, provider, mode)
    assert record["status"] == "accepted"
    assert app.state.sent_worker.run_once()
    peer = peers[provider]
    assert peer.smtp_calls == 1 and peer.smtp_wires == peer.append_wires
    parsed = BytesParser(policy=policy.default).parsebytes(peer.smtp_wires[0])
    assert parsed.get_content().strip() == "Привет 👋"
    assert (str(parsed["In-Reply-To"]) if parsed["In-Reply-To"] else None) == (
        parent["message_id"] if mode != "new" else None
    )
    if mode != "new":
        assert str(parsed["References"]).split()[-1] == parent["message_id"]
        assert str(parsed["Subject"]) == parent["subject"]
    other = peers["mailru" if provider == "yandex" else "yandex"]
    assert other.smtp_calls == 0 and not other.append_wires
    assert client.post(f"/api/accounts/{account}/sync", json={}).status_code == 200
    assert client.post(f"/api/accounts/{account}/sync", json={}).status_code == 200
    assert len([m for m in detail(world, provider)["messages"] if m["direction"] == "outgoing"]) == 1
    replay = client.post(f"/api/accounts/{account}/send", json=data)
    assert replay.json()["send"]["status"] == "accepted" and peer.smtp_calls == 1
    assert not app.state.sent_worker.run_once()
    state = app.state.send_service.outbox.sent_state.get(account, data["request_id"])
    assert state["state"] == "persisted" and state["attempt_count"] == 1


@pytest.mark.parametrize("provider", PROFILES)
def test_native_copy_avoids_append_and_reauthorization_uses_saved_provider(world, provider):
    peers, _, secrets, app, client, accounts = world
    account, peer = accounts[provider], peers[provider]
    peer.auto_copy = True
    app.state.send_service.auto_accounts = app.state.sent_service.auto_accounts = frozenset({account})
    data, _, _ = submit(world, provider)
    secrets._memory.clear()
    assert app.state.sent_worker.run_once()
    ledger = app.state.send_service.outbox.sent_state
    assert ledger.get(account, data["request_id"])["job_state"] == "waiting_credentials"
    assert client.post(f"/api/accounts/{account}/unlock", json={"password": peer.password}).status_code == 200
    assert app.state.sent_worker.run_once()
    assert ledger.get(account, data["request_id"])["state"] == "persisted"
    assert not peer.append_wires and peer.smtp_calls == 1


def test_equal_uid_request_ids_threads_settings_and_credentials_are_isolated(world):
    peers, store, secrets, app, client, accounts = world
    first, second = detail(world, "yandex"), detail(world, "mailru")
    # Chat IDs have always been account-scoped, not globally unique.
    assert (accounts["yandex"], first["chat"]["id"]) != (accounts["mailru"], second["chat"]["id"])
    assert set(store.cached_uids(accounts["yandex"])["INBOX"]["uids"]) == {"1", "2"}
    assert {m["id"] for m in first["messages"]}.isdisjoint(m["id"] for m in second["messages"])
    for provider in PROFILES:
        history = detail(world, provider)
        assert len(history["threads"]) == 2  # Same subject is not thread identity.
        assert (
            client.put(
                f"/api/accounts/{accounts[provider]}/chats/{history['chat']['id']}/active-thread",
                json={"thread_id": history["threads"][0]["id"]},
            ).status_code
            == 200
        )
    shared_uuid = str(uuid4())
    for provider in PROFILES:
        submit(world, provider, request=shared_uuid)
        assert peers[provider].smtp_calls == 1
    app.state.sent_service.auto_accounts = frozenset({accounts["yandex"]})
    assert not app.state.sent_worker.run_once()  # No retrospective enrollment.
    restored = Store(store.path)
    for provider in PROFILES:
        account = accounts[provider]
        assert restored.account(account)["provider"] == provider
        assert restored.active_thread(account, detail(world, provider)["chat"]["id"])
        assert secrets.get(account) == peers[provider].password
        assert app.state.send_service.outbox.get(account, shared_uuid)["status"] == "accepted"


@pytest.mark.parametrize("provider", PROFILES)
@pytest.mark.parametrize("failure", ["roles", "read", "lost_ack"])
def test_fail_closed_and_unknown_append_never_replays(world, provider, failure):
    peers, _, secrets, app, client, accounts = world
    peer, account = peers[provider], accounts[provider]
    app.state.send_service.auto_accounts = app.state.sent_service.auto_accounts = frozenset({account})
    data, _, _ = submit(world, provider)
    if failure == "roles":
        peer.special_use = False
    elif failure == "read":
        peer.fail_read = True
    else:
        peer.mode = "lost_ack"
    assert app.state.sent_worker.run_once()
    state = app.state.send_service.outbox.sent_state.get(account, data["request_id"])
    assert state["state"] == ("uncertain" if failure == "lost_ack" else "failed")
    assert len(peer.append_wires) == (1 if failure == "lost_ack" else 0)
    # Restart uses the same temp DB; unknown APPEND must not requeue.
    restarted = create_app(
        store=Store(world[1].path), secret_store=secrets, token="synthetic", automatic_sent_accounts=[account]
    )
    assert not restarted.state.sent_worker.run_once()
    assert peer.smtp_calls == 1
    assert app.state.send_service.outbox.get(account, data["request_id"])["status"] == "accepted"


def test_legacy_default_unknown_profile_and_failed_sync_keep_other_cache(world):
    peers, store, _, app, client, accounts = world
    assert (
        client.post(
            "/api/accounts", json={"provider": "unknown", "email": "x@example.test", "password": "synthetic"}
        ).status_code
        == 422
    )
    assert [p["id"] for p in client.get("/api/session").json()["providers"]] == list(PROFILES)
    old = store.add_account("legacy@example.test")
    assert old["provider"] == "yandex"
    before = detail(world, "yandex")
    peer = peers["yandex"]
    peer.fail_read = True
    assert client.post(f"/api/accounts/{accounts['yandex']}/sync", json={}).status_code == 502
    assert detail(world, "yandex")["messages"] == before["messages"]
    assert len(detail(world, "mailru")["messages"]) == 2
    peer.fail_read = False
    assert client.post(f"/api/accounts/{accounts['yandex']}/sync", json={}).status_code == 200
    assert not app.state.sent_worker.run_once()


@pytest.mark.parametrize("provider", PROFILES)
def test_metrics_baseline_no_cache_fetch_optimization(world, provider, caplog):
    peer = world[0][provider]
    adapter = ImapAdapter(peer.own, peer.password, profile=get_profile(provider))
    caplog.set_level("INFO", logger="email_messenger.metrics")
    with SyncAttempt():
        snapshots = adapter.fetch(50)
    expected_bytes = sum(map(len, peer.incoming.values()))
    assert adapter.metrics == dict(
        connection_count=1,
        imap_command_count=10,
        body_bytes_downloaded=expected_bytes,
        header_bytes_downloaded=0,
        cache_hits=0,
        known_cached_uids=0,
    )
    cached = {s.name: {"uidvalidity": s.uidvalidity, "uids": s.all_uids} for s in snapshots}
    repeat = ImapAdapter(peer.own, peer.password, profile=get_profile(provider))
    repeat.fetch(50, cached)
    assert repeat.metrics["known_cached_uids"] == 2
    assert repeat.metrics["cache_hits"] == 0
    assert repeat.metrics["body_bytes_downloaded"] == expected_bytes  # Re-download baseline.
    records = [json.loads(r.message) for r in caplog.records if r.name == "email_messenger.metrics"]
    assert records[0]["duration_ms"] >= 0 and records[0]["counters"] == adapter.metrics
    assert all(peer.own not in r.message and peer.password not in r.message for r in caplog.records)


def test_release_baseline_same_protocol_work(world, monkeypatch):
    # Execute our own saved release reader with the SAME synthetic peer, no Git writes.
    try:
        source = subprocess.run(
            ["git", "show", "v0.2.0-sprint2:backend/provider.py"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("Saved release tag unavailable for baseline comparison")
    module = types.ModuleType("backend.release_reader")
    module.__package__ = "backend"
    exec(compile(source, "<saved-release-reader>", "exec"), module.__dict__)
    peer = world[0]["yandex"]
    counts = {"commands": 0, "body": 0, "connections": 0}
    original_call, original_ssl = ImapAdapter._call, peer.ssl

    def connect(*a, **kw):
        counts["connections"] += 1
        client = original_ssl(*a, **kw)
        for name in ("login", "list", "select", "uid"):
            original = getattr(client, name)

            def command(*args, _original=original, _name=name, **kwargs):
                counts["commands"] += 1
                result = _original(*args, **kwargs)
                if _name == "uid" and args[0] == "fetch" and "BODY.PEEK[]" in args[-1]:
                    counts["body"] += sum(len(x[1]) for x in result[1] if isinstance(x, tuple))
                return result

            setattr(client, name, command)
        return client

    monkeypatch.setattr(peer, "ssl", connect)
    for label, factory in [("sprint2", module.YandexImapAdapter), ("2.5A", ImapAdapter)]:
        counts.update(commands=0, body=0, connections=0)
        started = perf_counter()
        snapshots = factory(peer.own, peer.password).fetch(50)
        elapsed = (perf_counter() - started) * 1000
        assert len(snapshots[0].messages) == 2
        assert counts == {"commands": 10, "body": sum(map(len, peer.incoming.values())), "connections": 1}
        print(
            f"{label}: duration_ms={elapsed:.3f} imap_commands={counts['commands']} "
            f"body_bytes={counts['body']} connections={counts['connections']}"
        )
    assert ImapAdapter._call is original_call


@pytest.mark.parametrize("provider", PROFILES)
def test_transport_smtp_uncertain_is_preserved(provider, monkeypatch):
    peer = Peer(get_profile(provider))
    original = peer.smtp_ssl

    def factory(*a, **kw):
        client = original(*a, **kw)

        def lost(_wire):
            raise ConnectionResetError("PRIVATE response")

        client.data = lost
        return client

    monkeypatch.setattr("backend.sending.smtplib.SMTP_SSL", factory)
    with pytest.raises(SendError) as error:
        SMTPTransport(peer.own, peer.password, profile=peer.profile).send(
            build_mail(peer.own, ["contact@example.test"], [], "Тема", "Текст")
        )
    assert error.value.status == "uncertain" and "PRIVATE" not in str(error.value)


@pytest.mark.parametrize("provider", PROFILES)
def test_auth_failure_does_not_overwrite_credentials_or_other_account(world, provider, caplog):
    peers, _, secrets, _, client, accounts = world
    peer, account = peers[provider], accounts[provider]
    before = detail(world, provider)["messages"]
    peer.fail_login = True
    result = client.post(f"/api/accounts/{account}/unlock", json={"password": peer.password})
    assert result.status_code == 502
    assert secrets.get(account) == peer.password
    assert detail(world, provider)["messages"] == before
    assert all("PRIVATE" not in r.message and peer.password not in r.message for r in caplog.records)


@pytest.mark.parametrize("provider", PROFILES)
def test_smtp_and_append_default_off_for_both_accounts(world, provider):
    peer, store, secrets, _, _, accounts = (
        world[0][provider],
        world[1],
        world[2],
        world[3],
        world[4],
        world[5],
    )
    app = create_app(store=Store(store.path), secret_store=secrets, token="off")
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer off"})
    session = client.get("/api/session").json()
    assert not session["sending_enabled"] and not session["sent_append_enabled"]
    body = {
        "request_id": str(uuid4()),
        "chat_id": detail(world, provider)["chat"]["id"],
        "mode": "new",
        "subject": "Synthetic",
        "body": "Synthetic",
    }
    assert client.post(f"/api/accounts/{accounts[provider]}/send", json=body).status_code == 403
    assert not app.state.sent_worker.run_once() and not peer.smtp_calls and not peer.append_wires


def test_profiles_are_allowlisted_immutable_and_do_not_guess_capabilities():
    from dataclasses import FrozenInstanceError

    with pytest.raises(FrozenInstanceError):
        get_profile("mailru").imap_host = "untrusted.invalid"
    with pytest.raises(ValueError, match="Неизвестный"):
        get_profile("untrusted-private-value")
    assert not hasattr(get_profile("mailru"), "sent_folder")
    assert not hasattr(get_profile("mailru"), "auto_saves_sent")


def test_old_yandex_cache_ids_settings_and_journal_survive_without_schema_migration(world):
    _, store, secrets, _, _, accounts = world
    data, _, _ = submit(world, "yandex", "reply")
    account = accounts["yandex"]
    before = detail(world, "yandex")
    schema = store.db.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
    restarted = create_app(store=Store(store.path), secret_store=secrets, token="restart")
    client = TestClient(restarted, "http://127.0.0.1:8765", {"Authorization": "Bearer restart"})
    after = client.get(f"/api/accounts/{account}/chats/{before['chat']['id']}").json()
    assert before["messages"] == after["messages"]
    assert before["threads"] == after["threads"]
    assert before["active_thread_id"] == after["active_thread_id"]
    assert restarted.state.store.account(account)["provider"] == "yandex"
    assert [tuple(r) for r in schema] == [
        tuple(r) for r in restarted.state.store.db.execute("SELECT sql FROM sqlite_master ORDER BY name")
    ]
    assert restarted.state.send_service.outbox.get(account, data["request_id"])["status"] == "accepted"
