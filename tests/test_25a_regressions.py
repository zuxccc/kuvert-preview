"""Live-QA mechanisms reproduced without real accounts, cache or network."""

from email import policy
from email.message import EmailMessage

import pytest

from backend.app import create_app
from backend.conversations import digest
from backend.provider import ImapAdapter
from backend.provider_config import get_profile
from backend.storage import Store
from test_backend import FakeSecrets, TestClient
from test_multi_provider import Peer, ReadClient


def letter(sender, to, number, cc=None):
    mail = EmailMessage(policy=policy.SMTP)
    mail["From"], mail["To"] = sender, to
    if cc:
        mail["Cc"] = cc
    mail["Reply-To"] = sender
    mail["Subject"] = f"Topic {number}"
    mail["Message-ID"] = f"<synthetic-{number}@example.test>"
    mail["Date"] = "Mon, 02 Nov 2026 10:00:00 +0000"
    mail.set_content("Synthetic body")
    return mail.as_bytes()


def harness(tmp_path, monkeypatch, provider="yandex"):
    peer = Peer(get_profile(provider))
    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", peer.ssl)
    store = Store(tmp_path / "synthetic.db")
    return peer, store


@pytest.mark.parametrize("alias", ["synthetic-owner@ya.ru", "synthetic.owner@yandex.com"])
def test_bug01_cold_alias_personal_outgoing_dialogs_restart(tmp_path, monkeypatch, alias):
    peer, store = harness(tmp_path, monkeypatch)
    # Connect Mail.ru first, then Yandex into a NEW temp cache.
    other = store.add_account("mailru@example.test", "mailru")["id"]
    peer.own = "synthetic-owner@yandex.ru"
    account = store.add_account(peer.own, "yandex")["id"]
    peer.incoming = {str(n): letter("contact@example.test", alias, n) for n in (1, 2)}
    peer.add(letter(alias, "contact@example.test", 3, cc=peer.own))
    adapter = ImapAdapter(peer.own, peer.password, profile=peer.profile)
    store.sync(account, adapter.fetch(50), 50)
    chats, buckets = store.projections(account)
    assert len(chats) == 1 and chats[0]["kind"] == "personal"
    assert chats[0]["id"] == digest("personal:contact@example.test")
    assert chats[0]["participated"] and chats[0]["in_inbox"]
    messages = buckets[chats[0]["id"]]
    assert [m["direction"] for m in messages].count("outgoing") == 1
    assert len({m["thread_id"] for m in messages}) == 3
    selected = messages[0]["thread_id"]
    store.set_thread(account, chats[0]["id"], selected)
    store.sync(account, adapter.fetch(50, store.cached_uids(account)), 50)
    restored = Store(store.path)
    assert restored.active_thread(account, chats[0]["id"]) == selected
    assert restored.projections(account)[0][0]["participated"]
    assert restored.projections(other) == ([], {})
    app = create_app(store=restored, secret_store=FakeSecrets(), token="synthetic")
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer synthetic"})
    assert len(client.get(f"/api/accounts/{account}/chats?section=dialogs").json()["chats"]) == 1


def large_peer(tmp_path, monkeypatch):
    peer, store = harness(tmp_path, monkeypatch, "mailru")
    account = store.add_account(peer.own, "mailru")["id"]
    original = ReadClient.uid
    calls = []

    def uid(self, command, *args):
        calls.append((command, args))
        if command == "fetch" and args == ("2", "(RFC822.SIZE)"):
            return "OK", [b"1 (UID 2 RFC822.SIZE 10485761)"]
        if command == "fetch" and args[0] == "2" and "BODY.PEEK[HEADER]" in args[-1]:
            headers = peer.incoming["2"].split(b"\r\n\r\n")[0] + b"\r\n\r\n"
            return "OK", [
                (
                    b'1 (UID 2 FLAGS () INTERNALDATE "02-Nov-2026 10:00:00 +0000" RFC822.SIZE 10485761 BODY[HEADER]<0>',
                    headers,
                ),
                b")",
            ]
        return original(self, command, *args)

    monkeypatch.setattr(ReadClient, "uid", uid)
    adapter = ImapAdapter(peer.own, peer.password, profile=peer.profile)
    return peer, store, account, adapter, calls


