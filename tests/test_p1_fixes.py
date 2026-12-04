"""Approved QA-003/004 regressions: temporary databases, synthetic mail only."""

import sqlite3

import pytest

from backend.app import create_app
from backend.conversations import digest, project
from backend.models import ProviderError, SyncResult
from backend.storage import Store
from test_backend import OWN, FakeProvider, FakeSecrets, TestClient, message, snap


def state(store):
    return {
        table: [tuple(r) for r in store.db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in ("accounts", "messages", "folders", "thread_ids", "chat_settings")
    }


def seed(tmp_path):
    store = Store(tmp_path / "p1.db")
    account = store.add_account(OWN)["id"]
    incoming = message(mid="<in@example.test>")
    outgoing = message("2", sender=OWN, to="alice@example.org", role="sent", mid="<out@example.test>")
    store.sync(account, [snap([incoming]), snap([outgoing], "sent")], 50)
    chats, buckets = store.projections(account)
    chat = chats[0]["id"]
    store.set_thread(account, chat, buckets[chat][0]["thread_id"])
    return store, account, incoming, outgoing


def test_missing_folder_rejects_whole_snapshot_and_retry_recovers(tmp_path):
    store, account, incoming, outgoing = seed(tmp_path)
    before = state(store)
    changed = message(body="must not commit")
    with pytest.raises(ProviderError, match="Неполный снимок"):
        store.sync(account, [snap([changed])], 200)
    assert state(store) == before
    store.sync(account, [snap([incoming]), snap([outgoing], "sent")], 50)
    assert store.account(account)["coverage"] == "complete"
    assert state(store)["messages"] == before["messages"]


def test_partial_inventory_and_malformed_occurrences_rejected_before_commit(tmp_path):
    store, account, incoming, outgoing = seed(tmp_path)
    before = state(store)
    partial = snap([incoming])
    partial.inventory_complete = False
    with pytest.raises(ProviderError):
        store.sync(account, [partial, snap([outgoing], "sent")], 50)
    assert state(store) == before
    wrong = snap([message(validity="unrelated-generation")])
    with pytest.raises(ProviderError):
        store.sync(account, [wrong, snap([outgoing], "sent")], 50)
    assert state(store) == before


def test_sql_failure_rolls_back_deletes_upserts_flags_and_account_state(tmp_path):
    store, account, incoming, outgoing = seed(tmp_path)
    # UID 1 would be deleted and UID 3 inserted before UID 4 raises an error.
    replacement = message("3", body="new body")
    rejected = message("4", body="not committed")
    with store.db:
        store.db.execute(
            "CREATE TRIGGER qa_abort BEFORE INSERT ON messages "
            "WHEN NEW.uid='4' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END"
        )
    before = state(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.sync(account, [snap([replacement, rejected]), snap([outgoing], "sent")], 100)
    assert state(store) == before
    with store.db:
        store.db.execute("DROP TRIGGER qa_abort")
    store.sync(account, [snap([replacement, rejected]), snap([outgoing], "sent")], 100)
    assert store.account(account)["sync_limit"] == 100


def test_explicit_deletion_is_distinct_from_absence_and_idempotent(tmp_path):
    store, account, incoming, _ = seed(tmp_path)
    result = SyncResult([snap([incoming])], deleted_folders={"Sent"})
    store.sync(account, result, 50)
    store.sync(account, result, 50)
    assert store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    assert store.account(account)["coverage"] == "partial"  # no falsely complete Sent coverage


def test_confirmed_rename_preserves_occurrence_evidence_and_selection(tmp_path):
    store = Store(tmp_path / "rename.db")
    account = store.add_account(OWN)["id"]
    outgoing = message("1", sender=OWN, to="alice@example.org", role="sent", mid="")
    store.sync(account, [snap([]), snap([outgoing], "sent")], 50)
    chats, buckets = store.projections(account)
    chat = chats[0]["id"]
    selected = buckets[chat][0]["thread_id"]
    store.set_thread(account, chat, selected)
    renamed_message = message(
        "1", sender=OWN, to="alice@example.org", role="sent", mid="", folder="RenamedSent"
    )
    renamed = snap([renamed_message], "sent")
    renamed.name = "RenamedSent"
    result = SyncResult([snap([]), renamed], renamed_folders={"Sent": "RenamedSent"})
    store.sync(account, result, 50)
    store.sync(account, result, 50)  # replay of acknowledged evidence
    chats, buckets = store.projections(account)
    assert len(buckets[chat]) == 1
    assert buckets[chat][0]["folder"] == "RenamedSent"
    assert buckets[chat][0]["thread_id"] == selected
    assert store.active_thread(account, chat) == selected


def test_rename_without_identity_evidence_rejected(tmp_path):
    store, account, incoming, outgoing = seed(tmp_path)
    renamed = snap([outgoing], "sent")
    renamed.name, renamed.uidvalidity = "UnprovenSent", "new-generation"
    before = state(store)
    with pytest.raises(ProviderError):
        store.sync(
            account, SyncResult([snap([incoming]), renamed], renamed_folders={"Sent": "UnprovenSent"}), 50
        )
    assert state(store) == before


def test_api_incomplete_snapshot_is_stale_not_success_and_retry_works(tmp_path):
    FakeProvider.fail = False
    incoming, outgoing = message(), message("2", sender=OWN, to="alice@example.org", role="sent")
    FakeProvider.snapshots = [snap([incoming]), snap([outgoing], "sent")]
    store = Store(tmp_path / "api.db")
    app = create_app(store=store, provider_factory=FakeProvider, secret_store=FakeSecrets(), token="qa-local")
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer qa-local"})
    account = client.post("/api/accounts", json={"email": OWN, "password": "synthetic"}).json()["id"]
    original = client.post(f"/api/accounts/{account}/sync", json={}).json()
    before = state(store)
    FakeProvider.snapshots = [snap([incoming])]
    response = client.post(f"/api/accounts/{account}/sync", json={})
    assert response.status_code == 502
    current = client.get("/api/accounts").json()["accounts"][0]
    assert current["coverage"] == "stale" and current["freshness"] == "stale"
    assert current["last_sync"] == original["last_sync"]
    assert state(store)["messages"] == before["messages"]
    assert state(store)["folders"] == before["folders"]
    FakeProvider.snapshots = [snap([incoming]), snap([outgoing], "sent")]
    assert client.post(f"/api/accounts/{account}/sync", json={}).json()["freshness"] == "current"


def test_api_sql_failure_is_sanitized_and_retryable(tmp_path):
    FakeProvider.fail = False
    FakeProvider.snapshots = [snap([message()]), snap([], "sent")]
    store = Store(tmp_path / "sql-api.db")
    app = create_app(store=store, provider_factory=FakeProvider, secret_store=FakeSecrets(), token="qa-local")
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer qa-local"})
    account = client.post("/api/accounts", json={"email": OWN, "password": "synthetic"}).json()["id"]
    client.post(f"/api/accounts/{account}/sync", json={})
    with store.db:
        store.db.execute(
            "CREATE TRIGGER qa_abort BEFORE INSERT ON messages "
            "BEGIN SELECT RAISE(ABORT,'private diagnostic body'); END"
        )
    response = client.post(f"/api/accounts/{account}/sync", json={})
    assert response.status_code == 503
    assert "private diagnostic body" not in response.text
    assert client.get(f"/api/accounts/{account}/chats").json()["chats"]
    with store.db:
        store.db.execute("DROP TRIGGER qa_abort")
    assert client.post(f"/api/accounts/{account}/sync", json={}).status_code == 200


def values(store, account):
    chats, buckets = store.projections(account)
    return chats, {m["uid"]: m for group in buckets.values() for m in group}


def test_collision_added_after_selection_preserves_unique_physical_owner(tmp_path):
    store = Store(tmp_path / "selected.db")
    account = store.add_account(OWN)["id"]
    first = message("1", mid="<collision@example.test>", body="A")
    store.sync(account, [snap([first])], 50)
    chats, before = values(store, account)
    chat, selected = chats[0]["id"], before["1"]["thread_id"]
    store.set_thread(account, chat, selected)
    second = message("2", mid=first.message_id, body="B")
    for _ in range(3):
        store.sync(account, [snap([first, second])], 50)
        _, current = values(store, account)
        assert current["1"]["thread_id"] == selected != current["2"]["thread_id"]
        assert store.active_thread(account, chat) == selected
    restarted = Store(store.path)
    assert values(restarted, account)[1]["1"]["thread_id"] == selected
    assert restarted.active_thread(account, chat) == selected


@pytest.mark.parametrize("legacy", [False, True])
def test_split_selection_is_cleared_instead_of_reassigned(tmp_path, legacy):
    store = Store(tmp_path / "split.db")
    account = store.add_account(OWN)["id"]
    first = message("1", mid="<collision@example.test>")
    reply = message("2", mid="<reply@example.test>", reply=first.message_id)
    store.sync(account, [snap([first, reply])], 50)
    chats, before = values(store, account)
    chat, selected = chats[0]["id"], before["1"]["thread_id"]
    assert before["2"]["thread_id"] == selected
    store.set_thread(account, chat, selected)
    if legacy:
        with store.db:
            store.db.execute("DELETE FROM thread_ids WHERE anchor LIKE 'occurrence:%'")
    collision = message("3", mid=first.message_id, body="Independent")
    store.sync(account, [snap([first, reply, collision])], 50)
    _, after = values(store, account)
    assert len({m["thread_id"] for m in after.values()}) == 3
    assert store.active_thread(account, chat) is None
    assert selected not in {m["thread_id"] for m in after.values()}
    assert {uid: m["thread_id"] for uid, m in values(Store(store.path), account)[1].items()} == {
        uid: m["thread_id"] for uid, m in after.items()
    }


@pytest.mark.parametrize(
    "references,reply_to",
    [
        ("<collision@example.test>", ""),
        ("", "<collision@example.test>"),
        ("<root-a@example.test> <collision@example.test> <root-b@example.test>", ""),
        ("<root-a@example.test>", "<collision@example.test>"),
    ],
)
def test_conflicting_references_do_not_bridge_any_roots(references, reply_to):
    a = message("1", mid="<collision@example.test>", body="A")
    b = message("2", mid=a.message_id, body="B")
    root_a = message("3", mid="<root-a@example.test>")
    root_b = message("4", mid="<root-b@example.test>")
    reply = message("5", mid="<reply@example.test>", refs=references, reply=reply_to)
    _, buckets = project(OWN, [m.dump() for m in [a, b, root_a, root_b, reply]])
    assert len({m["thread_id"] for group in buckets.values() for m in group}) == 5


def test_observed_collision_remains_isolated_after_copy_disappears(tmp_path):
    store = Store(tmp_path / "remembered.db")
    account = store.add_account(OWN)["id"]
    a = message("1", mid="<collision@example.test>", body="A")
    b = message("2", mid=a.message_id, body="B")
    reply = message("3", mid="<reply@example.test>", reply=a.message_id)
    store.sync(account, [snap([a, b, reply])], 50)
    _, before = values(store, account)
    store.sync(account, [snap([a, reply])], 50)
    _, after = values(Store(store.path), account)
    assert len(after) == 2
    assert {uid: m["thread_id"] for uid, m in after.items()} == {
        uid: before[uid]["thread_id"] for uid in after
    }
    assert after["1"]["thread_id"] != after["3"]["thread_id"]


def test_unaffected_selection_survives_other_branch_collision(tmp_path):
    store = Store(tmp_path / "unaffected.db")
    account = store.add_account(OWN)["id"]
    chosen = message("1", mid="<chosen@example.test>")
    collision_a = message("2", mid="<collision@example.test>", body="A")
    store.sync(account, [snap([chosen, collision_a])], 50)
    chats, before = values(store, account)
    chat, selected = chats[0]["id"], before["1"]["thread_id"]
    store.set_thread(account, chat, selected)
    collision_b = message("3", mid=collision_a.message_id, body="B")
    store.sync(account, [snap([chosen, collision_a, collision_b])], 50)
    assert values(store, account)[1]["1"]["thread_id"] == selected
    assert store.active_thread(account, chat) == selected
    assert selected == digest(chosen.message_id)


def test_rename_and_thread_evidence_roll_back_if_later_write_fails(tmp_path):
    store, account, incoming, outgoing = seed(tmp_path)
    renamed_message = message(
        "2", sender=OWN, to="alice@example.org", role="sent", mid=outgoing.message_id, folder="RenamedSent"
    )
    renamed = snap([renamed_message], "sent")
    renamed.name = "RenamedSent"
    with store.db:
        store.db.execute(
            "CREATE TRIGGER qa_abort BEFORE INSERT ON messages "
            "WHEN NEW.folder='INBOX' BEGIN SELECT RAISE(ABORT,'synthetic'); END"
        )
    before = state(store)
    result = SyncResult([snap([incoming]), renamed], renamed_folders={"Sent": "RenamedSent"})
    with pytest.raises(sqlite3.IntegrityError):
        store.sync(account, result, 50)
    assert state(store) == before
    with store.db:
        store.db.execute("DROP TRIGGER qa_abort")
    store.sync(account, result, 50)
    assert store.db.execute("SELECT count(*) FROM folders WHERE name='RenamedSent'").fetchone()[0] == 1


def test_api_collision_selection_and_repeat_sync_survive_restart(tmp_path):
    FakeProvider.fail = False
    a = message("1", mid="<collision@example.test>", body="A")
    b = message("2", mid=a.message_id, body="B")
    reply = message("3", mid="<reply@example.test>", reply=a.message_id)
    FakeProvider.snapshots = [snap([a, b, reply]), snap([], "sent")]
    store = Store(tmp_path / "collision-api.db")
    app = create_app(store=store, provider_factory=FakeProvider, secret_store=FakeSecrets(), token="qa-local")
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer qa-local"})
    account = client.post("/api/accounts", json={"email": OWN, "password": "synthetic"}).json()["id"]
    client.post(f"/api/accounts/{account}/sync", json={})
    chat = client.get(f"/api/accounts/{account}/chats").json()["chats"][0]["id"]
    path = f"/api/accounts/{account}/chats/{chat}"
    detail = client.get(path).json()
    assert len(detail["messages"]) == len(detail["threads"]) == 3
    selected = next(m["thread_id"] for m in detail["messages"] if m["uid"] == "2")
    assert client.put(path + "/active-thread", json={"thread_id": selected}).status_code == 200
    for _ in range(2):
        assert client.post(f"/api/accounts/{account}/sync", json={}).status_code == 200
        refreshed = client.get(path).json()
        assert refreshed["active_thread_id"] == selected
        assert len(refreshed["messages"]) == len(refreshed["threads"]) == 3
    restarted = create_app(store=Store(store.path), secret_store=FakeSecrets(), token="qa-restart")
    other = TestClient(restarted, "http://127.0.0.1:8765", {"Authorization": "Bearer qa-restart"})
    assert other.get(path).json()["active_thread_id"] == selected
