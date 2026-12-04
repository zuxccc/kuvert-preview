"""Synthetic control/session tests. Real Keycloak gate is separate, never replaced here."""

import json
import time
from uuid import UUID

import pytest
import httpx

pytest.importorskip("authlib")
from cryptography.fernet import Fernet
from authlib.jose import JsonWebKey, JsonWebToken
from fastapi.testclient import TestClient

from backend.auth.control import ControlStore, PrincipalContext
from backend.auth.oidc import AuthFailure, OIDC, WebConfig
from backend.web_app import SESSION_COOKIE, create_web_app

ORIGIN = "https://localhost:18766"


def claims(subject="synthetic-a"):
    now = int(time.time())
    return {
        "iss": "https://idp.example.test/realms/synthetic",
        "sub": subject,
        "sid": "synthetic-idp-session",
        "aud": "web",
        "nonce": "nonce",
        "acr": "mfa",
        "iat": now,
        "auth_time": now,
        "exp": now + 300,
    }


class FakeOIDC:
    active_calls = 0
    unavailable = False
    inactive = False

    async def active(self, access, subject, sid):
        self.active_calls += 1
        if self.unavailable:
            raise AuthFailure("identity_unavailable", 503)
        if self.inactive:
            raise AuthFailure("session_expired")

    async def revoke_grant(self, refresh):
        if self.unavailable:
            raise AuthFailure("identity_unavailable", 503)


@pytest.fixture
def env(tmp_path):
    key = Fernet.generate_key()
    path = tmp_path / "control" / "identity.sqlite3"
    store = ControlStore(path, key)
    config = WebConfig(ORIGIN, "https://idp.example.test/realms/synthetic", "web", "synthetic-secret")
    fake = FakeOIDC()
    app = create_web_app(config, store, fake)
    with TestClient(app, base_url=ORIGIN) as client:
        yield store, client, fake, path, key
    store.close()


def issue(store, subject="synthetic-a", previous=None):
    return store.issue(
        claims(subject),
        {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "expires_in": 300},
        300,
        previous,
    )


def session(env, subject="synthetic-a"):
    store, client, fake, path, key = env
    raw = issue(store, subject)
    client.cookies.set(SESSION_COOKIE, raw, domain="localhost.local", path="/")
    # httpx's localhost cookie domain policy differs from Chromium; an explicit header models HTTPS transport.
    client.headers["cookie"] = f"{SESSION_COOKIE}={raw}"
    return raw, client.get("/auth/session").json()


def test_profile_stable_uuid_restart_sealed_tokens_and_no_mail_tables(env):
    store, client, fake, path, key = env
    raw = issue(store)
    a = store.lookup(raw)
    b = store.lookup(issue(store))
    assert a["user_id"] == b["user_id"]
    UUID(a["user_id"])
    assert store.lookup(issue(store, "synthetic-b"))["user_id"] != a["user_id"]
    assert not store.db.execute(
        "SELECT name FROM sqlite_master WHERE name IN ('messages','outgoing','drafts')"
    ).fetchall()
    assert b"synthetic-access" not in path.read_bytes()
    assert b"synthetic-refresh" not in path.read_bytes()
    assert raw.encode() not in path.read_bytes()
    reopened = ControlStore(path, key)
    assert reopened.lookup(raw)["user_id"] == a["user_id"]
    reopened.close()


def test_transactions_binding_expiry_and_single_use(env):
    store = env[0]
    store.begin("state", "browser", "nonce", "verifier", now=100)
    assert store.consume("state", "attacker", now=101) is None
    assert store.consume("state", "browser", now=101) == {"nonce": "nonce", "verifier": "verifier"}
    assert store.consume("state", "browser", now=101) is None
    store.begin("state", "browser", "nonce", "verifier", now=100)
    assert store.consume("state", "browser", now=401) is None


def test_rotation_expiry_profile_status_device_and_epoch_revoke(env):
    store = env[0]
    raw = issue(store)
    replacement = issue(store, previous=raw)
    assert store.lookup(raw) is None
    row = store.lookup(replacement)
    store.revoke_device(row["user_id"], row["device_id"])
    assert store.lookup(replacement) is None
    another = issue(store)
    store.revoke_user(store.lookup(another)["user_id"])
    assert store.lookup(another) is None
    raw = issue(store)
    with store.lock, store.db:
        store.db.execute("UPDATE sessions SET expires=0 WHERE token_hash IS NOT NULL")
    assert store.lookup(raw) is None
    with store.lock, store.db:
        store.db.execute("UPDATE users SET status='disabled'")
    with pytest.raises(ValueError):
        issue(store)