def test_bug02_large_message_metadata_only_small_message_available(tmp_path, monkeypatch):
    peer, store, account, adapter, calls = large_peer(tmp_path, monkeypatch)
    snapshots = adapter.fetch(50)
    assert snapshots[0].all_uids == ["1", "2"] and snapshots[0].inventory_complete
    store.sync(account, snapshots, 50)
    for _ in range(2):
        store.sync(account, adapter.fetch(50, store.cached_uids(account)), 50)
    assert not any(
        command == "fetch" and args[0] == "2" and "BODY.PEEK[]" in args[-1] for command, args in calls
    )
    assert any(command == "fetch" and args[0] == "1" and "BODY.PEEK[]" in args[-1] for command, args in calls)
    messages = [m for values in store.projections(account)[1].values() for m in values]
    large = next(m for m in messages if m["uid"] == "2")
    assert large["body_state"] == "metadata_only" and large["body"] == ""
    assert large["body_unavailable_reason"] == "message_too_large" and large["size_bytes"] == 10485761
    assert large["message_id"] == "<root-2@example.test>"
    assert next(m for m in messages if m["uid"] == "1")["body_state"] == "loaded"
    assert store.account(account)["coverage"] == "partial"
    assert adapter.metrics["body_bytes_downloaded"] == len(peer.incoming["1"]) * 3
    assert adapter.metrics["header_bytes_downloaded"] > 0


@pytest.mark.parametrize(
    "provider,own,candidate,expected",
    [
        ("yandex", "synthetic-owner@yandex.ru", "synthetic-owner@yandex.com", True),
        ("yandex", "synthetic-owner@yandex.ru", "synthetic.owner@ya.ru", True),
        ("yandex", "synthetic-owner@yandex.ru", "SYNTHETIC-OWNER@yandex.kz", True),
        ("yandex", "synthetic-owner@yandex.ru", "synthetic-owner@yandex.by", True),
        ("yandex", "synthetic-owner@yandex.ru", "other@yandex.com", False),
        ("yandex", "synthetic-owner@yandex.ru", "syntheticowner@yandex.com", False),
        ("yandex", "synthetic-owner@yandex.ru", "synthetic-owner+tag@yandex.com", False),
        ("yandex", "synthetic-owner@custom.test", "synthetic-owner@yandex.com", False),
        ("yandex", "synthetic-owner@yandex.ru", "synthetic-owner@mail.ru", False),
        ("mailru", "synthetic-owner@yandex.ru", "synthetic-owner@yandex.com", False),
        ("mailru", "synthetic.owner@mail.ru", "synthetic-owner@mail.ru", False),
    ],
)
def test_self_alias_policy_is_bounded(provider, own, candidate, expected):
    from backend.identity import is_self

    assert is_self(own, candidate, provider) == expected


@pytest.mark.parametrize("outgoing", [False, True])
def test_real_group_keeps_other_recipients_and_reply_to_does_not_grant_identity(outgoing):
    from backend.normalize import normalize
    from backend.conversations import project

    own, alias = "synthetic-owner@yandex.ru", "synthetic-owner@yandex.com"
    sender = alias if outgoing else "contact@example.test"
    raw = letter(sender, "contact@example.test" if outgoing else alias, 8, cc="other@example.test")
    message = normalize(
        raw,
        own,
        "Sent" if outgoing else "INBOX",
        "10",
        "1",
        [],
        "sent" if outgoing else "inbox",
        provider="yandex",
    ).dump()
    chats, _ = project(own, [message], provider="yandex")
    assert chats[0]["kind"] == "group"
    assert chats[0]["participants"] == ["contact@example.test", "other@example.test"]
    assert chats[0]["participated"] == outgoing
    assert {a["email"] for a in message["to"] + message["cc"]} >= {"other@example.test"}
    # Reply-To is delivery advice, never proof of self/ownership.
    message["headers"]["Reply-To"] = [own]
    message["from"]["email"] = "attacker@example.test"
    chats, _ = project(own, [message], provider="yandex")
    assert "attacker@example.test" in chats[0]["participants"]


