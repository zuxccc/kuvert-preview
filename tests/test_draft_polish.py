"""Draft deletion safety and subjectless messages; temporary DB/fake SMTP only."""

from uuid import uuid4

import pytest

from backend.app import create_app
from backend.drafts import DraftError
from backend.sending import SendError
from backend.storage import Store
from test_backend import FakeSecrets
from test_drafts import content, save, submit
from test_sending import FakeTransport, sending_api as sending_api


def test_delete_releases_context_but_tombstone_blocks_old_autosave(sending_api):
    client, app, account, chat, _ = sending_api
    store = app.state.store
    recipient = store.projections(account)[0][0]["participants"][0]
    data = content(chat_id=chat, recipient_text=recipient)
    draft, _ = save(client, account, data=data)
    result = client.request("DELETE", f"/api/accounts/{account}/drafts/{draft}?expected_revision=1")
    assert result.status_code == 200
    assert client.get(f"/api/accounts/{account}/drafts/{draft}").status_code == 410
    assert save(client, account, draft, revision=0, data=data)[1].status_code == 410
    assert save(client, account, draft, revision=1, data=data)[1].status_code == 410
    replacement, result = save(client, account, data=data)
    assert replacement != draft and result.status_code == 200
    assert (
        client.request("DELETE", f"/api/accounts/{account}/drafts/{draft}?expected_revision=1").status_code
        == 200
    )
    assert app.state.drafts.get(account, replacement)["content"] == data
    assert not FakeTransport.calls


def test_unsaved_id_tombstone_survives_restart(sending_api):
    _, app, account, _, _ = sending_api
    draft = str(uuid4())
    app.state.drafts.discard(account, draft, 0)
    reopened = Store(app.state.store.path)
    restarted = create_app(store=reopened, secret_store=FakeSecrets())
    with pytest.raises(DraftError, match="draft_deleted"):
        restarted.state.drafts.save(account, draft, 0, str(uuid4()), content())
    reopened.db.close()


def test_bulk_cas_atomic_and_idempotent_no_other_account_or_journal_change(sending_api):
    _, app, account, _, _ = sending_api
    drafts = app.state.drafts
    ids = [str(uuid4()), str(uuid4())]
    for draft in ids:
        drafts.save(account, draft, 0, str(uuid4()), content())
    other = app.state.store.add_account("other@example.test", "mailru")["id"]
    foreign = str(uuid4())
    drafts.save(other, foreign, 0, str(uuid4()), content())
    items = [{"draft_id": draft, "expected_revision": 1} for draft in ids]
    operation = str(uuid4())
    drafts.save(account, ids[1], 1, str(uuid4()), content(body="Other tab"))
    with pytest.raises(DraftError, match="draft_revision_conflict"):
        drafts.discard_many(account, operation, items)
    assert drafts.get(account, ids[0])["content"] == content()
    assert app.state.store.db.execute("SELECT count(*) FROM draft_tombstones").fetchone()[0] == 0
    items[1]["expected_revision"] = 2
    result = drafts.discard_many(account, operation, items)
    assert drafts.discard_many(account, operation, items) == result
    assert drafts.get(other, foreign)["content"] == content()
    assert drafts.listing(account)["drafts"] == []
    assert app.state.store.db.execute("SELECT count(*) FROM outgoing").fetchone()[0] == 0
    assert app.state.store.db.execute("SELECT count(*) FROM sent_persistence").fetchone()[0] == 0
    with pytest.raises(DraftError, match="request_conflict"):
        drafts.discard_many(account, operation, items[:1])


@pytest.mark.parametrize("outcome", ["failed", "uncertain", "accepted", "in_flight"])
def test_delete_permissions_for_submitted_drafts(sending_api, outcome):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    request = str(uuid4())
    if outcome in {"failed", "uncertain"}:
        FakeTransport.failure = SendError("synthetic", "synthetic", status=outcome)
    submit(client, account, draft, request=request)
    if outcome == "in_flight":
        app.state.store.db.execute("UPDATE outgoing SET status='in_flight' WHERE request_id=?", (request,))
        app.state.store.db.execute("UPDATE drafts SET completed=0 WHERE draft_id=?", (draft,))
        app.state.store.db.commit()
    before = app.state.send_service.outbox.get(account, request)
    preview = app.state.drafts.deletion_preview(account)["items"]
    response = client.request("DELETE", f"/api/accounts/{account}/drafts/{draft}?expected_revision=1")
    if outcome == "failed":
        assert any(item["draft_id"] == draft for item in preview)
        assert response.status_code == 200
        assert (
            app.state.store.db.execute(
                "SELECT count(*) FROM draft_submissions WHERE request_id=?", (request,)
            ).fetchone()[0]
            == 1
        )
        assert (
            app.state.store.db.execute(
                "SELECT count(*) FROM draft_versions WHERE draft_id=?", (draft,)
            ).fetchone()[0]
            == 1
        )
    else:
        assert not any(item["draft_id"] == draft for item in preview)
        assert response.status_code == 409
    assert app.state.send_service.outbox.get(account, request) == before
    assert len(FakeTransport.calls) == 1


