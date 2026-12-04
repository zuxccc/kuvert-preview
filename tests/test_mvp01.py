"""MVP local self-service and personal policy; no real provider network."""

import json
from uuid import uuid4
import pytest
from backend.auth.oidc import AuthFailure
from test_development import dev_env as dev_env
from test_development import onboard, configure
from test_mail_isolation import Actor, draft
from test_web_identity import claims


def enable(b, expected=0, enabled=True):
    return b.call("PUT", "/mail/personal-policy", dict(expected_revision=expected, enabled=enabled))


def test_self_service_requires_trusted_mfa_never_promotes_developer(dev_env):
    c, d, r, a, b = dev_env
    subject = "self-service-synthetic"
    d.value["self_service_registration"] = True
    with pytest.raises(AuthFailure):
        d.admitted(subject)
    d.admitted(subject, mfa_verified=True)
    row = c.db.execute("SELECT * FROM dev_admissions WHERE subject=?", (subject,)).fetchone()
    assert row["enabled"] == 1 and row["developer"] == 0
    actor = Actor(c, a.web, subject)
    assert actor.call("GET", "/auth/session").status_code == 200
    assert actor.call("GET", "/mail/development").status_code == 403
    assert configure(actor).status_code == 403
    before = actor.p.user_id
    again = Actor(c, a.web, subject)
    assert again.p.user_id == before
    assert not d.developer(again.p)


def test_self_service_does_not_undo_operator_revoke_or_capacity(dev_env):
    c, d, r, a, b = dev_env
    d.value.update(self_service_registration=True, self_service_limit=2)
    # Existing two admissions continue; capacity applies only to new entrants.
    d.admitted("a", mfa_verified=True)
    with pytest.raises(AuthFailure) as error:
        d.admitted("new-entrant", mfa_verified=True)
    assert error.value.code == "registration_capacity"
    with c.db:
        c.db.execute("UPDATE dev_admissions SET enabled=0 WHERE subject='b'")
    with pytest.raises(AuthFailure):
        d.admitted("b", verified=True, mfa_verified=True)
    assert not d.developer(b.p)


def test_personal_requires_environment_opt_in_not_developer(dev_env):
    c, d, r, a, b = dev_env
    assert enable(b).status_code == 403
    assert not d.policy(b.p.user_id)["network"]
    d.value["personal_mail_enabled"] = True
    assert b.call("GET", "/mail/personal-policy").json() == dict(available=True, revision=0, enabled=False)
    assert enable(b).status_code == 200
    assert d.policy(b.p.user_id)["personal"] is True
    assert b.call("GET", "/mail/development").status_code == 403
    assert configure(b).status_code == 403
    assert not d.policy(a.p.user_id)["network"]
    # Expected revision belongs to this owner; arbitrary owner/config fields are rejected.
    assert (
        b.call(
            "PUT", "/mail/personal-policy", dict(expected_revision=1, enabled=True, user_id=a.p.user_id)
        ).status_code
        == 422
    )
    assert enable(b, 0).status_code == 409


def test_personal_grants_are_independent_and_unknown_never_replays(dev_env):
    c, d, r, a, b = dev_env
    d.value["personal_mail_enabled"] = True
    assert enable(b).status_code == 200
    aid = onboard(b).json()["id"]
    assert a.call("GET", f"/mail/accounts/{aid}/permissions").status_code == 404
    b.grant(aid, "mail_send", False)
    did = draft(b, aid, "Unlisted destination")
    assert (
        b.call(
            "POST",
            f"/mail/accounts/{aid}/drafts/{did}/send",
            dict(source_revision=1, request_id=str(uuid4())),
        ).status_code
        == 403
    )
    assert len(d.egress.wires) == 0
    b.grant(aid, "mail_send", True)
    d.egress.smtp_mode = "uncertain"
    request = str(uuid4())
    result = b.call(
        "POST", f"/mail/accounts/{aid}/drafts/{did}/send", dict(source_revision=1, request_id=request)
    )
    assert result.status_code == 202 and result.json()["send"]["status"] == "uncertain"
    b.call("POST", f"/mail/accounts/{aid}/drafts/{did}/send", dict(source_revision=1, request_id=request))
    assert (
        b.call(
            "POST",
            f"/mail/accounts/{aid}/drafts/{did}/send",
            dict(source_revision=1, request_id=str(uuid4())),
        ).status_code
        == 409
    )
    assert len(d.egress.wires) == 1
    assert a.call("GET", f"/mail/accounts/{aid}/sends/{request}").status_code == 404


