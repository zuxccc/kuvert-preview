from pathlib import Path

import asyncio

import httpx
import pytest

from backend.app import create_app
from backend.conversations import project
from backend.models import FolderSnapshot, ProviderError, SendIntent
from backend.normalize import normalize
from backend.secrets import SecretStore
from backend.storage import Store


class TestClient:
    """Direct ASGI client; heartbeat handles restricted sandbox wakeup sockets.

    The environment can delay cross-thread event-loop notifications indefinitely.
    A periodic wake keeps genuine threadpool callbacks progressing, without
    monkeypatching production code or replacing the API transport with mocks.
    """

    __test__ = False

    def __init__(self, app, base_url, headers):
        self.app, self.base_url, self.headers = app, base_url, headers

    def request(self, method, path, **kwargs):
        async def run():
            async def heartbeat():
                while True:
                    await asyncio.sleep(0.01)

            task = asyncio.create_task(heartbeat())
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=self.app), base_url=self.base_url, headers=self.headers
                ) as client:
                    return await client.request(method, path, **kwargs)
            finally:
                task.cancel()

        return asyncio.run(run())

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)

    def put(self, path, **kwargs):
        return self.request("PUT", path, **kwargs)


OWN = "me@yandex.ru"


def message(
    uid="1",
    sender="Alice <alice@example.org>",
    to=OWN,
    subject="One",
    mid="<one@example.org>",
    refs="",
    reply="",
    role="inbox",
    date="Mon, 02 Nov 2026 10:00:00 +0000",
    folder=None,
    validity="10",
    body="Hello",
):
    raw = f"From: {sender}\r\nTo: {to}\r\nSubject: {subject}\r\nDate: {date}\r\nMessage-ID: {mid}\r\nReferences: {refs}\r\nIn-Reply-To: {reply}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{body}".encode()
    return normalize(raw, OWN, folder or ("INBOX" if role == "inbox" else "Sent"), validity, uid, [], role)


def snap(messages, role="inbox", total=None, validity="10"):
    return FolderSnapshot(
        "INBOX" if role == "inbox" else "Sent",
        role,
        validity,
        total if total is not None else [m.uid for m in messages],
        messages,
    )


def test_mime_normalization():
    raw = b'From: =?utf-8?b?0JDQu9C40YHQsA==?= <alice@example.org>\r\nTo: me@yandex.ru\r\nSubject: =?utf-8?b?0KLQtdGB0YI=?=\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=abc\r\n\r\n--abc\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nHello\r\n--abc\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename="a.pdf"\r\n\r\npdf\r\n--abc--\r\n'
    m = normalize(raw, OWN, "INBOX", "1", "1", [], "inbox")
    assert m.subject == "Тест"
    assert m.sender.name == "Алиса"
    assert m.attachments[0]["filename"] == "a.pdf"
    assert "Hello" in m.body


def test_html_not_rendered_or_external_resources_fetched():
    raw = b'From: a@b.org\r\nTo: me@yandex.ru\r\nContent-Type: text/html\r\n\r\n<script>evil()</script><p>Hello</p><img src="https://tracking.invalid/x">'
    m = normalize(raw, OWN, "INBOX", "1", "1", [], "inbox")
    assert "Hello" in m.body and "evil" not in m.body and "tracking" not in m.body


def test_direction_requires_sent_folder_and_own_sender():
    assert message().direction == "incoming"
    assert message(sender=OWN, to="alice@example.org", role="sent").direction == "outgoing"
    assert message(sender=OWN).direction == "unknown"
    assert message(sender="alice@example.org", role="sent").direction == "incoming"


def test_subjects_do_not_split_personal_chat():
    chats, buckets = project(
        OWN, [message().dump(), message("2", subject="Two", mid="<two@example.org>").dump()]
    )
    assert len(chats) == 1 and len(buckets[chats[0]["id"]]) == 2
    assert len({m["thread_id"] for m in buckets[chats[0]["id"]]}) == 2


