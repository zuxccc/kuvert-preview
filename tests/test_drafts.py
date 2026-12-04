"""M1 synthetic draft/send recovery. Never connect to a mail server."""

import json
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from uuid import uuid4

import pytest

from backend.app import create_app
from backend.conversations import digest
from backend.drafts import DraftError
from backend.outbox import fingerprint
from backend.sending import SendError
from backend.storage import Store
from test_backend import FakeSecrets, TestClient
from test_sending import FakeTransport, sending_api as sending_api


def content(**kw):
    return {
        "recipient_text": "new-person@example.test",
        "subject": "Тема",
        "body": "Точный текст\n",
        "mode": "new",
        "chat_id": None,
        "compose_thread_id": None,
        "reply_message_id": None,
        "selection_revision": None,
        **kw,
    }


def save(client, account, draft=None, revision=0, data=None, mutation=None):
    draft = draft or str(uuid4())
    response = client.put(
        f"/api/accounts/{account}/drafts/{draft}",
        json={
            "expected_revision": revision,
            "mutation_id": mutation or str(uuid4()),
            "content": data or content(),
        },
    )
    return draft, response


def submit(client, account, draft, revision=1, request=None, retry=None):
    return client.post(
        f"/api/accounts/{account}/drafts/{draft}/send",
        json={
            "source_revision": revision,
            "request_id": request or str(uuid4()),
            **({"retry_of_request_id": retry} if retry else {}),
        },
    )


def test_new_recipient_uses_existing_pipeline_and_one_chat(sending_api):
    client, app, account, _, _ = sending_api
    draft, response = save(client, account)
    assert response.status_code == 200
    assert len(FakeTransport.calls) == 0
    req = str(uuid4())
    result = submit(client, account, draft, request=req)
    assert result.status_code == 202
    assert result.json()["send"]["status"] == "accepted"
    assert submit(client, account, draft, request=req).json()["send"]["status"] == "accepted"
    assert len(FakeTransport.calls) == 1
    chats = client.get(f"/api/accounts/{account}/chats?section=dialogs").json()["chats"]
    assert len([c for c in chats if c["id"] == digest("personal:new-person@example.test")]) == 1
    row = app.state.send_service.outbox.get(account, req)
    assert row["wire"] == FakeTransport.calls[0].wire
    mime = BytesParser(policy=policy.default).parsebytes(row["wire"])
    assert mime["In-Reply-To"] is None and mime["References"] is None
    assert app.state.drafts.get(account, draft)["completed"] == 1


def test_mutation_cas_lost_save_ack_and_exact_text(sending_api):
    client, app, account, _, _ = sending_api
    mutation = str(uuid4())
    draft, first = save(client, account, mutation=mutation)
    assert first.json()["content"]["body"] == "Точный текст\n"
    _, replay = save(client, account, draft, mutation=mutation)
    assert replay.json()["revision"] == 1
    _, changed = save(client, account, draft, mutation=mutation, data=content(body="changed"))
    assert changed.status_code == 409
    _, second = save(client, account, draft, 1, content(body="Новая версия"))
    assert second.json()["revision"] == 2
    _, late = save(client, account, draft, 1)
    assert late.status_code == 409
    assert app.state.drafts.get(account, draft)["content"]["body"] == "Новая версия"


@pytest.mark.parametrize("status", ["failed", "uncertain"])
def test_failure_draft_survives_restart_and_retry_rules(sending_api, status):
    client, app, account, _, _ = sending_api
    FakeTransport.failure = SendError("synthetic", "smtp_network_failed", status=status)
    draft, _ = save(client, account)
    request = str(uuid4())
    assert submit(client, account, draft, request=request).json()["send"]["status"] == status
    store = app.state.store
    restarted = create_app(
        store=Store(store.path),
        secret_store=FakeSecrets(),
        token="test",
        sending_enabled=True,
        transport_factory=FakeTransport,
    )
    other = TestClient(restarted, "http://127.0.0.1:8765", {"Authorization": "Bearer test"})
    got = other.get(f"/api/accounts/{account}/drafts/{draft}").json()
    assert got["content"] == content()
    assert got["active_request"] == request
    restarted.state.secrets.put(account, "synthetic-password")
    FakeTransport.failure = None
    again = submit(other, account, draft, retry=request)
    if status == "failed":
        assert again.json()["send"]["status"] == "accepted"
        assert len(FakeTransport.calls) == 2
    else:
        assert again.status_code == 409
        assert len(FakeTransport.calls) == 1
        assert save(other, account, draft, 1)[1].status_code == 409


