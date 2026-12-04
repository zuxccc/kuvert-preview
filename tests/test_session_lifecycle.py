"""Lifecycle state machine tests supplement, never replace, real Keycloak/Chromium."""

import time
from uuid import uuid4
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from backend.auth.control import ControlStore
from backend.auth.oidc import WebConfig, AuthFailure
from backend.web_app import create_web_app, SESSION_COOKIE

ORIGIN = "https://localhost:18766"


class IdP:
    refreshes = 0
    unavailable = False
    revoked = False
    on_refresh = None

    def __init__(self):
        now = int(time.time())
        self.claims = {
            "iss": "http://localhost:18080/realms/synthetic",
            "sub": "synthetic",
            "sid": "idp-session",
            "acr": "mfa",
            "auth_time": now,
            "exp": now + 300,
            "amr": ["pwd", "otp"],
        }

    async def active(self, *args):
        if self.unavailable:
            raise AuthFailure("identity_unavailable", 503)
        if self.revoked:
            raise AuthFailure("session_expired")

    async def refresh(self, *args):
        self.refreshes += 1
        if self.on_refresh:
            self.on_refresh()
        await self.active()
        return {**self.claims, "exp": int(time.time()) + 300}, {
            "access_token": "refreshed-access",
            "refresh_token": "rotated-refresh",
            "expires_in": 300,
        }

    async def revoke_grant(self, *args):
        await self.active()


@pytest.fixture
def env(tmp_path):
    s = ControlStore(tmp_path / "identity.sqlite3", Fernet.generate_key())
    idp = IdP()
    config = WebConfig(
        ORIGIN,
        idp.claims["iss"],
        "web",
        "synthetic-secret",
        local_test=True,
        session_lifecycle=True,
        session_ttl=5,
        idle_ttl=30,
        remember_ttl=120,
        online_max=120,
    )
    app = create_web_app(config, s, idp)
    with TestClient(app, base_url=ORIGIN) as client:

        def issue(remember=True):
            tokens = {
                "access_token": "initial-access",
                "refresh_token": "initial-refresh",
                "expires_in": 300,
                "refresh_expires_in": 300,
            }
            raw = s.issue(idp.claims, tokens, 5)
            app.state.lifecycle.attach(raw, idp.claims, tokens, remember, "nonce")
            return raw

        yield s, client, idp, app.state.lifecycle, issue, config
    s.close()


def renewal(env, raw, mutation=None, activity=True, csrf=None, expected=None):
    s, c, idp, life, issue, cfg = env
    row, payload = life.admission(raw)
    return c.post(
        "/auth/renew",
        headers={
            "Cookie": SESSION_COOKIE + "=" + raw,
            "Origin": ORIGIN,
            "X-CSRF-Token": csrf if csrf is not None else payload["csrf"],
            "X-EM-Session": expected if expected is not None else row["id"],
        },
        json={"mutation_id": mutation or str(uuid4()), "activity": activity},
    )


def successor(response):
    return response.cookies.get(SESSION_COOKIE)


def test_cookie_rotation_lost_ack_and_previous_cookie_not_mail_authority(env):
    s, c, idp, life, issue, cfg = env
    raw = issue()
    before = life.find(raw)
    mutation = str(uuid4())
    first = renewal(env, raw, mutation)
    assert first.status_code == 200
    new = successor(first)
    assert raw != new and s.lookup(raw) is None
    assert life.find(new)["id"] == before["id"] and life.find(new)["generation"] == 1
    assert c.get("/auth/session", headers={"Cookie": SESSION_COOKIE + "=" + raw}).status_code == 409
    retry = renewal(env, raw, mutation)
    assert retry.status_code == 200 and successor(retry) == new
    assert renewal(env, raw).status_code == 409
    assert raw.encode() not in s.path.read_bytes() and new.encode() not in s.path.read_bytes()
    assert "HttpOnly" in first.headers["set-cookie"] and "Secure" in first.headers["set-cookie"]


