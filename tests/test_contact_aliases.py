"""CONTACT-ALIAS-001: synthetic legacy DB, immutable mail/journals, fake SMTP only."""

import sqlite3
from email import policy
from email.parser import BytesParser
from uuid import uuid4

import pytest

from backend.app import create_app
from backend.contact_views import legacy_id
from backend.identity import contact_key, equivalent_contacts, is_self
from backend.normalize import normalize
from backend.sending import SendError
from backend.storage import Store
from test_25a_regressions import letter
from test_backend import FakeSecrets, TestClient, snap

OWN = "synthetic-owner@mail.ru"
RU, COM = "synthetic-contact@yandex.ru", "synthetic-contact@yandex.com"


class Transport:
    def __init__(self):
        self.calls = []
        self.failure = None

    def send(self, prepared):
        self.calls.append(prepared)
        if self.failure:
            raise self.failure


def content(raw, thread, physical, body):
    return {
        "recipient_text": raw,
        "subject": "Same subject",
        "body": body,
        "mode": "reply",
        "chat_id": legacy_id(raw),
        "compose_thread_id": thread,
        "reply_message_id": physical,
        "selection_revision": None,
    }


def snapshot_rows(store):
    tables = (
        "messages",
        "outgoing",
        "sent_persistence",
        "drafts",
        "draft_versions",
        "draft_submissions",
        "chat_settings",
        "chat_selection_versions",
        "thread_ids",
    )
    return {
        table: [tuple(row) for row in store.db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in tables
    }


@pytest.fixture
def legacy(tmp_path):
    store = Store(tmp_path / "legacy.db")
    transport = Transport()
    secrets = FakeSecrets()
    app = create_app(
        store=store,
        secret_store=secrets,
        token="synthetic",
        sending_enabled=True,
        transport_factory=lambda *args: transport,
    )
    account = store.add_account(OWN, "mailru")["id"]
    secrets.put(account, "synthetic-password")
    original_merge = store.contacts.merge
    # Reproduce pre-policy projections and their persisted context exactly.
    store.contacts.merge = lambda account, chats, buckets: (chats, buckets)
    messages = [
        normalize(
            letter(raw, OWN, i).replace(f"Topic {i}".encode(), b"Same subject"),
            OWN,
            "INBOX",
            "10",
            str(i),
            [],
            "inbox",
            provider="mailru",
        )
        for i, raw in enumerate((RU, COM), 1)
    ]
    snapshots = [snap(messages), snap([], "sent")]
    store.sync(account, snapshots, 50)
    _, buckets = store.projections(account)
    draft_ids = []
    for raw in (RU, COM):
        message = buckets[legacy_id(raw)][0]
        store.set_thread(account, legacy_id(raw), message["thread_id"])
        draft = str(uuid4())
        app.state.drafts.save(
            account,
            draft,
            0,
            str(uuid4()),
            content(raw, message["thread_id"], message["id"], "draft-" + raw.rsplit(".", 1)[1]),
        )
        draft_ids.append(draft)
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer synthetic"})
    yield app, client, account, transport, snapshots, draft_ids, original_merge
    store.db.close()


def enable(env):
    app, _, _, _, _, _, merge = env
    app.state.store.contacts.merge = merge


@pytest.mark.parametrize(
    "left,right",
    [
        (RU, COM),
        (RU, "synthetic-contact@ya.ru"),
        (RU, "synthetic.contact@yandex.by"),
        (RU, "Synthetic.Contact@yandex.kz"),
    ],
)
def test_native_policy_independent_of_connected_provider(left, right):
    assert equivalent_contacts(left, right)
    assert not is_self(OWN, left, "mailru")


@pytest.mark.parametrize(
    "left,right",
    [
        ("person@mail.ru", "person@inbox.ru"),
        ("person@outlook.com", "person@hotmail.com"),
        ("person.name@gmail.com", "personname@gmail.com"),
        ("person.name@workspace.test", "personname@workspace.test"),
        (RU, "synthetic-contact@custom.test"),
        (RU, "syntheticcontact@yandex.com"),
        (RU, "synthetic-contact+tag@yandex.com"),
        (RU, "other@yandex.com"),
        ("person@yahoo.com", "person@yahoo.co.uk"),
    ],
)
def test_unknown_policies_remain_separate(left, right):
    assert not equivalent_contacts(left, right)


def test_two_legacy_chats_one_view_without_changing_persisted_state(legacy):
    app, client, account, _, _, drafts, _ = legacy
    store = app.state.store
    before = snapshot_rows(store)
    enable(legacy)
    chats, buckets = store.projections(account)
    assert len(chats) == 1
    chat = chats[0]
    assert set(chat["legacy_chat_ids"]) == {legacy_id(RU), legacy_id(COM)}
    assert set(chat["addresses"]) == {RU, COM}
    assert len(buckets[chat["id"]]) == 2
    assert len({m["thread_id"] for m in buckets[chat["id"]]}) == 2
    assert before == snapshot_rows(store)
    for old in (legacy_id(RU), legacy_id(COM)):
        result = client.get(f"/api/accounts/{account}/chats/{old}").json()
        assert result["requested_chat_id"] == old
        assert len(result["messages"]) == 2
        assert result["selection_conflict"]
        assert result["active_thread_id"] == store.active_thread(account, old)
        rows = client.get(f"/api/accounts/{account}/drafts?chat_id={old}").json()["drafts"]
        assert {d["draft_id"] for d in rows} == set(drafts)
    assert before == snapshot_rows(store)


def test_anchor_survives_sync_restart_and_new_alias(legacy):
    app, _, account, _, snapshots, _, _ = legacy
    enable(legacy)
    store = app.state.store
    anchor = store.projections(account)[0][0]["id"]
    for _ in range(2):
        store.sync(account, snapshots, 50)
        chats, buckets = store.projections(account)
        assert chats[0]["id"] == anchor and len(buckets[anchor]) == 2
    restored = Store(store.path)
    chats, _ = restored.projections(account)
    assert chats[0]["id"] == anchor
    third = normalize(
        letter("synthetic-contact@ya.ru", OWN, 3), OWN, "INBOX", "10", "3", [], "inbox", provider="mailru"
    )
    restored.sync(account, [snap(snapshots[0].messages + [third]), snap([], "sent")], 50)
    chats, buckets = restored.projections(account)
    assert len(chats) == 1 and chats[0]["id"] == anchor
    assert len(buckets[anchor]) == 3 and len(chats[0]["addresses"]) == 3
    restored.db.close()


@pytest.mark.parametrize("mode", ["reply", "continue", "new"])
def test_send_uses_actual_com_destination_and_original_headers(legacy, mode):
    app, client, account, transport, _, drafts, _ = legacy
    enable(legacy)
    store = app.state.store
    draft = app.state.drafts.get(account, drafts[1])
    updated = dict(draft["content"], mode=mode)
    if mode == "new":
        updated.update(compose_thread_id=None, reply_message_id=None)
    if mode == "continue":
        updated["reply_message_id"] = None
    app.state.drafts.save(account, drafts[1], 1, str(uuid4()), updated)
    request = str(uuid4())
    before_ru = app.state.drafts.get(account, drafts[0])
    result = client.post(
        f"/api/accounts/{account}/drafts/{drafts[1]}/send", json={"source_revision": 2, "request_id": request}
    )
    assert result.status_code == 202, result.text
    assert result.json()["send"]["status"] == "accepted"
    mime = BytesParser(policy=policy.default).parsebytes(transport.calls[0].wire)
    assert str(mime["To"]) == COM
    assert str(mime["Subject"]) == "Same subject"
    if mode == "new":
        assert mime["In-Reply-To"] is None and mime["References"] is None
    else:
        assert str(mime["In-Reply-To"]) == "<synthetic-2@example.test>"
        assert str(mime["References"]).endswith("<synthetic-2@example.test>")
    row = app.state.send_service.outbox.get(account, request)
    assert row["chat_id"] == legacy_id(COM)
    assert row["wire"] == transport.calls[0].wire
    assert app.state.drafts.get(account, drafts[0]) == before_ru
    assert len(store.projections(account)[0]) == 1


def test_existing_uuid_and_uncertain_cannot_be_bypassed_through_other_alias(legacy):
    app, client, account, transport, _, drafts, _ = legacy
    transport.failure = SendError("synthetic", "smtp_result_unknown", "uncertain")
    # Old operation reserved under the old .ru context.
    original = {
        "request_id": str(uuid4()),
        "chat_id": legacy_id(RU),
        "mode": "new",
        "subject": "Legacy",
        "body": "synthetic",
    }
    client.post(f"/api/accounts/{account}/send", json=original)
    store = app.state.store
    before = snapshot_rows(store)
    enable(legacy)
    assert client.post(f"/api/accounts/{account}/send", json=original).json()["send"]["status"] == "uncertain"
    response = client.post(
        f"/api/accounts/{account}/drafts/{drafts[1]}/send",
        json={"source_revision": 1, "request_id": str(uuid4())},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "contact_attempt_active"
    assert len(transport.calls) == 1
    assert before == snapshot_rows(store)


def test_old_accepted_outbox_fingerprint_wire_sent_and_drafts_unchanged(legacy):
    app, client, account, transport, _, _, _ = legacy
    old = {
        "request_id": str(uuid4()),
        "chat_id": legacy_id(COM),
        "mode": "new",
        "subject": "Legacy",
        "body": "synthetic",
    }
    assert client.post(f"/api/accounts/{account}/send", json=old).json()["send"]["status"] == "accepted"
    outbox = app.state.send_service.outbox
    row = outbox.get(account, old["request_id"])
    outbox.sent_state.ensure(row)
    before = snapshot_rows(app.state.store)
    enable(legacy)
    app.state.store.projections(account)
    assert before == snapshot_rows(app.state.store)
    assert client.post(f"/api/accounts/{account}/send", json=old).json()["send"]["status"] == "accepted"
    assert len(transport.calls) == 1
    assert before == snapshot_rows(app.state.store)


def test_additive_upgrade_on_synthetic_copy_preserves_ids_and_draft_recovery(legacy, tmp_path):
    app, _, account, _, _, drafts, _ = legacy
    store = app.state.store
    before = snapshot_rows(store)
    path = tmp_path / "copy.db"
    copy = sqlite3.connect(path)
    store.db.backup(copy)
    copy.execute("DROP TABLE contact_view_members")
    copy.execute("DROP TABLE contact_views")
    copy.commit()
    copy.close()
    restored = Store(path)
    app2 = create_app(store=restored, token="synthetic", secret_store=FakeSecrets())
    assert snapshot_rows(restored) == before
    assert len(restored.projections(account)[0]) == 1
    for draft in drafts:
        recovered = app2.state.drafts.get(account, draft)
        assert recovered["revision"] == 1
        assert recovered["content"]["chat_id"] in {legacy_id(RU), legacy_id(COM)}
    assert snapshot_rows(restored) == before
    assert restored.db.execute("PRAGMA foreign_key_check").fetchall() == []
    restored.db.close()


def test_account_isolation_and_no_group_reclassification(legacy):
    app, _, account, _, _, _, _ = legacy
    enable(legacy)
    store = app.state.store
    second = store.add_account("other@mail.ru", "mailru")["id"]
    store.projections(account)
    assert (
        store.db.execute("SELECT count(*) FROM contact_views WHERE account_id=?", (second,)).fetchone()[0]
        == 0
    )
    assert store.projections(second)[0] == []
    group = normalize(letter(RU, OWN, 4, cc=COM), OWN, "INBOX", "10", "4", [], "inbox", provider="mailru")
    from backend.conversations import project

    chats, _ = project(OWN, [group.dump()], provider="mailru")
    assert len(chats) == 1 and chats[0]["kind"] == "group"
    assert contact_key(RU) == contact_key(COM)


def test_mapping_transaction_rollback_and_recovery(legacy):
    app, _, account, _, _, _, _ = legacy
    store = app.state.store
    before = snapshot_rows(store)
    enable(legacy)
    store.db.execute("""CREATE TRIGGER fail_contact_registry BEFORE INSERT ON contact_view_members
        BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store.projections(account)
    assert store.db.execute("SELECT count(*) FROM contact_views").fetchone()[0] == 0
    assert store.db.execute("SELECT count(*) FROM contact_view_members").fetchone()[0] == 0
    assert before == snapshot_rows(store)
    store.db.execute("DROP TRIGGER fail_contact_registry")
    assert len(store.projections(account)[0]) == 1
    assert before == snapshot_rows(store)


def test_equivalent_reply_to_is_exposed_as_actual_destination(legacy):
    app, client, account, transport, _, drafts, _ = legacy
    store = app.state.store
    # Synthetic original with a documented equivalent Reply-To; payload is not
    # rewritten by the implementation. This is fixture preparation only.
    from backend.models import SyncResult

    raw = letter(RU, OWN, 9).replace(f"Reply-To: {RU}".encode(), f"Reply-To: {COM}".encode())
    message = normalize(raw, OWN, "INBOX", "10", "9", [], "inbox", provider="mailru")
    store.sync(account, SyncResult([snap([message]), snap([], "sent")]), 50)
    enable(legacy)
    detail = client.get(f"/api/accounts/{account}/chats/{legacy_id(RU)}").json()
    assert detail["messages"][0]["reply_destination"] == COM
    target = detail["messages"][0]
    draft = app.state.drafts.get(account, drafts[0])
    value = {
        **draft["content"],
        "recipient_text": COM,
        "compose_thread_id": target["thread_id"],
        "reply_message_id": target["id"],
    }
    app.state.drafts.save(account, drafts[0], 1, str(uuid4()), value)
    response = client.post(
        f"/api/accounts/{account}/drafts/{drafts[0]}/send",
        json={"source_revision": 2, "request_id": str(uuid4())},
    )
    assert response.json()["send"]["status"] == "accepted"
    assert str(BytesParser(policy=policy.default).parsebytes(transport.calls[0].wire)["To"]) == COM


def test_other_alias_legacy_api_does_not_create_another_intent(legacy):
    app, client, account, transport, _, _, _ = legacy
    original = {
        "request_id": str(uuid4()),
        "chat_id": legacy_id(RU),
        "mode": "new",
        "subject": "A",
        "body": "synthetic",
    }
    transport.failure = SendError("synthetic", "smtp_result_unknown", "uncertain")
    client.post(f"/api/accounts/{account}/send", json=original)
    enable(legacy)
    count = app.state.store.db.execute("SELECT count(*) FROM outgoing").fetchone()[0]
    response = client.post(
        f"/api/accounts/{account}/send",
        json={**original, "request_id": str(uuid4()), "chat_id": legacy_id(COM)},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "contact_attempt_active"
    assert app.state.store.db.execute("SELECT count(*) FROM outgoing").fetchone()[0] == count
    assert len(transport.calls) == 1