def test_group_and_ambiguous_recipients_never_enter_personal_chat():
    messages = [
        message().dump(),
        message("2", to=OWN + ", bob@example.org").dump(),
        message("3", to="hidden@example.org").dump(),
    ]
    chats, _ = project(OWN, messages)
    assert {c["kind"] for c in chats} == {"personal", "group"}
    personal = next(c for c in chats if c["kind"] == "personal")
    assert personal["participants"] == ["alice@example.org"]


def test_bcc_unknown_is_not_assumed_personal():
    chats, _ = project(OWN, [message(to="undisclosed-recipients:;").dump()])
    assert chats[0]["kind"] == "uncertain"


def test_inbox_dialogs_are_same_chat_and_sort():
    messages = [
        message().dump(),
        message(
            "2", sender=OWN, to="alice@example.org", role="sent", date="Mon, 02 Nov 2026 11:00:00 +0000"
        ).dump(),
        message("3", sender="Bob <bob@example.org>", date="Mon, 02 Nov 2026 12:00:00 +0000").dump(),
    ]
    chats, _ = project(OWN, messages)
    assert chats[0]["participants"] == ["bob@example.org"]
    alice = chats[1]
    assert alice["in_inbox"] and alice["participated"]


def test_thread_headers_not_same_subject():
    a = message(mid="<root@example.org>")
    b = message("2", mid="<zreply@example.org>", reply="<root@example.org>")
    c = message("3", mid="<independent@example.org>")
    chats, buckets = project(OWN, [a.dump(), b.dump(), c.dump()])
    values = {m["message_id"]: m["thread_id"] for m in buckets[chats[0]["id"]]}
    assert values[a.message_id] == values[b.message_id] != values[c.message_id]
    _, older = project(OWN, [a.dump()])
    assert next(iter(older.values()))[0]["thread_id"] == values[a.message_id]


def test_missing_malformed_headers_safe():
    m = normalize(
        b"From: invalid\r\nDate: nonsense\r\nMessage-ID: invalid\r\nReferences: invalid\r\n\r\nbody",
        OWN,
        "INBOX",
        "5",
        "1",
        [],
        "inbox",
    )
    assert m.message_id is None and m.references == []
    assert m.date.startswith("1970") and m.direction == "unknown"
    assert m.sender.email == ""


def test_occurrence_identity_uses_folder_and_uidvalidity():
    a, b, c = message(), message(folder="Archive"), message(validity="11")
    assert len({a.id, b.id, c.id}) == 3


def test_repeat_sync_deduplicates_but_message_id_not_physical_key(tmp_path):
    store = Store(tmp_path / "cache.db")
    a = store.add_account(OWN)
    values = [message(), message("2", body="Other physical email same Message-ID")]
    store.sync(a["id"], [snap(values)], 50)
    store.sync(a["id"], [snap(values)], 50)
    _, buckets = store.projections(a["id"])
    assert sum(map(len, buckets.values())) == 2


def test_remote_deletion_removes_inbox_and_preserves_outgoing(tmp_path):
    store = Store(tmp_path / "cache.db")
    a = store.add_account(OWN)
    outgoing = message("2", sender=OWN, to="alice@example.org", role="sent")
    store.sync(a["id"], [snap([message()]), snap([outgoing], "sent")], 50)
    store.sync(a["id"], [snap([]), snap([outgoing], "sent")], 50)
    chats, _ = store.projections(a["id"])
    assert len(chats) == 1 and not chats[0]["in_inbox"] and chats[0]["participated"]


def test_partial_window_not_interpreted_as_deletion(tmp_path):
    store = Store(tmp_path / "cache.db")
    a = store.add_account(OWN)
    store.sync(a["id"], [snap([message(), message("2")])], 2)
    store.sync(a["id"], [snap([message("2")], total=["1", "2", "3"])], 1)
    _, buckets = store.projections(a["id"])
    assert sum(map(len, buckets.values())) == 2
    assert store.account(a["id"])["coverage"] == "partial"