@pytest.mark.parametrize("remember", [False, True])
def test_idle_restore_only_remembered_and_session_cookie_policy(env, remember):
    s, c, idp, life, issue, cfg = env
    raw = issue(remember)
    row = life.find(raw)
    s.db.execute("UPDATE sessions SET expires=? WHERE id=?", (int(time.time()) - 1, row["id"]))
    s.db.commit()
    response = c.get("/auth/admission", headers={"Cookie": SESSION_COOKIE + "=" + raw})
    assert response.status_code == (200 if remember else 401)
    if remember:
        result = renewal(env, raw)
        assert result.status_code == 200
        assert "Max-Age=" in result.headers["set-cookie"]
    else:
        fresh = issue(False)
        result = renewal(env, fresh)
        assert result.status_code == 200
        assert "Max-Age=" not in result.headers["set-cookie"]


def test_absolute_deadline_and_passive_work_do_not_extend_login(env):
    s, c, idp, life, issue, cfg = env
    raw = issue()
    row = life.find(raw)
    result = renewal(env, raw, activity=False)
    new = successor(result)
    assert life.find(new)["expires"] == row["expires"] and life.find(new)["deadline"] == row["deadline"]
    s.db.execute("UPDATE session_lifecycle SET deadline=0 WHERE id=?", (row["id"],))
    s.db.commit()
    assert c.get("/auth/admission", headers={"Cookie": SESSION_COOKIE + "=" + new}).status_code == 401
    assert c.get("/auth/session", headers={"Cookie": SESSION_COOKIE + "=" + new}).status_code == 401


def test_live_idp_refresh_and_token_storage(env):
    s, c, idp, life, issue, cfg = env
    raw = issue()
    row = life.find(raw)
    s.db.execute("UPDATE session_lifecycle SET access_deadline=0 WHERE id=?", (row["id"],))
    s.db.commit()
    result = renewal(env, raw)
    assert result.status_code == 200 and idp.refreshes == 1
    after = life.find(successor(result))
    assert after["deadline"] == row["deadline"]
    assert s.unseal(after["sealed"])["refresh_token"] == "rotated-refresh"
    assert b"rotated-refresh" not in s.path.read_bytes()
    assert "access_token" not in result.text and "refresh_token" not in result.text


@pytest.mark.parametrize("failure", ["outage", "revoke", "device"])
def test_refresh_failure_or_concurrent_revoke_never_revives_family(env, failure):
    s, c, idp, life, issue, cfg = env
    raw = issue()
    row = life.find(raw)
    s.db.execute("UPDATE session_lifecycle SET access_deadline=0 WHERE id=?", (row["id"],))
    s.db.commit()
    if failure == "outage":
        idp.unavailable = True
    if failure == "revoke":
        idp.revoked = True
    if failure == "device":
        idp.on_refresh = lambda: s.revoke_device(row["user_id"], row["device_id"])
    response = renewal(env, raw)
    assert response.status_code in {401, 503}
    assert s.lookup(raw) is None


def test_csrf_family_spoofing_and_invalid_mutations_rejected(env):
    s, c, idp, life, issue, cfg = env
    raw = issue()
    assert renewal(env, raw, csrf="wrong").status_code == 403
    assert renewal(env, raw, expected=str(uuid4())).status_code == 403
    assert renewal(env, raw, mutation="not-uuid").status_code == 422
    assert idp.refreshes == 0


def test_refresh_crash_marker_restart_fails_closed_and_remembered_idle_survives_restart(env):
    s, c, idp, life, issue, cfg = env
    raw = issue()
    row = life.find(raw)
    s.db.execute("UPDATE sessions SET expires=0 WHERE id=?", (row["id"],))
    s.db.commit()
    s.expire()
    assert life.find(raw)["revoked"] == 0
    s.db.execute("UPDATE session_lifecycle SET refreshing=1 WHERE id=?", (row["id"],))
    s.db.commit()
    from backend.auth.lifecycle import Lifecycle

    Lifecycle(s, cfg, idp)
    with pytest.raises(AuthFailure):
        life.find(raw)


