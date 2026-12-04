"""N1.2 synthetic tenants + unchanged M1. No real mail credentials/network."""

from pathlib import Path
from uuid import uuid4

import pytest

pytest.importorskip("authlib")
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.auth.control import ControlStore, PrincipalContext
from backend.auth.oidc import WebConfig
from backend.mail_access.runtime import MailRuntime
from backend.mail_access.synthetic import SyntheticTransports
from backend.web_app import SESSION_COOKIE, create_web_app
from backend.sending import SendError
from test_web_identity import claims, FakeOIDC, ORIGIN


class Actor:
    def __init__(self, db, web, name):
        self.db, self.web = db, web
        self.raw = db.issue(claims(name), {"access_token": "synthetic-idp-access", "expires_in": 300}, 300)
        row = db.lookup(self.raw)
        self.p = PrincipalContext(
            row["user_id"], row["id"], row["device_id"], row["auth_time"], "mfa", "active"
        )
        self.csrf = db.unseal(row["sealed"])["csrf"]

    def call(self, method, path, data=None):
        headers = {"Cookie": SESSION_COOKIE + "=" + self.raw, "Origin": ORIGIN, "X-CSRF-Token": self.csrf}
        return self.web.request(method, path, json=data, headers=headers)

    def account(self):
        result = self.call(
            "POST",
            "/mail/accounts",
            {
                "provider": "yandex",
                "email": "owner@example.test",
                "password": "synthetic-mail-secret-" + self.p.user_id,
            },
        )
        assert result.status_code == 201, result.text
        return result.json()["id"]

    def grant(self, account, purpose, enabled=True):
        values = self.call("GET", f"/mail/accounts/{account}/permissions").json()["permissions"]
        epoch = next(g["epoch"] for g in values if g["purpose"] == purpose)
        result = self.call(
            "PUT",
            f"/mail/accounts/{account}/permissions/{purpose}",
            {"enabled": enabled, "expected_epoch": epoch},
        )
        assert result.status_code == 200, result.text