def test_delete_stale_revision_retains_text(sending_api):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    save(client, account, draft, 1, content(body="Latest text"))
    assert (
        client.request("DELETE", f"/api/accounts/{account}/drafts/{draft}?expected_revision=1").status_code
        == 409
    )
    assert app.state.drafts.get(account, draft)["content"]["body"] == "Latest text"


@pytest.mark.parametrize("existing", [False, True])
def test_subjectless_new_topic_headers_and_existing_fingerprints(sending_api, existing):
    from email import policy
    from email.parser import BytesParser

    client, app, account, chat, _ = sending_api
    recipient = app.state.store.projections(account)[0][0]["participants"][0]
    draft, _ = save(
        client,
        account,
        data=content(subject="", **({"chat_id": chat, "recipient_text": recipient} if existing else {})),
    )
    request = str(uuid4())
    assert submit(client, account, draft, request=request).json()["send"]["status"] == "accepted"
    mime = BytesParser(policy=policy.default).parsebytes(FakeTransport.calls[0].wire)
    assert str(mime["Subject"]) == ""
    assert mime["In-Reply-To"] is None and mime["References"] is None
    oldrow = app.state.send_service.outbox.get(account, request)
    assert submit(client, account, draft, request=request).json()["send"]["status"] == "accepted"
    assert app.state.send_service.outbox.get(account, request) == oldrow
    assert len(FakeTransport.calls) == 1


@pytest.mark.parametrize("subject_field", [{}, {"subject": ""}])
def test_legacy_api_accepts_subjectless_new_topic_without_changing_intent_hash(sending_api, subject_field):
    from backend.outbox import fingerprint

    client, app, account, chat, _ = sending_api
    intent = {"request_id": str(uuid4()), "chat_id": chat, "mode": "new", "body": "Без темы", **subject_field}
    response = client.post(f"/api/accounts/{account}/send", json=intent)
    assert response.json()["send"]["status"] == "accepted"
    row = app.state.send_service.outbox.get(account, intent["request_id"])
    assert row["intent_hash"] == fingerprint(intent)
    assert client.post(f"/api/accounts/{account}/send", json=intent).json()["send"]["status"] == "accepted"
    assert len(FakeTransport.calls) == 1


def test_bulk_api_result_is_durable_and_account_scoped(sending_api):
    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    preview = client.get(f"/api/accounts/{account}/draft-deletion-preview").json()
    assert preview["items"] == [{"draft_id": draft, "expected_revision": 1}]
    operation = str(uuid4())
    response = client.post(
        f"/api/accounts/{account}/draft-deletions", json={"operation_id": operation, **preview}
    )
    assert response.status_code == 200
    assert client.get(f"/api/accounts/{account}/draft-deletions/{operation}").json() == response.json()
    assert (
        client.post(
            f"/api/accounts/{account}/draft-deletions", json={"operation_id": operation, **preview}
        ).json()
        == response.json()
    )
    other = app.state.store.add_account("other@example.test", "mailru")["id"]
    assert client.get(f"/api/accounts/{other}/draft-deletions/{operation}").status_code == 404


def test_upgrade_from_prior_draft_schema_on_synthetic_copy(sending_api, tmp_path):
    import sqlite3

    client, app, account, _, _ = sending_api
    draft, _ = save(client, account)
    original = app.state.drafts.get(account, draft)
    path = tmp_path / "prior-draft-copy.db"
    copy = sqlite3.connect(path)
    app.state.store.db.backup(copy)
    copy.execute("DROP TABLE draft_tombstones")
    copy.execute("DROP TABLE draft_delete_operations")
    copy.commit()
    copy.close()
    store = Store(path)
    restored = create_app(store=store, secret_store=FakeSecrets())
    assert restored.state.drafts.get(account, draft) == original
    assert store.db.execute("PRAGMA foreign_key_check").fetchall() == []
    restored.state.drafts.discard(account, draft, 1)
    with pytest.raises(DraftError, match="draft_deleted"):
        restored.state.drafts.save(account, draft, 0, str(uuid4()), content())
    store.db.close()


def test_subjectless_existing_chat_still_requires_explicit_topic_choice(sending_api):
    client, app, account, chat, _ = sending_api
    recipient = app.state.store.projections(account)[0][0]["participants"][0]
    data = content(chat_id=chat, recipient_text=recipient, subject="", topic_chosen=False)
    draft, response = save(client, account, data=data)
    assert response.status_code == 200
    assert submit(client, account, draft).status_code == 422
    assert not FakeTransport.calls
    save(client, account, draft, 1, {**data, "topic_chosen": True})
    assert submit(client, account, draft, revision=2).json()["send"]["status"] == "accepted"
    assert len(FakeTransport.calls) == 1