def test_principal_no_body_owner_and_no_local_bearer(env):
    store, client, fake, *_ = env
    assert (
        client.get("/auth/session", headers={"Authorization": "Bearer local-M1-capability"}).status_code
        == 401
    )
    raw, current = session(env)
    current_id = current["profile"]["id"]
    other = issue(store, "synthetic-b")
    other_id = store.lookup(other)["user_id"]
    assert client.get("/auth/session", params={"user_id": other_id}).json()["profile"]["id"] == current_id
    assert client.get("/api/accounts").status_code == 404
    context = PrincipalContext(current_id, current["session"]["id"], "device", 1, "mfa", "active")
    with pytest.raises(Exception):
        context.user_id = other_id


def test_csrf_origin_fetch_metadata_and_logout(env):
    store, client, fake, *_ = env
    raw, current = session(env)
    assert client.post("/auth/logout", headers={"Origin": ORIGIN}).status_code == 403
    assert (
        client.post(
            "/auth/logout",
            headers={"Origin": "https://attacker.example", "X-CSRF-Token": current["csrf_token"]},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/auth/logout",
            headers={"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site", "X-CSRF-Token": current["csrf_token"]},
        ).status_code
        == 403
    )
    response = client.post("/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": current["csrf_token"]})
    assert response.status_code == 200
    assert store.lookup(raw) is None
    cookie = response.headers["set-cookie"]
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert client.get("/auth/session").status_code == 401


def test_every_request_revalidates_outage_does_not_extend_and_logout_still_works(env):
    store, client, fake, *_ = env
    raw, current = session(env)
    expiry = store.lookup(raw)["expires"]
    calls = fake.active_calls
    assert client.get("/auth/session").status_code == 200
    assert fake.active_calls == calls + 1
    fake.unavailable = True
    assert client.get("/auth/session").status_code == 503
    assert store.lookup(raw)["expires"] == expiry
    response = client.post("/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": current["csrf_token"]})
    assert response.json() == {"logged_out": True, "provider_revocation_confirmed": False}
    assert store.lookup(raw) is None


def test_inactive_idp_permanently_revokes_local_session(env):
    raw, current = session(env)
    env[2].inactive = True
    assert env[1].get("/auth/session").status_code == 401
    env[2].inactive = False
    assert env[1].get("/auth/session").status_code == 401


def test_revoke_all_is_own_user_only(env):
    store, client, *_ = env
    raw, current = session(env)
    same = issue(store)
    other = issue(store, "synthetic-b")
    response = client.post(
        "/auth/sessions/revoke-all",
        json={"user_id": store.lookup(other)["user_id"]},
        headers={"Origin": ORIGIN, "X-CSRF-Token": current["csrf_token"]},
    )
    assert response.status_code == 200
    assert store.lookup(raw) is None and store.lookup(same) is None
    assert store.lookup(other)


@pytest.fixture
def jwt_key():
    return JsonWebKey.generate_key("RSA", 2048, is_private=True)


def test_signed_claims_validation_and_secret_free_errors(jwt_key):
    cfg = WebConfig(ORIGIN, claims()["iss"], "web", "secret")
    oidc = OIDC(cfg)
    token = JsonWebToken(["RS256"]).encode({"alg": "RS256"}, claims(), jwt_key).decode()
    assert oidc.validate(token, jwt_key.as_dict(), "nonce")["acr"] == "mfa"
    for changes in [
        {"iss": "wrong"},
        {"aud": "wrong"},
        {"nonce": "wrong"},
        {"acr": "basic"},
        {"acr": None},
        {"exp": 1},
        {"sid": ""},
        {"iat": int(time.time()) + 3600},
        {"aud": ["web", "other"], "azp": "other"},
    ]:
        invalid = JsonWebToken(["RS256"]).encode({"alg": "RS256"}, {**claims(), **changes}, jwt_key).decode()
        with pytest.raises(AuthFailure) as e:
            oidc.validate(invalid, jwt_key.as_dict(), "nonce")
        assert invalid not in str(e.value)
    head, body, sig = token.split(".")
    import base64

    body = (
        base64.urlsafe_b64encode(json.dumps({**claims(), "sub": "attacker"}).encode()).rstrip(b"=").decode()
    )
    with pytest.raises(AuthFailure):
        oidc.validate(".".join([head, body, sig]), jwt_key.as_dict(), "nonce")