@pytest.fixture
def env(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Real mail transport forbidden")

    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", forbidden)
    monkeypatch.setattr("backend.sending.smtplib.SMTP_SSL", forbidden)
    control = ControlStore(tmp_path / "control" / "identity.sqlite3", Fernet.generate_key())
    transports = SyntheticTransports()
    runtime = MailRuntime(control, tmp_path / "workspaces", transports=transports)
    runtime.start = lambda: None  # deterministic single-step worker tests, not a fake worker implementation
    config = WebConfig(ORIGIN, claims()["iss"], "web", "synthetic-client-secret")
    app = create_web_app(config, control, FakeOIDC(), mail_runtime=runtime)
    with TestClient(app, base_url=ORIGIN) as web:
        a, b = Actor(control, web, "a"), Actor(control, web, "b")
        yield control, runtime, transports, a, b
    control.close()


def prepared(env):
    c, r, t, a, b = env
    aa, bb = a.account(), b.account()
    a.grant(aa, "interactive_read")
    b.grant(bb, "interactive_read")
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 200
    assert b.call("POST", f"/mail/accounts/{bb}/sync", {}).status_code == 200
    return aa, bb


def draft(actor, account, body="Private synthetic text"):
    did = str(uuid4())
    data = {
        "expected_revision": 0,
        "mutation_id": str(uuid4()),
        "content": {
            "recipient_text": "person@example.test",
            "subject": "New",
            "body": body,
            "mode": "new",
            "chat_id": None,
            "compose_thread_id": None,
            "reply_message_id": None,
            "selection_revision": None,
        },
    }
    response = actor.call("PUT", f"/mail/accounts/{account}/drafts/{did}", data)
    assert response.status_code == 200, response.text
    return did


def test_same_mailbox_separate_workspaces_and_message_history(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    assert aa != bb
    assert [x["id"] for x in a.call("GET", "/mail/accounts?user_id=" + b.p.user_id).json()["accounts"]] == [
        aa
    ]
    assert [x["id"] for x in b.call("GET", "/mail/accounts").json()["accounts"]] == [bb]
    a_workspace = r.policy.owned(a.p, aa)["workspace_id"]
    b_workspace = r.policy.owned(b.p, bb)["workspace_id"]
    assert a_workspace != b_workspace
    assert r.open(a_workspace).store.path != r.open(b_workspace).store.path
    assert "user_id" not in [
        x["name"] for x in r.open(a_workspace).store.db.execute("PRAGMA table_info(messages)")
    ]
    chat = a.call("GET", f"/mail/accounts/{aa}/chats").json()["chats"][0]["id"]
    assert a.call("GET", f"/mail/accounts/{aa}/chats/{chat}").status_code == 200
    assert a.call("GET", f"/mail/accounts/{bb}/chats/{chat}").status_code == 404


@pytest.mark.parametrize(
    "method,tail,data",
    [
        ("GET", "folders", None),
        ("POST", "sync", {}),
        ("GET", "chats", None),
        ("GET", "chats/guessed", None),
        ("GET", "drafts", None),
        ("GET", "drafts/00000000-0000-0000-0000-000000000001", None),
        ("DELETE", "drafts/00000000-0000-0000-0000-000000000001", {}),
        ("PUT", "drafts/00000000-0000-0000-0000-000000000001", {}),
        ("POST", "drafts/00000000-0000-0000-0000-000000000001/send", {}),
        ("POST", "send", {}),
        ("GET", "sends/00000000-0000-0000-0000-000000000001", None),
        ("POST", "sends/00000000-0000-0000-0000-000000000001/sent", {"action": "persist"}),
        ("GET", "sends/00000000-0000-0000-0000-000000000001/diagnostics", None),
        ("PUT", "chats/guessed/active-thread", {}),
        ("GET", "permissions", None),
        ("PUT", "permissions/mail_send", {"enabled": True, "expected_epoch": 0}),
        ("DELETE", "credentials", None),
        ("PUT", "credentials", {"password": "never-store-this"}),
        ("POST", "jobs/sync", {}),
        ("GET", "jobs/guessed", None),
        ("GET", "draft-deletion-preview", None),
        ("POST", "draft-deletions", {}),
        ("GET", "draft-deletions/guessed", None),
    ],
)
def test_foreign_resource_rejected_before_workspace_or_secrets(env, monkeypatch, method, tail, data):
    c, r, t, a, b = env
    bb = b.account()
    calls = []
    monkeypatch.setattr(r, "open", lambda *args: calls.append("workspace"))
    monkeypatch.setattr(r.policy, "secret", lambda *args: calls.append("secret"))
    response = a.call(method, f"/mail/accounts/{bb}/{tail}", data)
    assert response.status_code == 404, response.text
    assert not calls


def test_draft_ids_revisions_deletion_are_account_scoped(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    did = draft(b, bb, "B-only prepared text")
    assert a.call("GET", f"/mail/accounts/{aa}/drafts/{did}").status_code == 404
    missing = a.call("DELETE", f"/mail/accounts/{aa}/drafts/{uuid4()}?expected_revision=1")
    attempted = a.call("DELETE", f"/mail/accounts/{aa}/drafts/{did}?expected_revision=1")
    assert attempted.status_code == missing.status_code == 409
    assert attempted.json() == missing.json()  # unchanged M1 CAS semantics reveal no foreign existence
    assert (
        b.call("GET", f"/mail/accounts/{bb}/drafts/{did}").json()["content"]["body"] == "B-only prepared text"
    )
    assert "B-only prepared text" not in a.call("GET", f"/mail/accounts/{aa}/drafts").text


def test_grants_default_disabled_cas_epochs_and_unsupported_features_are_only_flags(env):
    c, r, t, a, b = env
    aa = a.account()
    values = a.call("GET", f"/mail/accounts/{aa}/permissions").json()["permissions"]
    assert len(values) == 7 and all(not p["enabled"] and p["epoch"] == 0 for p in values)
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 403
    a.grant(aa, "interactive_read")
    assert (
        a.call(
            "PUT",
            f"/mail/accounts/{aa}/permissions/interactive_read",
            {"enabled": False, "expected_epoch": 0},
        ).status_code
        == 409
    )
    old = r.policy.lease(a.p, aa, ["interactive_read"])
    a.grant(aa, "interactive_read", False)
    a.grant(aa, "interactive_read", True)
    from backend.auth.oidc import AuthFailure

    with pytest.raises(AuthFailure):
        with r.policy.guard(old):
            pass
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 200
    assert a.call("POST", f"/mail/accounts/{aa}/push", {}).status_code == 404


def test_vault_no_api_plaintext_and_cut_paste_cipher_fails_closed(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    assert "synthetic-mail-secret" not in a.call("GET", "/mail/accounts").text
    assert a.call("GET", f"/mail/accounts/{aa}/credentials").status_code == 404
    assert b"synthetic-mail-secret" not in Path(c.path).read_bytes()
    with c.lock, c.db:
        foreign = c.db.execute(
            "SELECT sealed FROM mail_credentials WHERE user_id=?", (b.p.user_id,)
        ).fetchone()[0]
        c.db.execute("UPDATE mail_credentials SET sealed=? WHERE user_id=?", (foreign, a.p.user_id))
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code >= 400
    with c.lock, c.db:
        c.db.execute("UPDATE mail_credentials SET sealed='corrupt' WHERE user_id=?", (a.p.user_id,))
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code >= 400
    assert a.call("DELETE", f"/mail/accounts/{aa}/credentials").status_code == 200
    assert not c.db.execute("SELECT 1 FROM mail_credentials WHERE user_id=?", (a.p.user_id,)).fetchone()


def test_mid_fetch_revoke_cannot_apply_snapshot_or_late_response(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    slot = r.open(r.policy.owned(a.p, aa)["workspace_id"])
    before = slot.store.account(aa)["last_sync"]
    t.before_fetch = lambda: a.grant(aa, "interactive_read", False)
    result = a.call("POST", f"/mail/accounts/{aa}/sync", {})
    assert result.status_code == 403
    assert slot.store.account(aa)["last_sync"] == before
    t.before_fetch = None
    a.grant(aa, "interactive_read", True)
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 200


def test_session_revoke_inflight_drops_data_without_deleting_cache(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    slot = r.open(r.policy.owned(a.p, aa)["workspace_id"])
    count = slot.store.db.execute("SELECT count(*) FROM messages").fetchone()[0]
    t.before_fetch = lambda: c.revoke(a.p.session_id)
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 401
    assert slot.store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == count
    assert a.call("GET", "/mail/accounts").status_code == 401


def test_accepted_smtp_after_revoke_is_recorded_not_resent(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "mail_send")
    did = draft(a, aa)
    rid = str(uuid4())
    t.during_send = lambda prepared: a.grant(aa, "mail_send", False)
    result = a.call(
        "POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid}
    )
    assert result.status_code == 403
    state = a.call("GET", f"/mail/accounts/{aa}/sends/{rid}").json()["send"]
    assert state["status"] == "accepted" and t.sent_calls == 1
    a.grant(aa, "mail_send", True)
    t.during_send = None
    again = a.call(
        "POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid}
    )
    assert again.json()["send"]["status"] == "accepted" and t.sent_calls == 1


def test_unknown_send_is_never_replayed(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "mail_send")
    did = draft(a, aa)
    rid = str(uuid4())

    def unknown(prepared):
        raise SendError("Synthetic unknown", "smtp_result_unknown", "uncertain")

    t.during_send = unknown
    a.call("POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid})
    a.call("POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid})
    assert t.sent_calls == 1
    assert a.call("GET", f"/mail/accounts/{aa}/sends/{rid}").json()["send"]["status"] == "uncertain"


def test_existing_sent_worker_uses_owned_authority_and_preserves_wire(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "mail_send")
    a.grant(aa, "sent_persistence")
    did = draft(a, aa)
    rid = str(uuid4())
    assert (
        a.call(
            "POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid}
        ).status_code
        == 202
    )
    slot = r.open(r.policy.owned(a.p, aa)["workspace_id"])
    wire = bytes(slot.app.state.send_service.outbox.get(aa, rid)["wire"])
    r.run_jobs_once()
    assert a.call("GET", f"/mail/accounts/{aa}/sends/{rid}").json()["send"]["sent_persistence"] == "persisted"
    assert t.sent_wires[(a.p.user_id, aa)] == [wire] and t.append_calls == 1
    r.run_jobs_once()
    assert t.sent_calls == 1 and t.append_calls == 1
    assert a.call("GET", f"/mail/accounts/{bb}/sends/{rid}").status_code == 404


def test_revoked_sent_job_cannot_read_credentials_or_append(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "mail_send")
    a.grant(aa, "sent_persistence")
    did = draft(a, aa)
    rid = str(uuid4())
    a.call("POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid})
    a.grant(aa, "sent_persistence", False)
    r.run_jobs_once()
    assert t.append_calls == 0 and t.sent_calls == 1
    a.grant(aa, "sent_persistence", True)
    r.run_jobs_once()
    assert t.append_calls == 0  # renewal does not revive stale authority
    response = a.call("POST", f"/mail/accounts/{aa}/sends/{rid}/sent", {"action": "persist"})
    assert response.status_code == 200, response.text
    assert t.append_calls == 1 and t.sent_calls == 1


def test_read_jobs_recheck_revoke_and_disconnect(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "background_detection")
    job = a.call("POST", f"/mail/accounts/{aa}/jobs/sync", {}).json()["job_id"]
    old = t.read_calls
    a.grant(aa, "background_detection", False)
    r.run_jobs_once()
    assert t.read_calls == old
    assert a.call("GET", f"/mail/accounts/{aa}/jobs/{job}").json()["state"] == "blocked"
    assert b.call("GET", f"/mail/accounts/{aa}/jobs/{job}").status_code == 404
    a.grant(aa, "background_detection", True)
    job = a.call("POST", f"/mail/accounts/{aa}/jobs/sync", {}).json()["job_id"]
    r.run_jobs_once()
    assert a.call("GET", f"/mail/accounts/{aa}/jobs/{job}").json()["state"] == "done"
    assert a.call("DELETE", f"/mail/accounts/{aa}").status_code == 200
    assert a.call("GET", f"/mail/accounts/{aa}/chats").status_code == 403


def test_single_process_ownership_lock_and_restart_preserves_ids(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    with pytest.raises(RuntimeError):
        MailRuntime(c, r.root, transports=t)
    workspace = r.policy.owned(a.p, aa)["workspace_id"]
    old = r.open(workspace).store.path
    r.close()
    again = MailRuntime(c, r.root, transports=t, online_authorize=r.online_authorize)
    assert again.policy.workspace(a.p) == workspace and again.open(workspace).store.path == old
    assert again.open(workspace).store.account(aa)["id"] == aa
    again.close()
    r.close = lambda: None  # fixture already explicitly closed original runtime


def test_network_disabled_even_when_legacy_smtp_constructor_would_exist(env):
    c, r, t, a, b = env
    r.transports = None
    result = a.call(
        "POST",
        "/mail/accounts",
        {"provider": "yandex", "email": "owner@example.test", "password": "do-not-store"},
    )
    assert result.status_code == 403
    assert not c.db.execute("SELECT 1 FROM mail_credentials").fetchone()


def test_no_workspace_paths_in_body_or_encoded_route_escape(env):
    c, r, t, a, b = env
    assert (
        a.call(
            "POST",
            "/mail/accounts",
            {
                "provider": "yandex",
                "email": "owner@example.test",
                "password": "fake",
                "workspace_id": "../../private",
            },
        ).status_code
        == 422
    )
    aa = a.account()
    a.grant(aa, "interactive_read")
    assert a.call("GET", f"/mail/accounts/{aa}/chats/%252f%252e%252e").status_code == 404


def test_worker_revocation_between_fetch_and_apply_blocks_cache(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "background_detection")
    job = a.call("POST", f"/mail/accounts/{aa}/jobs/sync", {}).json()["job_id"]
    slot = r.open(r.policy.owned(a.p, aa)["workspace_id"])
    before = slot.store.account(aa)["last_sync"]
    t.before_fetch = lambda: a.grant(aa, "background_detection", False)
    r.run_jobs_once()
    assert slot.store.account(aa)["last_sync"] == before
    assert a.call("GET", f"/mail/accounts/{aa}/jobs/{job}").json()["state"] == "blocked"


def test_append_confirmed_after_revoke_records_truth_without_applying_mail_cache(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "mail_send")
    a.grant(aa, "sent_persistence")
    did = draft(a, aa)
    rid = str(uuid4())
    a.call("POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid})
    slot = r.open(r.policy.owned(a.p, aa)["workspace_id"])
    before = slot.store.db.execute("SELECT count(*) FROM messages WHERE account_id=?", (aa,)).fetchone()[0]
    t.after_append = lambda: a.grant(aa, "sent_persistence", False)
    r.run_jobs_once()
    state = a.call("GET", f"/mail/accounts/{aa}/sends/{rid}").json()["send"]
    assert state["status"] == "accepted" and state["sent_persistence"] == "persisted"
    assert t.append_calls == 1 and t.sent_calls == 1
    assert (
        slot.store.db.execute("SELECT count(*) FROM messages WHERE account_id=?", (aa,)).fetchone()[0]
        == before
    )


def test_unknown_append_restart_no_replay_and_no_wire_or_fingerprint_changes(env):
    from backend.sent_adapter import PersistenceError

    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "mail_send")
    a.grant(aa, "sent_persistence")
    did = draft(a, aa)
    rid = str(uuid4())
    a.call("POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid})
    slot = r.open(r.policy.owned(a.p, aa)["workspace_id"])
    before = slot.app.state.send_service.outbox.get(aa, rid)

    def unknown():
        raise PersistenceError("append_result_unknown", uncertain=True)

    t.after_append = unknown
    r.run_jobs_once()
    assert slot.app.state.send_service.outbox.sent_state.get(aa, rid)["state"] == "uncertain"
    r.close()
    again = MailRuntime(c, r.root, transports=t, online_authorize=r.online_authorize)
    try:
        again.run_jobs_once()
        new = again.open(r.policy.owned(a.p, aa)["workspace_id"])
        after = new.app.state.send_service.outbox.get(aa, rid)
        assert after["status"] == "accepted"
        assert after["intent_hash"] == before["intent_hash"] and bytes(after["wire"]) == bytes(before["wire"])
        assert new.app.state.send_service.outbox.sent_state.get(aa, rid)["state"] == "uncertain"
        assert t.append_calls == 1 and t.sent_calls == 1
    finally:
        again.close()
        r.close = lambda: None


def test_session_revoke_blocks_queued_job_before_credential_access(env, monkeypatch):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "background_detection")
    a.call("POST", f"/mail/accounts/{aa}/jobs/sync", {})
    c.revoke(a.p.session_id)
    calls = []
    monkeypatch.setattr(r.policy, "secret", lambda lease: calls.append(lease))
    r.run_jobs_once()
    assert not calls


def test_non_mfa_registry_cannot_be_used_as_mail_principal(env):
    c, r, t, a, b = env
    with c.lock, c.db:
        c.db.execute("UPDATE sessions SET assurance='basic' WHERE id=?", (a.p.session_id,))
    assert (
        a.call(
            "POST",
            "/mail/accounts",
            {"provider": "yandex", "email": "owner@example.test", "password": "fake"},
        ).status_code
        == 401
    )
    assert not c.db.execute("SELECT 1 FROM connected_accounts").fetchone()


def test_credential_rotation_invalidates_old_jobs_without_disabling_new_access(env):
    c, r, t, a, b = env
    aa = a.account()
    a.grant(aa, "interactive_read")
    lease = r.policy.lease(a.p, aa, ["interactive_read"])
    assert (
        a.call("PUT", f"/mail/accounts/{aa}/credentials", {"password": "new-synthetic-secret"}).status_code
        == 200
    )
    from backend.auth.oidc import AuthFailure

    with pytest.raises(AuthFailure):
        r.policy.secret(lease)
    fresh = r.policy.lease(a.p, aa, ["interactive_read"])
    assert r.policy.secret(fresh) == "new-synthetic-secret"


def test_wrong_vault_key_never_provides_plaintext_fallback(env, caplog):
    from cryptography.fernet import Fernet
    from backend.auth.oidc import AuthFailure

    c, r, t, a, b = env
    aa = a.account()
    a.grant(aa, "interactive_read")
    lease = r.policy.lease(a.p, aa, ["interactive_read"])
    original = c.cipher
    try:
        c.cipher = Fernet(Fernet.generate_key())
        with pytest.raises(AuthFailure) as error:
            r.policy.secret(lease)
        assert error.value.status == 503
    finally:
        c.cipher = original
    assert not t.read_calls and not t.sent_calls
    assert "synthetic-mail-secret" not in caplog.text


def test_duplicate_connection_does_not_create_unbound_core_account(env):
    c, r, t, a, b = env
    aa = a.account()
    slot = r.open(r.policy.resolve(a.p, aa).workspace_id)
    result = a.call(
        "POST",
        "/mail/accounts",
        {"provider": "yandex", "email": "owner@example.test", "password": "synthetic-only"},
    )
    assert result.status_code == 409
    assert [row["id"] for row in slot.store.accounts()] == [aa]
    assert b.account() != aa


def test_multiple_connections_each_user_relogin_discovery_and_independent_credentials(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    extra = {}
    for actor in (a, b):
        response = actor.call(
            "POST",
            "/mail/accounts",
            {
                "provider": "mailru",
                "email": "second@example.test",
                "password": "synthetic-secondary-" + actor.p.user_id,
            },
        )
        assert response.status_code == 201
        account = response.json()["id"]
        extra[actor.p.user_id] = account
        actor.grant(account, "interactive_read")
        assert actor.call("POST", f"/mail/accounts/{account}/sync", {}).status_code == 200
        did = draft(actor, account, "Account-scoped text " + actor.p.user_id)
        other = b if actor is a else a
        assert other.call("GET", f"/mail/accounts/{account}/drafts/{did}").status_code == 404
        first = aa if actor is a else bb
        assert actor.call("GET", f"/mail/accounts/{first}/drafts/{did}").status_code == 404
    again = Actor(c, a.web, "a")  # New admission/device, same verified issuer+subject.
    assert again.p.user_id == a.p.user_id and again.p.device_id != a.p.device_id
    assert {row["id"] for row in again.call("GET", "/mail/accounts").json()["accounts"]} == {
        aa,
        extra[a.p.user_id],
    }
    assert again.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 200
    a.call("DELETE", f"/mail/accounts/{aa}/credentials")
    assert again.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 403
    assert b.call("POST", f"/mail/accounts/{bb}/sync", {}).status_code == 200
    assert again.call("POST", f"/mail/accounts/{extra[a.p.user_id]}/sync", {}).status_code == 200


def test_device_revoke_blocks_original_session_and_jobs_not_other_devices_or_users(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "background_detection")
    job = a.call("POST", f"/mail/accounts/{aa}/jobs/sync", {}).json()["job_id"]
    second = Actor(c, a.web, "a")
    c.revoke_device(a.p.user_id, a.p.device_id)
    before = t.read_calls
    r.run_jobs_once()
    assert t.read_calls == before
    assert a.call("GET", "/mail/accounts").status_code == 401
    assert second.call("GET", f"/mail/accounts/{aa}/jobs/{job}").json()["state"] == "blocked"
    assert second.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 200
    assert b.call("POST", f"/mail/accounts/{bb}/sync", {}).status_code == 200
    c.revoke_device(a.p.user_id, b.p.device_id)  # Owner spoof cannot revoke another user's device.
    assert b.call("GET", "/mail/accounts").status_code == 200


def test_equal_request_uuid_in_two_workspaces_does_not_share_outbox_or_original_mime(env):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    rid = str(uuid4())
    wires = []
    for actor, account, text in [(a, aa, "Only A"), (b, bb, "Only B")]:
        actor.grant(account, "mail_send")
        did = draft(actor, account, text)
        sent = actor.call(
            "POST",
            f"/mail/accounts/{account}/drafts/{did}/send",
            {
                "source_revision": 1,
                "request_id": rid,
            },
        )
        assert sent.status_code == 202 and sent.json()["send"]["status"] == "accepted"
        slot = r.open(r.policy.resolve(actor.p, account).workspace_id)
        wire = bytes(slot.app.state.send_service.outbox.get(account, rid)["wire"])
        wires.append(wire)
        actor.call(
            "POST",
            f"/mail/accounts/{account}/drafts/{did}/send",
            {
                "source_revision": 1,
                "request_id": rid,
            },
        )
    assert t.sent_calls == 2 and wires[0] != wires[1]
    assert a.call("GET", f"/mail/accounts/{bb}/sends/{rid}").status_code == 404
    assert b.call("GET", f"/mail/accounts/{aa}/sends/{rid}").status_code == 404


def test_invalid_sensitive_payload_not_echoed_or_logged(env, caplog):
    c, r, t, a, b = env
    marker = "synthetic-private-marker-not-for-logs"
    response = a.call(
        "POST",
        "/mail/accounts",
        {
            "email": "owner@example.test",
            "provider": "unsupported",
            "password": marker,
            "user_id": b.p.user_id,
        },
    )
    assert response.status_code == 422
    assert marker not in response.text and marker not in caplog.text
    assert not c.db.execute("SELECT 1 FROM mail_credentials").fetchone()


def test_synthetic_ui_creation_has_no_password_input_and_default_disabled_grants(env):
    c, r, t, a, b = env
    assert a.call("GET", "/mail/capabilities").json() == {"synthetic_accounts": True, "read_only": False, "remote_image_proxy": False}
    response = a.call(
        "POST", "/mail/synthetic-accounts", {"provider": "yandex", "email": "reader@example.test"}
    )
    assert response.status_code == 201 and "password" not in response.text
    account = response.json()["id"]
    grants = a.call("GET", f"/mail/accounts/{account}/permissions").json()["permissions"]
    assert len(grants) == 7 and not any(row["enabled"] for row in grants)
    assert a.call("POST", f"/mail/accounts/{account}/sync", {}).status_code == 403
    assert b.call("GET", f"/mail/accounts/{account}/permissions").status_code == 404
    assert (
        b.call(
            "POST", "/mail/synthetic-accounts", {"provider": "yandex", "email": "reader@example.test"}
        ).status_code
        == 201
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"provider": "yandex", "email": "reader@yandex.ru"},
        {"provider": "mailru", "email": "reader@example.test", "password": "do-not-accept"},
        {"provider": "mailru", "email": "reader@example.test", "user_id": "forged"},
    ],
)
def test_synthetic_ui_rejects_real_addresses_passwords_and_owner_fields(env, payload):
    c, r, t, a, b = env
    assert a.call("POST", "/mail/synthetic-accounts", payload).status_code == 422
    assert not c.db.execute("SELECT 1 FROM connected_accounts").fetchone()
    assert not t.read_calls and not t.sent_calls


def test_synthetic_ui_endpoint_cannot_enable_network_defaults(env):
    c, r, t, a, b = env
    r.transports = None
    assert a.call("GET", "/mail/capabilities").json()["synthetic_accounts"] is False
    assert (
        a.call(
            "POST", "/mail/synthetic-accounts", {"provider": "yandex", "email": "reader@example.test"}
        ).status_code
        == 403
    )
    assert not c.db.execute("SELECT 1 FROM mail_credentials").fetchone()


def test_reading_fixture_preserves_contact_threads_group_and_owner_isolation(env):
    c, r, t, a, b = env
    t.ui_fixtures = True
    aa, bb = prepared(env)
    chats = a.call("GET", f"/mail/accounts/{aa}/chats").json()["chats"]
    assert len(chats) == 3
    assert sum(chat["kind"] == "group" for chat in chats) == 1
    anna = next(
        chat for chat in chats if chat["kind"] == "personal" and "anna@example.test" in chat["participants"]
    )
    detail = a.call("GET", f"/mail/accounts/{aa}/chats/{anna['id']}?view=all").json()
    assert len(detail["messages"]) == 3 and len(detail["threads"]) == 2
    assert a.p.user_id in str(detail) and b.p.user_id not in str(detail)
    assert all(aa in message["body"] for message in detail["messages"])
    dialogs = a.call("GET", f"/mail/accounts/{aa}/chats?section=dialogs").json()["chats"]
    assert [chat["id"] for chat in dialogs] == [anna["id"]]
    assert b.call("GET", f"/mail/accounts/{aa}/chats/{anna['id']}").status_code == 404
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 200
    again = a.call("GET", f"/mail/accounts/{aa}/chats/{anna['id']}?view=all").json()
    assert {m["id"] for m in again["messages"]} == {m["id"] for m in detail["messages"]}
    assert {m["thread_id"] for m in again["messages"]} == {m["thread_id"] for m in detail["messages"]}
    assert t.sent_calls == 0 and t.append_calls == 0


@pytest.mark.parametrize(
    "mode,outcome",
    [
        ("failed", "failed"),
        ("uncertain", "uncertain"),
        ("accepted", "accepted"),
        ("sent_uncertain", "accepted"),
    ],
)
def test_web_synthetic_sending_modes_preserve_source_and_outbox(env, mode, outcome):
    c, r, t, a, b = env
    aa, bb = prepared(env)
    a.grant(aa, "mail_send")
    a.grant(aa, "sent_persistence")
    assert a.call("PUT", f"/mail/accounts/{aa}/synthetic-scenario", {"mode": mode}).status_code == 200
    assert b.call("PUT", f"/mail/accounts/{aa}/synthetic-scenario", {"mode": "accepted"}).status_code == 404
    did = draft(a, aa, "Durable Web source")
    rid = str(uuid4())
    response = a.call(
        "POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid}
    )
    assert response.status_code == 202 and response.json()["send"]["status"] == outcome
    a.call("POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid})
    assert t.sent_calls == 1
    assert (
        a.call("GET", f"/mail/accounts/{aa}/drafts/{did}").json()["content"]["body"] == "Durable Web source"
    )
    if mode == "sent_uncertain":
        r.run_jobs_once()
        state = a.call("GET", f"/mail/accounts/{aa}/sends/{rid}").json()["send"]
        assert state["status"] == "accepted" and state["sent_persistence"] == "uncertain"
        r.run_jobs_once()
        assert t.append_calls == 1 and t.sent_calls == 1
    if mode == "failed":
        a.call("PUT", f"/mail/accounts/{aa}/synthetic-scenario", {"mode": "accepted"})
        retried = a.call(
            "POST",
            f"/mail/accounts/{aa}/drafts/{did}/send",
            {"source_revision": 1, "request_id": str(uuid4()), "retry_of_request_id": rid},
        )
        assert retried.json()["send"]["status"] == "accepted" and t.sent_calls == 2


def test_web_draft_requires_read_and_send_is_separate_permission(env):
    c, r, t, a, b = env
    aa = a.account()
    a.grant(aa, "interactive_read")
    did = draft(a, aa)
    assert (
        a.call(
            "POST",
            f"/mail/accounts/{aa}/drafts/{did}/send",
            {"source_revision": 1, "request_id": str(uuid4())},
        ).status_code
        == 403
    )
    assert t.sent_calls == 0
    assert a.call("PUT", f"/mail/accounts/{aa}/synthetic-scenario", {"mode": "uncertain"}).status_code == 403
    assert a.call("GET", f"/mail/accounts/{aa}/drafts/{did}").status_code == 200


def test_durable_synthetic_mailbox_restart_keeps_original_mime_and_unknown_claim(env, tmp_path):
    c, r, t, a, b = env
    t.mailbox_root = tmp_path / "fake-provider"
    aa, bb = prepared(env)
    a.grant(aa, "mail_send")
    a.grant(aa, "sent_persistence")
    a.call("PUT", f"/mail/accounts/{aa}/synthetic-scenario", {"mode": "sent_uncertain"})
    did = draft(a, aa)
    rid = str(uuid4())
    a.call("POST", f"/mail/accounts/{aa}/drafts/{did}/send", {"source_revision": 1, "request_id": rid})
    slot = r.open(r.policy.resolve(a.p, aa).workspace_id)
    wire = bytes(slot.app.state.send_service.outbox.get(aa, rid)["wire"])
    r.run_jobs_once()
    files = list(t.mailbox_root.rglob("*.eml"))
    assert len(files) == 1 and files[0].read_bytes() == wire
    assert files[0].stat().st_mode & 0o777 == 0o600
    r.close()
    fresh = SyntheticTransports(mailbox_root=t.mailbox_root)
    again = MailRuntime(c, r.root, transports=fresh, online_authorize=r.online_authorize)
    try:
        again.run_jobs_once()
        assert fresh.append_calls == 0 and fresh.sent_calls == 0
        state = again.open(
            r.policy.resolve(a.p, aa).workspace_id
        ).app.state.sent_service.outbox.sent_state.get(aa, rid)
        assert state["state"] == "uncertain"
        observed = fresh.messages(a.p.user_id, aa, "owner@example.test")
        assert len(observed) == 1 and observed[0].body == "Private synthetic text\r\n"
        assert not fresh.messages(b.p.user_id, bb, "owner@example.test")
    finally:
        again.close()
        r.close = lambda: None


def test_old_web_context_cannot_read_new_cookie_owners_account_list(env):
    c, r, t, a, b = env
    a.account()
    b.account()
    result = a.web.get(
        "/mail/accounts",
        headers={"Cookie": SESSION_COOKIE + "=" + b.raw, "Origin": ORIGIN, "X-EM-Session": a.p.session_id},
    )
    assert result.status_code == 401 and "accounts" not in result.json()
    valid = a.web.get(
        "/mail/accounts",
        headers={"Cookie": SESSION_COOKIE + "=" + b.raw, "Origin": ORIGIN, "X-EM-Session": b.p.session_id},
    )
    assert valid.status_code == 200


def test_html_cid_payload_follows_owner_and_read_grant(env):
    import json

    aa, bb = prepared(env)
    _, runtime, _, alice, bob = env
    store = runtime.open(runtime.policy.owned(alice.p, aa)['workspace_id']).store
    row = store.db.execute('SELECT id,payload FROM messages WHERE account_id=? LIMIT 1', (aa,)).fetchone()
    payload = json.loads(row['payload'])
    payload['html_body'] = '<p>Private synthetic HTML canary</p>'
    with store.db:
        store.db.execute('UPDATE messages SET payload=? WHERE account_id=? AND id=?', (json.dumps(payload), aa, row['id']))
    chat = alice.call('GET', f'/mail/accounts/{aa}/chats?section=inbox').json()['chats'][0]['id']
    own = alice.call('GET', f'/mail/accounts/{aa}/chats/{chat}?view=all')
    assert own.status_code == 200 and 'Private synthetic HTML canary' in own.text
    assert bob.call('GET', f'/mail/accounts/{aa}/chats/{chat}?view=all').status_code == 404
    assert 'Private synthetic HTML canary' not in bob.call('GET', f'/mail/accounts/{bb}/chats?section=inbox').text
    alice.grant(aa, 'interactive_read', False)
    assert alice.call('GET', f'/mail/accounts/{aa}/chats/{chat}?view=all').status_code == 403


def test_isolated_html_document_keeps_inline_css_out_of_parent_policy(env):
    import json
    aa, bb = prepared(env)
    _, runtime, web, alice, bob = env
    store = runtime.open(runtime.policy.owned(alice.p, aa)['workspace_id']).store
    row = store.db.execute('SELECT id,payload FROM messages WHERE account_id=? LIMIT 1', (aa,)).fetchone()
    payload = json.loads(row['payload'])
    payload['html_body'] = '<p style="background-color:#ffffff;padding:12px">Synthetic HTML document</p>'
    with store.lock, store.db:
        store.db.execute('UPDATE messages SET payload=? WHERE account_id=? AND id=?', (json.dumps(payload), aa, row['id']))
    path = f'/mail/accounts/{aa}/messages/{row["id"]}/html'
    own = alice.call('GET', path)
    assert own.status_code == 200 and 'text/html' in own.headers['content-type']
    assert 'charset=utf-8' in own.headers['content-type']
    policy = own.headers['content-security-policy']
    assert "sandbox allow-scripts" in policy and "allow-popups" not in policy
    from backend.mail_measurement import MEASURER_HASH
    assert f"script-src '{MEASURER_HASH}'" in policy and "img-src data:" in policy
    assert "style-src 'unsafe-inline'" in policy and 'allow-same-origin' not in policy
    assert 'style="background-color:#ffffff;padding:12px"' in own.text
    assert "style-src 'self' 'sha256-" in alice.call('GET', '/mail/accounts').headers['content-security-policy']
    measured = alice.call('GET', path + '?measure=00000000-0000-4000-8000-000000000001')
    assert '<script>' in measured.text
    assert bob.call('GET', path + '?measure=00000000-0000-4000-8000-000000000001').status_code == 404
    assert bob.call('GET', path).status_code == 404
    alice.grant(aa, 'interactive_read', False)
    assert alice.call('GET', path).status_code == 403


def test_image_loading_requires_relay_consent_owner_and_current_grants(env):
    import json
    from backend.image_proxy import ImageProxy
    from backend.mail_html import sanitize
    from test_mail_reading import PNG
    aa, bb = prepared(env)
    _, runtime, _, alice, bob = env
    store = runtime.open(runtime.policy.owned(alice.p, aa)['workspace_id']).store
    row = store.db.execute('SELECT id,payload FROM messages WHERE account_id=? LIMIT 1', (aa,)).fetchone()
    payload = json.loads(row['payload'])
    resources = {}
    payload['html_body'] = sanitize('<p>Before</p><img width="120" src="https://images.example.test/logo"><p>After</p>', {}, remote_resources=resources)
    payload['remote_images'] = resources
    with store.lock, store.db:
        store.db.execute('UPDATE messages SET payload=? WHERE account_id=? AND id=?', (json.dumps(payload), aa, row['id']))
    endpoint = f'/mail/accounts/{aa}/messages/{row["id"]}'
    assert alice.call('GET', '/mail/capabilities').json()['remote_image_proxy'] is False
    assert alice.call('POST', endpoint+'/images', {'consent':True}).status_code == 503
    calls = []
    def image(url, checkpoint):
        calls.append(url)
        checkpoint()
        return PNG, 'image/png'
    runtime.image_proxy = ImageProxy(separate_network_confirmed=True, fetcher=image)
    assert bob.call('POST', endpoint+'/images', {'consent':True}).status_code == 404
    assert alice.call('POST', endpoint+'/images', {'consent':False}).status_code == 422
    assert alice.call('POST', endpoint+'/images', {'consent':True,'url':'https://other.example.test/'}).status_code == 422
    assert not calls
    result = alice.call('POST', endpoint+'/images', {'consent':True})
    assert result.status_code == 200 and result.json()['loaded'] == 1
    view = result.json()['view']
    document = alice.call('GET', endpoint+'/html?view='+view)
    assert document.status_code == 200 and 'data:image/png;base64,' in document.text
    assert 'https://images.example.test' not in document.text
    assert bob.call('GET', endpoint+'/html?view='+view).status_code == 404
    alice.grant(aa, 'interactive_read', False)
    assert alice.call('GET', endpoint+'/html?view='+view).status_code == 403
    assert calls == ['https://images.example.test/logo']