def test_atomic_link_rollback_prevents_submission(sending_api, monkeypatch):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    app.state.store.db.execute("""CREATE TRIGGER fail_draft_link BEFORE INSERT ON draft_submissions
        BEGIN SELECT RAISE(ABORT, 'synthetic'); END""")
    response = submit(client, account, draft)
    assert response.status_code == 503
    assert not FakeTransport.calls
    assert app.state.store.db.execute("SELECT count(*) FROM outgoing").fetchone()[0] == 0
    assert app.state.drafts.get(account, draft)["active_request"] is None
    assert app.state.drafts.get(account, draft)["content"] == content()


def test_crash_after_reserve_no_blind_resend(sending_api, monkeypatch):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    request = str(uuid4())
    monkeypatch.setattr(
        app.state.send_service.outbox,
        "finish",
        lambda *args: (_ for _ in ()).throw(RuntimeError("synthetic")),
    )
    assert submit(client, account, draft, request=request).status_code == 503
    assert len(FakeTransport.calls) == 1
    restarted = create_app(
        store=Store(app.state.store.path),
        secret_store=FakeSecrets(),
        token="test",
        sending_enabled=True,
        transport_factory=FakeTransport,
    )
    row = restarted.state.drafts.get(account, draft)
    assert row["send"]["status"] == "uncertain"
    assert row["content"] == content()
    assert restarted.state.drafts.send(account, draft, 1, request)["status"] == "uncertain"
    assert len(FakeTransport.calls) == 1


def test_accepted_sent_failed_not_a_resendable_draft(sending_api):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    request = str(uuid4())
    submit(client, account, draft, request=request)
    assert save(client, account, draft, 1)[1].status_code == 409
    assert submit(client, account, draft, retry=request).status_code == 409
    assert len(FakeTransport.calls) == 1


def test_existing_contact_no_duplicate_and_exact_reply(sending_api):
    client, app, account, chat, messages = sending_api
    recipient = app.state.store.projections(account)[0][0]["participants"][0]
    parent = messages[0]
    detail = client.get(f"/api/accounts/{account}/chats/{chat}").json()
    target = next(m for m in detail["messages"] if m["message_id"] == parent.message_id)
    draft, _ = save(
        client,
        account,
        data=content(
            recipient_text=recipient,
            chat_id=chat,
            mode="reply",
            compose_thread_id=target["thread_id"],
            reply_message_id=target["id"],
        ),
    )
    result = submit(client, account, draft)
    assert result.json()["send"]["status"] == "accepted"
    mime = BytesParser(policy=policy.default).parsebytes(FakeTransport.calls[0].wire)
    assert mime["In-Reply-To"] == parent.message_id
    assert str(mime["References"]).endswith(parent.message_id)
    assert str(mime["Subject"]) == parent.subject
    assert result.json()["send"]["chat_id"] == chat


@pytest.mark.parametrize(
    "data",
    [
        content(recipient_text="bad\r\nBcc: other@example.test"),
        content(body=" "),
        content(subject="bad\r\nheader"),
    ],
)
def test_invalid_send_keeps_durable_content(sending_api, data):
    client, app, account, _, _ = sending_api
    draft, saved = save(client, account, data=data)
    assert saved.status_code == 200
    assert submit(client, account, draft).status_code == 422
    assert not FakeTransport.calls
    assert app.state.drafts.get(account, draft)["content"] == data


def test_one_active_existing_chat_draft(sending_api):
    client, app, account, chat, _ = sending_api
    recipient = app.state.store.projections(account)[0][0]["participants"][0]
    data = content(recipient_text=recipient, chat_id=chat)
    save(client, account, data=data)
    _, second = save(client, account, data=data)
    assert second.status_code == 409


def test_account_isolation_and_diagnostics_redaction(sending_api):
    client, app, account, _, _ = sending_api
    other = app.state.store.add_account("other@example.test", "mailru")["id"]
    draft, _ = save(client, account)
    assert client.get(f"/api/accounts/{other}/drafts/{draft}").status_code == 404
    assert client.get(f"/api/accounts/{other}/drafts").json()["drafts"] == []
    req = str(uuid4())
    submit(client, account, draft, request=req)
    export = client.get(f"/api/accounts/{account}/sends/{req}/diagnostics").json()
    raw = json.dumps(export, ensure_ascii=False)
    for private in [
        content()["body"],
        content()["recipient_text"],
        "synthetic-password",
        "<",
        "wire",
        "payload",
    ]:
        assert private not in raw
    assert client.get(f"/api/accounts/{other}/sends/{req}/diagnostics").status_code == 404