def test_personal_revoke_invalidates_leases_preserves_drafts(dev_env):
    c, d, r, a, b = dev_env
    d.value["personal_mail_enabled"] = True
    assert enable(b).status_code == 200
    aid = onboard(b).json()["id"]
    did = draft(b, aid, "Keep my draft")
    lease = r.policy.lease(b.p, aid, ["mail_send"])
    assert enable(b, 1, False).status_code == 200
    with pytest.raises(AuthFailure):
        with r.policy.guard(lease):
            pass
    assert b.call("GET", f"/mail/accounts/{aid}/drafts/{did}").status_code == 200
    result = b.call(
        "POST", f"/mail/accounts/{aid}/drafts/{did}/send", dict(source_revision=1, request_id=str(uuid4()))
    )
    assert result.status_code in {403, 202}
    if result.status_code == 202:
        assert result.json()["send"]["status"] == "failed"
    assert len(d.egress.wires) == 0
    # Persisted policy survives a new Development wrapper; no key or account changes.
    from backend.development import Development

    reopened = Development(d.value, c, d.egress)
    assert reopened.policy(b.p.user_id)["revision"] == 2
    assert not reopened.policy(b.p.user_id)["network"]


def test_restricted_qa_does_not_inherit_normal_mode(dev_env):
    c, d, r, a, b = dev_env
    assert configure(a).status_code == 200
    assert onboard(a).status_code == 201
    assert not d.owner(a.p.user_id).recipient_allowed("new@example.test")
    d.value["personal_mail_enabled"] = True
    # Environment rollout alone never changes an existing policy, credential or grant.
    assert not d.owner(a.p.user_id).recipient_allowed("new@example.test")
    assert d.owner(a.p.user_id).recipient_allowed("person@example.test")
    assert not d.policy(b.p.user_id)["network"]
    assert enable(b).status_code == 200
    assert d.owner(b.p.user_id).recipient_allowed("new@example.test")
    assert not d.owner(a.p.user_id).recipient_allowed("new@example.test")


def test_personal_policy_csrf_freshness_and_revoke(dev_env):
    c, d, r, a, b = dev_env
    from backend.web_app import SESSION_COOKIE

    d.value["personal_mail_enabled"] = True
    bad = b.web.put(
        "/mail/personal-policy",
        json=dict(expected_revision=0, enabled=True),
        headers={"Cookie": SESSION_COOKIE + "=" + b.raw, "Origin": "https://localhost:18766"},
    )
    assert bad.status_code == 403
    assert not d.policy(b.p.user_id)["network"]
    with c.db:
        c.db.execute("UPDATE sessions SET auth_time=auth_time-1000 WHERE id=?", (b.p.session_id,))
    assert enable(b).status_code == 403
    c.revoke(b.p.session_id)
    assert enable(b).status_code == 401