def test_configuration_never_silently_disables_secure_mode():
    with pytest.raises(ValueError):
        WebConfig("http://localhost:18766", "https://idp.example.test", "web", "secret")
    with pytest.raises(ValueError):
        WebConfig(ORIGIN, "http://localhost:18080/realms/synthetic", "web", "secret")
    with pytest.raises(ValueError):
        WebConfig(
            "https://public.example",
            "http://localhost:18080/realms/synthetic",
            "web",
            "secret",
            local_test=True,
        )
    assert "secret" not in repr(WebConfig(ORIGIN, claims()["iss"], "web", "SECRET-MARKER"))


def test_get_session_rejects_cross_origin_and_scheme_spoofing(env):
    _, client, *_ = env
    session(env)
    assert client.get("/auth/session", headers={"Origin": "https://attacker.example"}).status_code == 403
    assert client.get("/auth/session", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    app = client.app
    with TestClient(app, base_url="http://localhost:18766") as insecure:
        assert insecure.get("/auth/session", headers={"X-Forwarded-Proto": "https"}).status_code == 403


def test_local_revoke_during_introspection_cannot_return_stale_principal(env):
    store, client, fake, *_ = env
    _, current = session(env)

    async def revoke_inflight(*args):
        store.revoke_user(current["profile"]["id"])

    fake.active = revoke_inflight
    assert client.get("/auth/session").status_code == 401


def test_safe_idp_errors_never_echo_provider_payload_or_credentials(env, caplog):
    store, client, *_ = env
    marker = "synthetic-sensitive-marker"

    def response(request):
        return httpx.Response(500, json={"error_description": marker})

    oidc = OIDC(WebConfig(ORIGIN, claims()["iss"], "web", marker), transport=httpx.MockTransport(response))
    app = create_web_app(oidc.config, store, oidc)
    with TestClient(app, base_url=ORIGIN) as web:
        result = web.get("/auth/login")
        assert result.status_code == 503
        assert marker not in result.text and marker not in caplog.text


def test_invalid_callback_cannot_logout_existing_browser_session(env):
    store, client, *_ = env
    raw, current = session(env)
    result = client.get("/auth/callback?state=attacker&code=bogus")
    assert result.status_code == 401
    assert "set-cookie" not in result.headers
    assert store.lookup(raw) is not None
    assert client.get("/auth/session").json()["profile"]["id"] == current["profile"]["id"]


def test_transaction_consume_is_atomic_across_connections(env):
    from concurrent.futures import ThreadPoolExecutor

    store, _, _, path, key = env
    peer = ControlStore(path, key)
    store.begin("single-state", "binding", "nonce", "verifier")
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(lambda db: db.consume("single-state", "binding"), [store, peer]))
        assert sum(row is not None for row in rows) == 1
    finally:
        peer.close()


def test_refresh_id_token_nonce_is_optional_but_present_nonce_must_match(jwt_key):
    cfg = WebConfig(ORIGIN, claims()["iss"], "web", "synthetic-secret")
    oidc = OIDC(cfg)
    value = claims()
    del value["nonce"]
    signed = JsonWebToken(["RS256"]).encode({"alg": "RS256"}, value, jwt_key).decode()
    with pytest.raises(AuthFailure):
        oidc.validate(signed, jwt_key.as_dict(), "nonce")
    assert oidc.validate(signed, jwt_key.as_dict(), "nonce", refresh=True)["acr"] == "mfa"
    signed = JsonWebToken(["RS256"]).encode({"alg": "RS256"}, {**value, "nonce": "wrong"}, jwt_key).decode()
    with pytest.raises(AuthFailure):
        oidc.validate(signed, jwt_key.as_dict(), "nonce", refresh=True)


def test_legacy_policy_does_not_offer_false_remember_me(env):
    assert env[1].get("/auth/options").json() == {"remember_me": False}