def test_legacy_fingerprint_unchanged_and_additive_schema(sending_api):
    client, app, account, chat, _ = sending_api
    old = {"request_id": str(uuid4()), "chat_id": chat, "mode": "new", "subject": "Legacy", "body": "old"}
    client.post(f"/api/accounts/{account}/send", json=old)
    before = app.state.send_service.outbox.get(account, old["request_id"])
    draft, _ = save(client, account)
    Store(app.state.store.path).db.close()
    assert before["intent_hash"] == fingerprint(old)
    assert client.post(f"/api/accounts/{account}/send", json=old).json()["send"]["status"] == "accepted"
    assert len(FakeTransport.calls) == 1
    assert app.state.drafts.get(account, draft)["revision"] == 1


def test_two_tabs_concurrent_cas(sending_api):
    _, app, account, _, _ = sending_api
    drafts = app.state.drafts
    draft = str(uuid4())
    drafts.save(account, draft, 0, str(uuid4()), content())

    def update(text):
        try:
            return drafts.save(account, draft, 1, str(uuid4()), content(body=text))["revision"]
        except DraftError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(update, ["A", "B"]))
    assert sorted(map(str, outcomes)) == ["2", "conflict"]


def test_no_edits_or_second_request_during_smtp_and_double_submit(sending_api):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    req = str(uuid4())
    checks = []

    def during(prepared):
        try:
            app.state.drafts.save(account, draft, 1, str(uuid4()), content(body="late edit"))
        except DraftError:
            checks.append("blocked")
        checks.append(app.state.drafts.send(account, draft, 1, req)["status"])

    FakeTransport.callback = during
    assert submit(client, account, draft, request=req).json()["send"]["status"] == "accepted"
    assert checks == ["blocked", "in_flight"]
    assert len(FakeTransport.calls) == 1


def test_original_mime_preserved_when_sent_fails(sending_api):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    req = str(uuid4())
    submit(client, account, draft, request=req)
    outbox = app.state.send_service.outbox
    row = outbox.get(account, req)
    original = row["wire"]
    outbox.sent_state.ensure(row)
    outbox.sent_state.mark(account, req, "failed", "sent_search_failed")
    got = app.state.drafts.get(account, draft)
    assert got["send"]["status"] == "accepted"
    assert got["send"]["sent_persistence"] == "failed"
    assert got["completed"] == 1
    assert submit(client, account, draft, retry=req).status_code == 409
    assert original == outbox.get(account, req)["wire"] == FakeTransport.calls[0].wire


def test_interrupted_before_smtp_keeps_link_and_recovers(sending_api, monkeypatch):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    req = str(uuid4())
    real_reserve = app.state.send_service.outbox.reserve

    def crash(*args, **kwargs):
        real_reserve(*args, **kwargs)
        raise RuntimeError("simulated process stop before transport")

    monkeypatch.setattr(app.state.send_service.outbox, "reserve", crash)
    assert submit(client, account, draft, request=req).status_code == 503
    assert not FakeTransport.calls
    assert app.state.drafts.get(account, draft)["active_request"] == req
    restarted = create_app(store=Store(app.state.store.path), secret_store=FakeSecrets(), token="fake")
    assert restarted.state.drafts.get(account, draft)["send"]["status"] == "uncertain"


def test_database_additive_migration_keeps_legacy_rows(tmp_path):
    import sqlite3

    from backend.send_service import SendService
    from backend.drafts import DraftStore

    path = tmp_path / "old.db"
    store = Store(path)
    account = store.add_account("migration@example.test")["id"]
    sender = SendService(store, FakeSecrets())
    store.db.execute("INSERT INTO chat_settings VALUES(?,?,?)", (account, "stable-chat", "stable-thread"))
    store.db.commit()
    before = [tuple(row) for row in store.db.execute("SELECT * FROM accounts")]
    DraftStore(store, sender)
    assert before == [tuple(row) for row in store.db.execute("SELECT * FROM accounts")]
    assert store.active_thread(account, "stable-chat") == "stable-thread"
    assert store.db.execute("PRAGMA foreign_key_check").fetchall() == []
    store.db.close()
    old_reader = sqlite3.connect(path)
    assert old_reader.execute("SELECT active_thread FROM chat_settings").fetchone()[0] == "stable-thread"
    old_reader.close()


def test_new_and_existing_endpoint_same_recipient_share_chat(sending_api):
    client, app, account, chat, _ = sending_api
    recipient = app.state.store.projections(account)[0][0]["participants"][0]
    draft, _ = save(client, account, data=content(recipient_text=recipient))
    assert submit(client, account, draft).json()["send"]["chat_id"] == chat
    chats, _ = app.state.store.projections(account)
    assert len([c for c in chats if c["id"] == chat]) == 1