def test_mvp_rollout_is_config_only_and_idempotent(tmp_path):
    from scripts.devtools.mvp import enable as rollout

    cfg = dict(
        persistent_development=True,
        oidc=dict(
            local_test=True, session_lifecycle=True, origin="https://localhost:19443", issuer=claims()["iss"]
        ),
        key_file="unchanged",
        unknown_option="preserved",
    )
    data = tmp_path / "control.sqlite3"
    data.write_bytes(b"do-not-open-database")
    rollout(cfg, tmp_path)
    value = json.loads((tmp_path / "config.json").read_text())
    assert value == {
        **cfg,
        "self_service_registration": True,
        "personal_mail_enabled": True,
        "self_service_limit": 100,
    }
    old = (tmp_path / "config.json").stat().st_mtime_ns
    rollout(value, tmp_path)
    assert (tmp_path / "config.json").stat().st_mtime_ns == old
    assert data.read_bytes() == b"do-not-open-database"
    with pytest.raises(RuntimeError):
        rollout({**cfg, "oidc": {**cfg["oidc"], "origin": "https://public.example.test"}}, tmp_path)


def test_privacy_inventory_logout_and_disconnect_do_not_erase_mail(dev_env):
    c, d, r, a, b = dev_env
    assert configure(a).status_code == 200
    aid = onboard(a).json()["id"]
    body = "synthetic privacy inventory body"
    did = draft(a, aid, body)
    workspace = r.policy.owned(a.p, aid)["workspace_id"]
    store = r.open(workspace).store
    assert (
        body in store.db.execute("SELECT content FROM draft_versions WHERE draft_id=?", (did,)).fetchone()[0]
    )
    # Server vault is encrypted; workspace content is not encrypted by that fact.
    sealed = c.db.execute("SELECT sealed FROM mail_credentials WHERE account_id=?", (aid,)).fetchone()[0]
    assert "synthetic-only-password" not in sealed
    request = str(uuid4())
    assert (
        a.call(
            "POST", f"/mail/accounts/{aid}/drafts/{did}/send", dict(source_revision=1, request_id=request)
        ).status_code
        == 202
    )
    outbox = store.db.execute("SELECT wire,payload FROM outgoing WHERE request_id=?", (request,)).fetchone()
    assert body.encode() in outbox["wire"] and body in outbox["payload"]
    assert a.call("POST", "/auth/logout", {}).status_code == 200
    assert c.db.execute("SELECT sealed FROM sessions WHERE id=?", (a.p.session_id,)).fetchone()[0] == ""
    assert (
        store.db.execute("SELECT wire FROM outgoing WHERE request_id=?", (request,)).fetchone()[0]
        == outbox["wire"]
    )
    again = Actor(c, a.web, "a")
    assert again.p.user_id == a.p.user_id
    assert again.call("DELETE", f"/mail/accounts/{aid}/credentials").status_code == 200
    assert c.db.execute("SELECT count(*) FROM mail_credentials WHERE account_id=?", (aid,)).fetchone()[0] == 0
    assert (
        store.db.execute("SELECT wire FROM outgoing WHERE request_id=?", (request,)).fetchone()[0]
        == outbox["wire"]
    )


def test_environment_disabling_opt_in_never_prevents_owner_revocation(dev_env):
    c, d, r, a, b = dev_env
    d.value["personal_mail_enabled"] = True
    assert enable(b).status_code == 200
    d.value["personal_mail_enabled"] = False
    status = b.call("GET", "/mail/personal-policy").json()
    assert status == dict(available=False, revision=1, enabled=True)
    assert b.call("GET", "/mail/capabilities").json()["personal_mail_available"] is True
    assert enable(b, 1, False).status_code == 200
    assert enable(b, 2, True).status_code == 403
    assert not d.policy(b.p.user_id)["network"]


def test_mvp_startup_rejects_legacy_session_fallback(dev_env):
    from backend.web_app import create_web_app
    from backend.auth.oidc import WebConfig
    from test_web_identity import ORIGIN, FakeOIDC

    c, d, r, a, b = dev_env
    d.value["self_service_registration"] = True
    with pytest.raises(ValueError, match="no legacy fallback"):
        create_web_app(
            WebConfig(ORIGIN, claims()["iss"], "web", "synthetic-only"),
            c,
            FakeOIDC(),
            mail_runtime=r,
            development=d,
        )