def test_uidvalidity_reset_does_not_reuse_old_occurrence(tmp_path):
    store = Store(tmp_path / "cache.db")
    a = store.add_account(OWN)
    store.sync(a["id"], [snap([message()])], 50)
    new = message(validity="11", body="replacement")
    store.sync(a["id"], [snap([new], validity="11")], 50)
    chats, buckets = store.projections(a["id"])
    assert len(buckets[chats[0]["id"]]) == 1
    assert buckets[chats[0]["id"]][0]["body"] == "replacement"


def test_active_thread_survives_restart(tmp_path):
    path = tmp_path / "cache.db"
    store = Store(path)
    a = store.add_account(OWN)
    store.sync(a["id"], [snap([message()])], 50)
    chats, buckets = store.projections(a["id"])
    chat_id = chats[0]["id"]
    thread = buckets[chat_id][0]["thread_id"]
    store.set_thread(a["id"], chat_id, thread)
    second = Store(path)
    assert second.active_thread(a["id"], chat_id) == thread


class FakeSecrets(SecretStore):
    def __init__(self):
        super().__init__()
        self._backend = None


class FakeProvider:
    fail = False
    snapshots = []

    def __init__(self, email, password):
        self.email = email

    def check_connection(self):
        if self.fail:
            raise ProviderError("Проверочная ошибка подключения.")

    def fetch(self, limit, cached=None):
        self.check_connection()
        return self.snapshots

    def list_folders(self):
        return [{"name": "INBOX", "role": "inbox"}]


@pytest.fixture
def api(tmp_path):
    FakeProvider.fail = False
    FakeProvider.snapshots = [
        snap([message()]),
        snap([message("2", sender=OWN, to="alice@example.org", role="sent")], "sent"),
    ]
    app = create_app(
        store=Store(tmp_path / "cache.db"),
        provider_factory=FakeProvider,
        secret_store=FakeSecrets(),
        token="test-token",
    )
    client = TestClient(app, base_url="http://127.0.0.1:8765", headers={"Authorization": "Bearer test-token"})
    return client, app


def test_api_vertical_slice_and_persistence(api):
    client, app = api
    created = client.post("/api/accounts", json={"email": OWN, "password": "synthetic-app-password"})
    assert created.status_code == 201
    account = created.json()["id"]
    assert client.post(f"/api/accounts/{account}/sync", json={"limit": 50}).status_code == 200
    inbox = client.get(f"/api/accounts/{account}/chats?section=inbox").json()
    dialogs = client.get(f"/api/accounts/{account}/chats?section=dialogs").json()
    assert inbox["chats"][0]["id"] == dialogs["chats"][0]["id"]
    chat = inbox["chats"][0]["id"]
    details = client.get(f"/api/accounts/{account}/chats/{chat}?view=all").json()
    assert len(details["messages"]) == 2
    assert len(client.get(f"/api/accounts/{account}/chats/{chat}?view=inbox").json()["messages"]) == 1
    thread = details["threads"][0]["id"]
    assert (
        client.put(
            f"/api/accounts/{account}/chats/{chat}/active-thread", json={"thread_id": thread}
        ).status_code
        == 200
    )
    assert client.get(f"/api/accounts/{account}/chats/{chat}").json()["active_thread_id"] == thread
    assert (
        client.put(
            f"/api/accounts/{account}/chats/{chat}/active-thread", json={"thread_id": "other"}
        ).status_code
        == 422
    )
    assert "synthetic-app-password" not in Path(app.state.store.path).read_bytes().decode(errors="ignore")


def test_api_provider_error_preserves_cache(api):
    client, app = api
    account = client.post("/api/accounts", json={"email": OWN, "password": "test-only"}).json()["id"]
    client.post(f"/api/accounts/{account}/sync", json={})
    FakeProvider.fail = True
    response = client.post(f"/api/accounts/{account}/sync", json={})
    assert response.status_code == 502
    assert client.get(f"/api/accounts/{account}/chats").json()["chats"]
    assert client.get("/api/accounts").json()["accounts"][0]["coverage"] == "stale"


