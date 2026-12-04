"""N4 synthetic registry, proof, vault and native workspace boundaries. No provider IO."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time

from cryptography.fernet import Fernet
import pytest

from backend.auth.control import ControlStore, digest
from backend.auth.devices import Devices, public_jwk
from backend.auth.native import NativeClient, NativeIdentity, ProfileVault, public_origin
from backend.auth.oidc import AuthFailure
from backend.desktop import PipeAPI, WorkspaceLock
from backend.desktop_workspace import DesktopHost, owner_key
from backend.storage import Store
from test_backend import FakeSecrets, FakeProvider


def claims(subject="alice"):
    now = int(time.time())
    return dict(
        iss="https://idp.example.test/realms/test",
        sub=subject,
        sid="synthetic-sid-" + subject,
        auth_time=now,
        exp=now + 300,
        acr="mfa",
        preferred_username=subject,
    )


class MemoryOS:
    """Injected synthetic OS backend, never a runtime fallback."""

    def __init__(self):
        self.rows = {}
        self.fail = False

    def get_password(self, service, name):
        return self.rows.get((service, name))

    def set_password(self, service, name, value):
        assert len(value.encode("utf-16-le")) <= 2560
        if self.fail:
            raise RuntimeError("synthetic vault failure")
        self.rows[service, name] = value

    def delete_password(self, service, name):
        self.rows.pop((service, name), None)


@pytest.fixture
def registry(tmp_path):
    store = ControlStore(tmp_path / "control.sqlite3", Fernet.generate_key())
    yield Devices(store)
    store.db.close()


def native_registration(registry, who="alice", vault=None):
    vault = vault or ProfileVault(MemoryOS())
    pem = vault.device_key("https://profile.example.test", claims(who)["iss"])
    from authlib.jose import JsonWebKey

    key = JsonWebKey.import_key(pem.encode()).as_dict(is_private=False)
    key = {k: key[k] for k in ["kty", "crv", "x", "y"]}
    _, binding = public_jwk(key)
    nonce = registry.challenge(binding)
    user, device = registry.register(claims(who), binding, "desktop", "Synthetic Windows", key, nonce)
    return user, device, pem, key, binding


def test_quota_atomic_across_independent_connections(tmp_path):
    key = Fernet.generate_key()
    stores = [ControlStore(tmp_path / "shared.sqlite3", key) for _ in range(5)]
    registries = [Devices(s) for s in stores]
    barrier = threading.Barrier(5)

    def attempt(i):
        barrier.wait()
        try:
            return registries[i].register(claims(), digest(str(i)), "web", "Browser")[1]
        except AuthFailure as error:
            return error.code

    try:
        with ThreadPoolExecutor(5) as pool:
            results = list(pool.map(attempt, range(5)))
        assert results.count("device_limit") == 1
        assert (
            stores[0]
            .db.execute("SELECT count(*) FROM device_registrations WHERE slot IS NOT NULL")
            .fetchone()[0]
            == 4
        )
        assert registries[0].register(claims("bob"), digest("bob"), "web", "Bob")
    finally:
        for store in stores:
            store.db.close()


def test_binding_reuse_revoke_tombstone_and_owner(registry):
    user, device = registry.register(claims(), digest("binding"), "web", "Browser")
    assert registry.register(claims(), digest("binding"), "web", "Browser") == (user, device)
    bob, other = registry.register(claims("bob"), digest("binding"), "web", "Browser")
    with pytest.raises(AuthFailure, match="resource_not_found"):
        registry.revoke(user, other, device)
    with pytest.raises(AuthFailure, match="confirm_current_device"):
        registry.revoke(user, device, device)
    registry.revoke(user, device, device, True)
    with pytest.raises(AuthFailure, match="device_revoked"):
        registry.register(claims(), digest("binding"), "web", "Browser")
    assert registry.listing(bob, other)["devices"][0]["id"] == other
    assert (
        registry.store.db.execute("SELECT slot FROM device_registrations WHERE id=?", (device,)).fetchone()[0]
        is None
    )


def test_web_cookie_possession_required(registry):
    user, device = registry.register(claims(), digest("secret-binding"), "web", "Browser")
    row = {"device_id": device, "user_id": user}
    registry.require_web(row, "secret-binding")
    for raw in [None, "", device, "forged"]:
        with pytest.raises(AuthFailure):
            registry.require_web(row, raw)


def test_native_proof_replay_wrong_key_and_cross_user(registry):
    user, device, pem, key, binding = native_registration(registry)
    client = NativeClient("https://profile.example.test")
    state = {"private_key": pem}
    token = client.proof(state, "GET", "/identity/native/devices", "synthetic-access")
    registry.proof(token, key, "GET", client.server + "/identity/native/devices", "synthetic-access")
    for credential, url in [
        ("synthetic-access", "/identity/native/devices"),
        ("wrong-access", "/identity/native/devices"),
        ("synthetic-access", "/identity/native/mailboxes"),
    ]:
        with pytest.raises(AuthFailure, match="invalid_device_proof"):
            registry.proof(token, key, "GET", client.server + url, credential)
    assert registry.native_session(claims(), device)["user_id"] == user
    with pytest.raises(AuthFailure):
        registry.native_session(claims("bob"), device)
    registry.revoke(user, device, "other")
    with pytest.raises(AuthFailure):
        registry.native_session(claims(), device)
    with pytest.raises(AuthFailure):
        registry.register(claims(), binding, "desktop", "Desktop", key, registry.challenge(binding))


def test_native_challenge_one_use_and_real_freshness(registry):
    user, device, pem, key, binding = native_registration(registry)
    nonce = registry.challenge(binding)
    old = claims() | {"auth_time": int(time.time()) - 601}
    with pytest.raises(AuthFailure, match="fresh_mfa_required"):
        registry.register(old, binding, "desktop", "Desktop", key, nonce)
    registry.register(claims(), binding, "desktop", "Desktop", key, nonce)
    with pytest.raises(AuthFailure, match="fresh_mfa_required"):
        registry.register(claims(), binding, "desktop", "Desktop", key, nonce)
    with registry.store.db:
        registry.store.db.execute("UPDATE users SET epoch=epoch+1 WHERE id=?", (user,))
    with pytest.raises(AuthFailure):
        registry.native_session(claims(), device)


def test_private_or_non_p256_registration_key_rejected():
    for value in [
        {},
        {"kty": "oct", "k": "secret"},
        {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "private"},
    ]:
        with pytest.raises(AuthFailure):
            public_jwk(value)


def test_vault_chunks_atomic_failure_corruption_no_plaintext_fallback():
    backend = MemoryOS()
    vault = ProfileVault(backend)
    value = {"tokens": {"access_token": "synthetic-" * 1800}, "username": "Пользователь"}
    vault.write(value)
    assert vault.read() == value
    backend.fail = True
    with pytest.raises(AuthFailure):
        vault.write({"new": "session"})
    assert vault.read() == value
    backend.fail = False
    pointer = json.loads(backend.rows[vault.SERVICE, "active"])
    backend.rows[vault.SERVICE, pointer["generation"] + ":0"] = "corrupt"
    with pytest.raises(AuthFailure):
        vault.read()
    unavailable = ProfileVault(backend)
    unavailable.backend = None
    with pytest.raises(AuthFailure):
        unavailable.write(value)


def test_device_key_stable_across_logout_explicit_new_registration():
    vault = ProfileVault(MemoryOS())
    first = vault.device_key("https://profile.example.test", claims()["iss"])
    vault.clear()
    assert vault.device_key("https://profile.example.test", claims()["iss"]) == first
    assert vault.device_key("https://profile.example.test", claims()["iss"], True) != first


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:1234",
        "https://user:password@example.test",
        "https://example.test/path",
        "https://example.test?token=x",
    ],
)
def test_native_profile_tls_and_origin_required(url):
    with pytest.raises(AuthFailure):
        public_origin(url)


def test_native_uncertain_refresh_not_retried_after_restart():
    vault = ProfileVault(MemoryOS())
    state = cached_native_state() | {"refreshing": True}
    vault.write(state)
    identity = NativeIdentity(vault)
    assert identity.state["requires_login"] is True
    assert "tokens" not in vault.read()
    assert "private_key" not in vault.read()
    assert identity.safe_status()["error"] == "signin_required"


def test_workspace_binding_no_copy_restart_and_stale_generation(tmp_path):
    async def run():
        vault = ProfileVault(MemoryOS())
        identity = NativeIdentity(vault)

        async def check(*args):
            return {}

        identity.call = check

        def factory(root, secret):
            return PipeAPI(
                Store(root / "mail.sqlite3"), secret_store=FakeSecrets(), provider_factory=FakeProvider
            )

        root = tmp_path / "Пользователь" / "mail"
        host = DesktopHost(root, identity, factory)
        await host.start()
        original = host.api.app.state.store.add_account("same@yandex.ru")
        state = {
            "claims": claims(),
            "profile": {"id": "profile-alice", "username": "alice"},
            "device_id": "device-alice",
            "server": "https://profile.example.test",
        }
        identity.state = state
        vault.write(state)
        await host.switch(state)
        assert host.api.app.state.store.accounts() == []
        result = await host.request(
            {
                "path": "/identity/bind-original",
                "method": "POST",
                "body": json.dumps({"confirm": True, "expected_generation": 1}),
            }
        )
        assert result["status"] == 200
        assert host.scope == "legacy-local"
        assert host.api.app.state.store.accounts()[0]["id"] == original["id"]
        assert host.index["original_owner"] == owner_key(state)
        assert not list((root / "profiles").rglob("*.eml"))
        await host.switch(None)
        assert host.scope == "local-unbound"
        assert host.api.app.state.store.accounts() == []
        assert (await host.request({"path": "/accounts", "workspace_generation": 2}))["status"] == 409
        bob = state | {"claims": claims("bob")}
        await host.switch(bob)
        assert host.api.app.state.store.accounts() == []
        host.api.app.state.store.add_account("same@yandex.ru")
        await host.close()
        identity.state = state
        again = DesktopHost(root, identity, factory)
        await again.start()
        assert again.api.app.state.store.accounts()[0]["id"] == original["id"]
        with pytest.raises(RuntimeError, match="already_open"):
            WorkspaceLock(root)
        await again.close()
        reopened = WorkspaceLock(root)
        reopened.close()

    asyncio.run(run())


def cached_native_state():
    return {
        "server": "https://profile.example.test",
        "metadata": {"issuer": claims()["iss"], "client_id": "native"},
        "claims": claims(),
        "profile": {"id": "alice-profile", "username": "alice"},
        "device_id": "alice-device",
        "private_key": "synthetic",
        "tokens": {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh"},
        "nonce": "nonce",
        "online": True,
    }


def test_native_unknown_refresh_discards_credentials_but_keeps_offline_owner():
    async def run():
        vault = ProfileVault(MemoryOS())
        state = cached_native_state()
        state["claims"]["exp"] = 0
        vault.write(state)
        calls = []

        class Client:
            async def refresh(self, snapshot):
                calls.append("refresh")
                assert vault.read()["refreshing"] is True
                raise AuthFailure("identity_unavailable", 503)

        identity = NativeIdentity(vault, client_factory=lambda server: Client())
        with pytest.raises(AuthFailure):
            await identity.call("GET", "/identity/native/session")
        assert owner_key(identity.state) == owner_key(state)
        assert identity.state["requires_login"] and "tokens" not in identity.state
        restored = NativeIdentity(vault, client_factory=lambda server: Client())
        with pytest.raises(AuthFailure, match="signin_required"):
            await restored.call("GET", "/identity/native/session")
        assert calls == ["refresh"]

    asyncio.run(run())


def test_native_parallel_calls_serialize_refresh_without_advancing_mfa():
    async def run():
        vault = ProfileVault(MemoryOS())
        state = cached_native_state()
        state["claims"]["exp"] = 0
        vault.write(state)
        calls = []

        class Client:
            async def refresh(self, snapshot):
                calls.append("refresh")
                await asyncio.sleep(0.01)
                return snapshot["claims"] | {"exp": int(time.time()) + 300}, {
                    "access_token": "new",
                    "refresh_token": "rotated",
                }

            async def profile_request(self, snapshot, *args):
                assert snapshot["tokens"]["refresh_token"] == "rotated"
                return {"device_id": snapshot["device_id"]}

        identity = NativeIdentity(vault, client_factory=lambda server: Client())
        await asyncio.gather(*(identity.call("GET", "/identity/native/session") for _ in range(3)))
        assert calls == ["refresh"]
        assert identity.state["claims"]["auth_time"] == state["claims"]["auth_time"]
        assert vault.read()["refreshing"] is False

    asyncio.run(run())


def test_fresh_mfa_refusal_does_not_destroy_other_profile_operations():
    async def run():
        vault = ProfileVault(MemoryOS())
        vault.write(cached_native_state())

        class Client:
            async def profile_request(self, *args):
                raise AuthFailure("fresh_mfa_required", 403)

        identity = NativeIdentity(vault, client_factory=lambda server: Client())
        with pytest.raises(AuthFailure):
            await identity.call("POST", "/identity/native/devices/revoke", {})
        assert identity.state["tokens"]["refresh_token"] == "synthetic-refresh"

    asyncio.run(run())


def test_invalid_workspace_index_releases_global_lock(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "workspace-bindings.json").write_text(
        '{"original_owner":"forged","profile_login_disabled":false}'
    )
    with pytest.raises(RuntimeError, match="invalid_workspace_bindings"):
        DesktopHost(root, NativeIdentity(ProfileVault(MemoryOS())))
    lock = WorkspaceLock(root)
    lock.close()


def test_native_logout_attempts_idp_revoke_even_when_profile_backend_is_down():
    async def run():
        vault = ProfileVault(MemoryOS())
        vault.write(cached_native_state())
        attempts = []

        class Client:
            async def profile_request(self, *args):
                attempts.append("profile")
                raise AuthFailure("identity_unavailable", 503)

            async def revoke(self, *args):
                attempts.append("idp")

        identity = NativeIdentity(vault, client_factory=lambda server: Client())
        assert await identity.logout() is False
        assert attempts == ["profile", "idp"]
        assert identity.state is None and vault.read() == {"logged_out": True}

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault", [None, "issuer", "audience", "azp", "acr", "expiry", "signature", "inactive", "amr", "nonce"]
)
def test_native_token_contract_rejects_invalid_claims_and_live_state(fault):
    from authlib.jose import JsonWebKey, JsonWebToken
    from cryptography.hazmat.primitives.asymmetric import rsa
    from backend.auth.device_routes import NativeVerifier
    from backend.auth.oidc import WebConfig

    from cryptography.hazmat.primitives import serialization

    def signing_key():
        return JsonWebKey.import_key(
            rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            ),
            {"kid": "synthetic"},
        )

    key = signing_key()
    public = key.as_dict(is_private=False)
    config = WebConfig(
        "https://profile.example.test",
        claims()["iss"],
        "web",
        "synthetic-secret",
        trusted_devices=True,
        native_client_id="native",
    )
    access = claims() | {"aud": "web", "azp": "native", "iat": int(time.time()), "amr": ["pwd", "otp"]}
    changes = {
        "issuer": {"iss": "https://foreign.example.test"},
        "audience": {"aud": "foreign"},
        "azp": {"azp": "other"},
        "acr": {"acr": "basic"},
        "expiry": {"exp": int(time.time()) - 1},
    }
    access.update(changes.get(fault, {}))
    signing = signing_key() if fault == "signature" else key
    token = JsonWebToken(["RS256"]).encode({"alg": "RS256", "kid": "synthetic"}, access, signing).decode()
    identity = claims() | {
        "aud": "native",
        "azp": "native",
        "iat": int(time.time()),
        "nonce": "challenge",
        "amr": ["pwd", "otp"],
    }
    if fault == "amr":
        identity.pop("amr")
    if fault == "nonce":
        identity["nonce"] = "other"
    id_token = JsonWebToken(["RS256"]).encode({"alg": "RS256", "kid": "synthetic"}, identity, key).decode()

    class Protocol:
        async def discovery(self):
            return {
                "jwks_uri": "https://idp.example.test/certs",
                "introspection_endpoint": "https://idp.example.test/introspect",
            }

        async def _request(self, method, path, **kwargs):
            if method == "GET":
                return {"keys": [public]}
            return access | {"active": fault != "inactive", "client_id": "native"}

    async def run():
        verifier = NativeVerifier(config, Protocol())
        if fault:
            with pytest.raises(AuthFailure):
                await verifier.admission(token, id_token, "challenge")
        else:
            assert (await verifier.admission(token, id_token, "challenge"))["sub"] == "alice"

    asyncio.run(run())


def test_device_rollout_revokes_unbound_sessions_without_changing_profile(tmp_path):
    store = ControlStore(tmp_path / "control.sqlite3", Fernet.generate_key())
    try:
        raw = store.issue(
            claims(),
            {"access_token": "synthetic", "refresh_token": "synthetic-refresh", "expires_in": 300},
            300,
        )
        original = store.lookup(raw)["user_id"]
        Devices(store)
        assert store.lookup(raw) is None
        assert store.db.execute("SELECT id FROM users").fetchone()[0] == original
        assert store.db.execute("SELECT sealed FROM sessions").fetchone()[0] == ""
    finally:
        store.close()


@pytest.mark.parametrize("value", [["not-a-profile"], {"claims": {}}, {"refreshing": True, "tokens": {}}])
def test_corrupt_vault_shape_does_not_prevent_anonymous_local_start(value, tmp_path):
    vault = ProfileVault(MemoryOS())
    vault.write(value)
    identity = NativeIdentity(vault)
    assert identity.state is None
    assert identity.error == "profile_vault_unavailable"

    async def run():
        host = DesktopHost(
            tmp_path / "mail",
            identity,
            lambda root, secret: PipeAPI(
                Store(root / "mail.sqlite3"), secret_store=FakeSecrets(), provider_factory=FakeProvider
            ),
        )
        await host.start()
        assert host.status()["mode"] == "local"
        await host.close()

    asyncio.run(run())


def test_failed_new_login_cannot_activate_an_older_candidate():
    async def run():
        class Client:
            async def configure(self):
                raise AuthFailure("identity_unavailable", 503)

        identity = NativeIdentity(ProfileVault(MemoryOS()), client_factory=lambda server: Client())
        identity.pending = cached_native_state()
        identity.login = {"status": "complete", "generation": "old"}
        with pytest.raises(AuthFailure):
            await identity.begin("https://profile.example.test")
        assert identity.pending is None
        with pytest.raises(AuthFailure, match="signin_required"):
            await identity.activate_pending()

    asyncio.run(run())


def test_failed_workspace_switch_never_serves_previous_owner_under_new_generation(tmp_path):
    async def run():
        identity = NativeIdentity(ProfileVault(MemoryOS()))
        host = DesktopHost(
            tmp_path / "mail",
            identity,
            lambda root, secret: PipeAPI(
                Store(root / "mail.sqlite3"), secret_store=FakeSecrets(), provider_factory=FakeProvider
            ),
        )
        await host.start()
        host.api.app.state.store.add_account("alice@yandex.ru")
        close = host.close_workspace

        async def blocked_drain():
            raise RuntimeError("workspace_worker_not_stopped")

        host.close_workspace = blocked_drain
        identity.state = cached_native_state() | {"claims": claims("bob")}
        with pytest.raises(RuntimeError, match="not_stopped"):
            await host.switch(identity.state)
        assert (await host.request({"path": "/accounts", "workspace_generation": host.generation}))[
            "status"
        ] == 503
        assert host.status()["workspace_ready"] is False
        host.close_workspace = close
        await host.close()

    asyncio.run(run())


def test_restored_profile_requires_explicit_integer_generation_even_when_zero(tmp_path):
    async def run():
        vault = ProfileVault(MemoryOS())
        vault.write(cached_native_state())
        host = DesktopHost(
            tmp_path / "mail",
            NativeIdentity(vault),
            lambda root, secret: PipeAPI(
                Store(root / "mail.sqlite3"), secret_store=FakeSecrets(), provider_factory=FakeProvider
            ),
        )
        await host.start()
        assert (await host.request({"path": "/accounts"}))["status"] == 409
        assert (await host.request({"path": "/accounts", "workspace_generation": False}))["status"] == 409
        assert (await host.request({"path": "/accounts", "workspace_generation": 0}))["status"] == 200
        await host.close()

    asyncio.run(run())


def test_metadata_api_strict_consent_clear_and_cross_user_isolation(registry, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from fastapi.responses import JSONResponse
    from backend.auth.device_routes import NativeVerifier, mount
    from backend.auth.oidc import WebConfig

    holder = {"claims": claims()}

    async def verified(self, raw):
        assert raw == "synthetic-access"
        return holder["claims"]

    monkeypatch.setattr(NativeVerifier, "access", verified)
    config = WebConfig(
        "https://profile.example.test",
        claims()["iss"],
        "web",
        "synthetic",
        trusted_devices=True,
        native_client_id="native",
    )
    app = FastAPI()

    @app.exception_handler(AuthFailure)
    async def fail(request, error):
        return JSONResponse({"code": error.code}, status_code=error.status)

    mount(app, config, registry.store, None, registry, None, None)
    alice = native_registration(registry)
    bob = native_registration(registry, "bob")
    proof = NativeClient(config.origin)
    with TestClient(app, base_url=config.origin) as client:

        def call(who, device, path, data=None, age=0):
            holder["claims"] = claims(who)
            holder["claims"]["auth_time"] -= age
            method = "GET" if data is None else "POST"
            headers = {
                "Authorization": "Bearer synthetic-access",
                "X-EM-Device": device[1],
                "DPoP": proof.proof({"private_key": device[2]}, method, path, "synthetic-access"),
            }
            return client.request(
                method, path, headers=headers, **({"json": data} if data is not None else {})
            )

        path = "/identity/native/mailboxes"
        payload = {"consent": True, "accounts": [{"email": "same@yandex.ru", "provider": "yandex"}]}
        assert call("alice", alice, path, payload).status_code == 200
        assert call("bob", bob, path, payload).status_code == 200
        assert call("alice", alice, path, payload | {"password": "synthetic-private"}).status_code == 422
        assert call("alice", alice, path + "/clear", {"confirm": 1}).status_code == 403
        assert call("alice", alice, path + "/clear", {"confirm": True}).status_code == 200
        assert call("alice", alice, path).json() == {"accounts": []}
        rows = call("bob", bob, path).json()["accounts"]
        assert len(rows) == 1
        assert set(rows[0]) == {"id", "email", "provider", "credential_state"}
        assert rows[0]["credential_state"] == "requires_connection"
        assert call("alice", bob, path).status_code == 401
        assert (
            call(
                "alice", alice, "/identity/native/devices/revoke", {"device_id": bob[1]}, age=601
            ).status_code
            == 403
        )  # old signed auth_time cannot inherit a newer registry's freshness


@pytest.mark.parametrize(
    "status,confirmed", [(204, True), (404, True), (401, False), (403, False), (500, False)]
)
def test_idp_session_delete_is_idempotent_but_never_hides_authorization_or_outage(status, confirmed):
    import httpx
    from backend.auth.device_routes import NativeVerifier
    from backend.auth.oidc import WebConfig, OIDC

    config = WebConfig(
        "https://profile.example.test",
        claims()["iss"],
        "web",
        "synthetic",
        trusted_devices=True,
        native_client_id="native",
        device_revoker_id="revoker",
        device_revoker_secret="synthetic-revoker",
    )

    def response(request):
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "synthetic-service-access"})
        assert request.method == "DELETE" and request.url.path.endswith("/sessions/synthetic-session")
        return httpx.Response(status)

    async def run():
        verifier = NativeVerifier(config, OIDC(config, httpx.MockTransport(response)))
        assert await verifier.revoke_sessions(["synthetic-session"]) is confirmed

    asyncio.run(run())