def test_fresh_mfa_required_for_revoke_all_and_revocation_invalidates_renewal(env):
    s, c, idp, life, issue, cfg = env
    raw = issue()
    row, payload = life.admission(raw)
    headers = {"Cookie": SESSION_COOKIE + "=" + raw, "Origin": ORIGIN, "X-CSRF-Token": payload["csrf"]}
    s.db.execute("UPDATE sessions SET auth_time=? WHERE id=?", (int(time.time()) - 601, row["id"]))
    s.db.commit()
    denied = c.post("/auth/sessions/revoke-all", headers=headers)
    assert denied.status_code == 403
    assert denied.json()["code"] == "fresh_mfa_required"
    s.db.execute("UPDATE sessions SET auth_time=? WHERE id=?", (int(time.time()), row["id"]))
    s.db.commit()
    assert c.post("/auth/sessions/revoke-all", headers=headers).status_code == 200
    with pytest.raises(AuthFailure):
        life.admission(raw)


def test_mail_credential_replacement_requires_fresh_mfa_before_secret_access(env, tmp_path):
    from backend.mail_access.runtime import MailRuntime
    from backend.mail_access.synthetic import SyntheticTransports

    s, _, idp, life, issue, cfg = env
    runtime = MailRuntime(s, tmp_path / "mail", transports=SyntheticTransports())
    runtime.start = lambda: None
    app = create_web_app(cfg, s, idp, mail_runtime=runtime)
    raw = issue()
    row, payload = life.admission(raw)
    headers = {"Cookie": SESSION_COOKIE + "=" + raw, "Origin": ORIGIN, "X-CSRF-Token": payload["csrf"]}
    with TestClient(app, base_url=ORIGIN) as client:
        connected = client.post(
            "/mail/synthetic-accounts",
            headers=headers,
            json={"email": "fresh@example.test", "provider": "yandex"},
        )
        assert connected.status_code == 201
        account = connected.json()["id"]
        before = s.db.execute(
            "SELECT sealed FROM mail_credentials WHERE account_id=?", (account,)
        ).fetchone()[0]
        s.db.execute("UPDATE sessions SET auth_time=? WHERE id=?", (int(time.time()) - 601, row["id"]))
        s.db.commit()
        denied = client.put(
            "/mail/accounts/" + account + "/credentials",
            headers=headers,
            json={"password": "synthetic-replacement"},
        )
        assert denied.status_code == 403 and denied.json()["code"] == "fresh_mfa_required"
        assert (
            s.db.execute("SELECT sealed FROM mail_credentials WHERE account_id=?", (account,)).fetchone()[0]
            == before
        )
        assert (
            client.put(
                "/mail/accounts/" + str(uuid4()) + "/credentials",
                headers=headers,
                json={"password": "synthetic-replacement"},
            ).status_code
            == 404
        )


def test_new_policy_advertises_only_non_sensitive_rollout_capability(env):
    assert env[1].get("/auth/options").json() == {"remember_me": True}


def test_session_inventory_is_owner_scoped_and_generation_bound(env):
    s, c, idp, life, issue, cfg = env
    alice = issue()
    alice_row, _ = life.admission(alice)
    idp.claims = {**idp.claims, "sub": "second-synthetic-user", "sid": "second-idp-session"}
    bob = issue()
    bob_row, _ = life.admission(bob)
    headers = {"Cookie": SESSION_COOKIE + "=" + bob, "X-EM-Session": bob_row["id"]}
    result = c.get("/auth/sessions", headers=headers)
    assert result.status_code == 200
    assert [r["id"] for r in result.json()["sessions"]] == [bob_row["id"]]
    assert result.json()["sessions"][0]["current"] is True
    assert set(result.json()["sessions"][0]) == {"id", "created", "expires", "current"}
    assert c.get("/auth/sessions", headers={**headers, "X-EM-Session": alice_row["id"]}).status_code == 401
    assert c.get("/auth/sessions").status_code == 401