def test_api_auth_host_origin_and_validation_do_not_leak(api):
    client, app = api
    assert client.get("/api/session", headers={"Authorization": ""}).status_code == 401
    assert client.get("/api/accounts", headers={"Host": "attacker.example"}).status_code == 403
    assert client.get("/api/session", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/api/accounts", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    response = client.post("/api/accounts", json={"email": "invalid", "password": "DO-NOT-ECHO"})
    assert response.status_code == 422 and "DO-NOT-ECHO" not in response.text


def test_restart_requires_secret_reentry_but_retains_cache(api):
    client, app = api
    account = client.post("/api/accounts", json={"email": OWN, "password": "test-only"}).json()["id"]
    client.post(f"/api/accounts/{account}/sync", json={})
    second = create_app(
        store=Store(app.state.store.path),
        provider_factory=FakeProvider,
        secret_store=FakeSecrets(),
        token="test-token",
    )
    other = TestClient(
        second, base_url="http://127.0.0.1:8765", headers={"Authorization": "Bearer test-token"}
    )
    assert not other.get("/api/accounts").json()["accounts"][0]["credential_available"]
    assert other.get("/api/accounts").json()["accounts"][0]["freshness"] == "stale"
    assert other.get(f"/api/accounts/{account}/chats").json()["chats"]
    assert other.post(f"/api/accounts/{account}/sync", json={}).status_code == 409
    assert other.post(f"/api/accounts/{account}/unlock", json={"password": "test-only"}).status_code == 200


def test_send_contract_requires_explicit_context():
    with pytest.raises(ValueError):
        SendIntent("new", "chat", ["a@example.org"], [], "text").validate()
    with pytest.raises(ValueError):
        SendIntent("reply", "chat", ["a@example.org"], [], "text").validate()
    SendIntent("continue", "chat", ["a@example.org"], [], "text", thread_id="thread").validate()


def test_selected_thread_stable_when_older_ancestor_discovered(tmp_path):
    store = Store(tmp_path / "cache.db")
    account = store.add_account(OWN)["id"]
    b = message("2", mid="<b@example.org>", refs="<a@example.org>")
    store.sync(account, [snap([b])], 50)
    chats, buckets = store.projections(account)
    chat = chats[0]["id"]
    selected = buckets[chat][0]["thread_id"]
    store.set_thread(account, chat, selected)
    a = message("1", mid="<a@example.org>", refs="<z@example.org>")
    store.sync(account, [snap([a, b])], 50)
    chats, buckets = store.projections(account)
    assert {m["thread_id"] for m in buckets[chat]} == {selected}
    assert store.active_thread(account, chat) == selected


def test_cached_old_flags_refresh_outside_body_window(tmp_path):
    store = Store(tmp_path / "cache.db")
    account = store.add_account(OWN)["id"]
    old = message("1")
    store.sync(account, [snap([old])], 1)
    new = message("2")
    snapshot = snap([new], total=["1", "2"])
    snapshot.flags_by_uid = {"1": ["\\Seen", "\\Deleted"]}
    store.sync(account, [snapshot], 1)
    _, buckets = store.projections(account)
    values = [m for ms in buckets.values() for m in ms]
    previous = next(m for m in values if m["uid"] == "1")
    assert not previous["unread"] and not previous["in_inbox"]


def test_deep_reply_graph_avoids_recursion_limit():
    values = [
        message(str(i), mid=f"<m{i}@example.org>", reply=f"<m{i + 1}@example.org>").dump()
        for i in range(1100)
    ]
    chats, buckets = project(OWN, values)
    assert len(chats) == 1
    assert len({m["thread_id"] for m in buckets[chats[0]["id"]]}) == 1


def test_contact_identity_preserves_local_part_case():
    chats, _ = project(
        OWN, [message(sender="Alice@example.org").dump(), message("2", sender="alice@example.org").dump()]
    )
    assert len(chats) == 2
    assert {tuple(c["participants"]) for c in chats} == {("Alice@example.org",), ("alice@example.org",)}