def test_external_yandex_documented_aliases_share_a_view_without_changing_messages():
    from backend.normalize import normalize
    from backend.conversations import project

    own = "synthetic-owner@yandex.ru"
    messages = [
        normalize(letter(sender, own, n), own, "INBOX", "10", str(n), [], "inbox", provider="yandex").dump()
        for n, sender in enumerate(["contact@yandex.ru", "contact@yandex.com"], 1)
    ]
    chats, _ = project(own, messages, provider="yandex")
    assert len(chats) == 1 and chats[0]["kind"] == "personal"
    assert len(chats[0]["addresses"]) == 2
    assert [m["from"]["email"] for m in messages] == ["contact@yandex.ru", "contact@yandex.com"]


def test_warm_legacy_cache_projection_repairs_alias_direction_without_rewriting_payload(tmp_path):
    import json
    import sqlite3
    from backend.normalize import normalize
    from backend.models import FolderSnapshot

    own = "synthetic-owner@yandex.ru"
    store = Store(tmp_path / "legacy.db")
    account = store.add_account(own)["id"]
    incoming = normalize(letter("contact@example.test", own, 1), own, "INBOX", "10", "1", [], "inbox")
    # Old exact-address normalizer marks this own alias as incoming.
    outgoing = normalize(
        letter("synthetic-owner@yandex.com", "contact@example.test", 2), own, "Sent", "10", "1", [], "sent"
    )
    assert outgoing.direction == "incoming"
    store.sync(
        account,
        [
            FolderSnapshot("INBOX", "inbox", "10", ["1"], [incoming]),
            FolderSnapshot("Sent", "sent", "10", ["1"], [outgoing]),
        ],
        50,
    )
    chat_id = digest("personal:contact@example.test")
    thread_id = digest("<synthetic-1@example.test>")
    store.set_thread(account, chat_id, thread_id)
    # Model a true old cache JSON, without new body coverage fields.
    with store.db:
        for row in store.db.execute("SELECT id,payload FROM messages").fetchall():
            payload = json.loads(row["payload"])
            for key in ("body_state", "body_unavailable_reason", "size_bytes"):
                payload.pop(key, None)
            store.db.execute("UPDATE messages SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
    before = [tuple(r) for r in store.db.execute("SELECT id,payload FROM messages ORDER BY id")]
    copied = tmp_path / "legacy-copy.db"
    with sqlite3.connect(copied) as destination:
        store.db.backup(destination)
    restored = Store(copied)
    chats, buckets = restored.projections(account)
    assert len(chats) == 1 and chats[0]["id"] == chat_id and chats[0]["participated"]
    assert restored.active_thread(account, chat_id) == thread_id
    assert len(buckets[chat_id]) == 2
    assert before == [tuple(r) for r in restored.db.execute("SELECT id,payload FROM messages ORDER BY id")]
    assert restored.account(account)["id"] == account


@pytest.mark.parametrize(
    "failure", ["network", "inventory", "wrong_uid", "truncated", "size_changed", "too_long"]
)
def test_metadata_failure_preserves_entire_previous_cache_and_recovers(tmp_path, monkeypatch, failure):
    from backend.models import ProviderError

    peer, store, account, adapter, _ = large_peer(tmp_path, monkeypatch)
    store.sync(account, adapter.fetch(50), 50)
    before = [tuple(r) for r in store.db.execute("SELECT * FROM messages ORDER BY id")]
    valid_uid = ReadClient.uid

    def fail(self, command, *args):
        if failure == "inventory" and command == "search":
            return "OK", [None]
        if command == "fetch" and args[0] == "2" and "BODY.PEEK[HEADER]" in args[-1]:
            if failure == "network":
                raise ConnectionResetError("PRIVATE response")
            status, data = valid_uid(self, command, *args)
            meta, headers = data[0]
            if failure == "wrong_uid":
                meta = meta.replace(b"UID 2", b"UID 999")
            elif failure == "truncated":
                headers = headers[:-2]
            elif failure == "size_changed":
                meta = meta.replace(b"10485761", b"10485762")
            elif failure == "too_long":
                headers = b"X: " + b"x" * 65536 + b"\r\n\r\n"
            return status, [(meta, headers), b")"]
        return valid_uid(self, command, *args)

    monkeypatch.setattr(ReadClient, "uid", fail)
    with pytest.raises(ProviderError):
        store.sync(account, adapter.fetch(50, store.cached_uids(account)), 50)
    assert before == [tuple(r) for r in store.db.execute("SELECT * FROM messages ORDER BY id")]
    monkeypatch.setattr(ReadClient, "uid", valid_uid)
    store.sync(account, adapter.fetch(50, store.cached_uids(account)), 50)
    assert store.account(account)["coverage"] == "partial"


def test_metadata_reset_generation_requires_valid_inventory_and_does_not_reuse_body(tmp_path, monkeypatch):
    from backend.models import ProviderError

    peer, store, account, adapter, _ = large_peer(tmp_path, monkeypatch)
    store.sync(account, adapter.fetch(50), 50)
    before = [tuple(r) for r in store.db.execute("SELECT * FROM messages")]
    response = ReadClient.response
    monkeypatch.setattr(
        ReadClient,
        "response",
        lambda self, code: (code, [b"11"]) if code == "UIDVALIDITY" else response(self, code),
    )
    uid = ReadClient.uid
    monkeypatch.setattr(
        ReadClient,
        "uid",
        lambda self, command, *args: ("OK", []) if command == "search" else uid(self, command, *args),
    )
    with pytest.raises(ProviderError):
        store.sync(account, adapter.fetch(50, store.cached_uids(account)), 50)
    assert before == [tuple(r) for r in store.db.execute("SELECT * FROM messages")]
    monkeypatch.setattr(ReadClient, "uid", uid)
    snapshots = adapter.fetch(50, store.cached_uids(account))
    store.sync(account, snapshots, 50)
    rows = list(store.db.execute("SELECT uidvalidity,payload FROM messages"))
    assert rows and all(r["uidvalidity"] == "11" for r in rows)
    assert (
        next(m for values in store.projections(account)[1].values() for m in values if m["uid"] == "2")[
            "body_state"
        ]
        == "metadata_only"
    )


def test_metadata_does_not_erase_already_cached_body(tmp_path, monkeypatch):
    from backend.models import FolderSnapshot
    from backend.normalize import normalize

    peer, store, account, adapter, _ = large_peer(tmp_path, monkeypatch)
    previous = normalize(peer.incoming["2"], peer.own, "INBOX", "10", "2", [], "inbox")
    store.sync(account, [FolderSnapshot("INBOX", "inbox", "10", ["2"], [previous])], 50)
    store.sync(account, adapter.fetch(50, store.cached_uids(account)), 50)
    message = next(m for values in store.projections(account)[1].values() for m in values if m["uid"] == "2")
    assert message["body_state"] == "loaded" and message["body"] == previous.body


@pytest.mark.parametrize("order", [("mailru", "yandex"), ("yandex", "mailru")])
def test_two_provider_api_cold_warm_switching_and_unlock(tmp_path, monkeypatch, order):
    peers = {p: Peer(get_profile(p)) for p in order}
    peers["yandex"].own = "synthetic-owner@yandex.ru"
    for provider, peer in peers.items():
        alias = "synthetic-owner@yandex.com" if provider == "yandex" else peer.own
        peer.incoming = {"1": letter("contact@example.test", alias, 20)}
        peer.add(letter(alias, "contact@example.test", 21))
    monkeypatch.setattr(
        "backend.provider.imaplib.IMAP4_SSL",
        lambda host, *a, **kw: next(peer for peer in peers.values() if peer.profile.imap_host == host).ssl(
            host, *a, **kw
        ),
    )
    store = Store(tmp_path / "two-accounts.db")
    secrets = FakeSecrets()
    app = create_app(store=store, secret_store=secrets, token="synthetic")
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer synthetic"})
    accounts = {}
    for provider in order:
        peer = peers[provider]
        response = client.post(
            "/api/accounts", json={"provider": provider, "email": peer.own, "password": peer.password}
        )
        assert response.status_code == 201
        accounts[provider] = response.json()["id"]
    for provider in [*order, *reversed(order), *order]:
        account, peer = accounts[provider], peers[provider]
        assert (
            client.post(f"/api/accounts/{account}/unlock", json={"password": peer.password}).status_code
            == 200
        )
        assert client.post(f"/api/accounts/{account}/sync", json={}).status_code == 200
        chats = client.get(f"/api/accounts/{account}/chats?section=dialogs").json()["chats"]
        assert len(chats) == 1 and chats[0]["kind"] == "personal"
        detail = client.get(f"/api/accounts/{account}/chats/{chats[0]['id']}").json()
        assert len(detail["messages"]) == 2
        assert all(
            m["from"]["email"]
            in {"contact@example.test", "synthetic-owner@yandex.com" if provider == "yandex" else peer.own}
            for m in detail["messages"]
        )
    assert not any(peer.smtp_calls or peer.append_wires for peer in peers.values())


def test_case_insensitive_from_header_and_duplicate_from_remain_safe(tmp_path):
    from backend.normalize import normalize
    from backend.models import FolderSnapshot

    own = "synthetic-owner@yandex.ru"
    store = Store(tmp_path / "headers.db")
    account = store.add_account(own)["id"]
    raw = letter("synthetic-owner@yandex.com", "contact@example.test", 30).replace(b"From:", b"from:")
    message = normalize(raw, own, "Sent", "10", "1", [], "sent", provider="yandex")
    store.sync(
        account,
        [
            FolderSnapshot("INBOX", "inbox", "10", [], []),
            FolderSnapshot("Sent", "sent", "10", ["1"], [message]),
        ],
        50,
    )
    assert store.projections(account)[0][0]["participated"]
    duplicate = b"From: attacker@example.test\r\n" + raw
    message = normalize(duplicate, own, "Sent", "10", "1", [], "sent", provider="yandex")
    store.sync(
        account,
        [
            FolderSnapshot("INBOX", "inbox", "10", [], []),
            FolderSnapshot("Sent", "sent", "10", ["1"], [message]),
        ],
        50,
    )
    assert not store.projections(account)[0][0]["participated"]


def test_metadata_snapshot_rollback_and_incomplete_flag(tmp_path, monkeypatch):
    import sqlite3
    from backend.models import ProviderError

    peer, store, account, adapter, _ = large_peer(tmp_path, monkeypatch)
    store.sync(account, adapter.fetch(50), 50)
    before = [tuple(r) for r in store.db.execute("SELECT * FROM messages ORDER BY id")]
    snapshots = adapter.fetch(50, store.cached_uids(account))
    snapshots[0].inventory_complete = False
    with pytest.raises(ProviderError):
        store.sync(account, snapshots, 50)
    assert before == [tuple(r) for r in store.db.execute("SELECT * FROM messages ORDER BY id")]
    snapshots[0].inventory_complete = True
    with store.db:
        store.db.execute("""CREATE TRIGGER fail_metadata BEFORE INSERT ON messages
            WHEN NEW.uid='2' BEGIN SELECT RAISE(ABORT,'synthetic rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store.sync(account, snapshots, 50)
    assert before == [tuple(r) for r in store.db.execute("SELECT * FROM messages ORDER BY id")]


def test_mixed_size_network_baseline(tmp_path, monkeypatch):
    peer, _, _, adapter, _ = large_peer(tmp_path, monkeypatch)
    adapter.fetch(50)
    header_bytes = len(peer.incoming["2"].split(b"\r\n\r\n")[0] + b"\r\n\r\n")
    assert adapter.metrics["connection_count"] == 1
    assert adapter.metrics["imap_command_count"] == 10
    assert adapter.metrics["body_bytes_downloaded"] == len(peer.incoming["1"])
    assert adapter.metrics["header_bytes_downloaded"] == header_bytes
    print(
        {
            key: adapter.metrics[key]
            for key in (
                "connection_count",
                "imap_command_count",
                "body_bytes_downloaded",
                "header_bytes_downloaded",
            )
        }
    )