def test_disabled_smtp_and_foreign_link_never_submit(sending_api):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    app.state.sending_enabled = False
    assert submit(client, account, draft).status_code == 403
    assert not FakeTransport.calls
    app.state.sending_enabled = True
    req = str(uuid4())
    submit(client, account, draft, request=req)
    other, _ = save(client, account)
    assert submit(client, account, other, request=req).status_code == 409
    app.state.sending_enabled = False
    assert submit(client, account, draft, request=req).json()["send"]["status"] == "accepted"
    assert len(FakeTransport.calls) == 1


def test_draft_mutations_do_not_invoke_mail_or_rebuild_projections(sending_api, monkeypatch):
    _, app, account, _, _ = sending_api

    def forbidden(*args):
        pytest.fail("draft edit must not rebuild mail/chat projections")

    monkeypatch.setattr(app.state.store, "projections", forbidden)
    draft = str(uuid4())
    for rev in range(10):
        app.state.drafts.save(account, draft, rev, str(uuid4()), content(body=str(rev)))
    app.state.drafts.get(account, draft)
    app.state.drafts.listing(account)
    assert not FakeTransport.calls
    assert app.state.store.db.execute("SELECT count(*) FROM draft_versions").fetchone()[0] == 1


def test_existing_chat_autosave_uses_frozen_destination_not_all_chats(sending_api, monkeypatch):
    client, app, account, chat, _ = sending_api
    recipient = app.state.store.projections(account)[0][0]["participants"][0]
    draft, _ = save(client, account, data=content(chat_id=chat, recipient_text=recipient))

    def forbidden(*args):
        pytest.fail("autosave cannot reproject all cached mail")

    monkeypatch.setattr(app.state.store, "projections", forbidden)
    for revision in range(1, 6):
        app.state.drafts.save(
            account,
            draft,
            revision,
            str(uuid4()),
            content(chat_id=chat, recipient_text=recipient, body=str(revision)),
        )
    with pytest.raises(DraftError):
        app.state.drafts.save(
            account, draft, 6, str(uuid4()), content(chat_id=chat, recipient_text="changed@example.test")
        )


def test_send_stale_revision_does_not_submit_other_tabs_text(sending_api):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    save(client, account, draft, 1, content(body="Other tab content"))
    response = submit(client, account, draft, revision=1)
    assert response.status_code == 409
    assert not FakeTransport.calls
    assert app.state.drafts.get(account, draft)["content"]["body"] == "Other tab content"


def test_confirmed_failure_full_draft_survives_edit_stale_autosave_restart_and_retry(sending_api):
    client, app, account, _, _ = sending_api
    original = content(subject="Полная тема", body="Не потерять текст\nВторая строка")
    draft, response = save(client, account, data=original)
    assert response.json()["content"] == original
    request = str(uuid4())
    FakeTransport.failure = SendError("synthetic", "smtp_auth_failed", status="failed")
    assert submit(client, account, draft, request=request).json()["send"]["status"] == "failed"
    failed = app.state.drafts.get(account, draft)
    assert failed["content"] == original and failed["completed"] == 0
    assert failed["active_request"] == request
    edited = {**original, "body": original["body"] + "\nЯвное изменение после ошибки"}
    assert save(client, account, draft, 1, edited)[1].json()["revision"] == 2
    # A delayed empty autosave from another tab must neither overwrite the
    # current version nor detach the failed operation.
    assert save(client, account, draft, 1, {**original, "body": ""})[1].status_code == 409
    store = Store(app.state.store.path)
    restarted = create_app(
        store=store,
        secret_store=FakeSecrets(),
        token="synthetic",
        sending_enabled=True,
        transport_factory=FakeTransport,
    )
    restored = restarted.state.drafts.get(account, draft)
    assert restored["content"] == edited and restored["revision"] == 2
    assert restored["send"]["status"] == "failed" and not restored["completed"]
    restarted.state.secrets.put(account, "synthetic-password")
    FakeTransport.failure = None
    other = TestClient(restarted, "http://127.0.0.1:8765", {"Authorization": "Bearer synthetic"})
    retry = str(uuid4())
    result = submit(other, account, draft, revision=2, request=retry, retry=request)
    assert result.json()["send"]["status"] == "accepted"
    assert len(FakeTransport.calls) == 2
    assert (
        store.db.execute(
            "SELECT revision FROM draft_submissions WHERE account_id=? AND request_id=?", (account, retry)
        ).fetchone()[0]
        == 2
    )
    final = restarted.state.drafts.get(account, draft)
    assert final["content"] == edited and final["completed"] == 1
    assert save(other, account, draft, 2, {**original, "body": ""})[1].status_code == 409
    store.db.close()
