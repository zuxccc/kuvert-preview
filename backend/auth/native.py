"""Public native OIDC client. OS vault only; external browser + one-use loopback callback."""

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import secrets
import ssl
import socket
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.jose import JsonWebKey, JsonWebToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
import httpx

from .devices import digest_b64
from .oidc import AuthFailure, OIDC
from ..secrets import SecretStore


class ProfileVault:
    """Atomic generation pointer; chunks fit Windows Credential Manager UTF-16 blobs."""

    SERVICE = "email-messenger-profile"

    def __init__(self, backend=None):
        self.backend = backend if backend is not None else SecretStore()._backend
        self.lock = threading.RLock()

    def read(self):
        if self.backend is None:
            return None
        with self.lock:
            try:
                pointer = self.backend.get_password(self.SERVICE, "active")
                if not pointer:
                    return None
                value = json.loads(pointer)
                if (
                    not isinstance(value["count"], int)
                    or not 1 <= value["count"] <= 80
                    or len(value["generation"]) != 32
                ):
                    raise ValueError()
                chunks = [
                    self.backend.get_password(self.SERVICE, value["generation"] + ":" + str(i))
                    for i in range(value["count"])
                ]
                raw = "".join(chunks)
                if hashlib.sha256(raw.encode()).hexdigest() != value["sha256"]:
                    raise ValueError()
                return json.loads(raw)
            except Exception:
                raise AuthFailure("profile_vault_unavailable", 503) from None

    def write(self, value):
        if self.backend is None:
            raise AuthFailure("profile_vault_unavailable", 503)
        with self.lock:
            try:
                old = self.backend.get_password(self.SERVICE, "active")
            except Exception:
                raise AuthFailure("profile_vault_unavailable", 503) from None
            raw = json.dumps(value, ensure_ascii=True)
            if len(raw) > 80000:
                raise AuthFailure("profile_vault_unavailable", 503)
            generation = secrets.token_hex(16)
            chunks = [raw[i : i + 1000] for i in range(0, len(raw), 1000)]
            try:
                for i, chunk in enumerate(chunks):
                    self.backend.set_password(self.SERVICE, generation + ":" + str(i), chunk)
                pointer = {
                    "generation": generation,
                    "count": len(chunks),
                    "sha256": hashlib.sha256(raw.encode()).hexdigest(),
                }
                self.backend.set_password(self.SERVICE, "active", json.dumps(pointer))
            except Exception:
                raise AuthFailure("profile_vault_unavailable", 503) from None
            if old:
                try:
                    previous = json.loads(old)
                    for i in range(min(previous["count"], 80)):
                        self.backend.delete_password(self.SERVICE, previous["generation"] + ":" + str(i))
                except Exception:
                    pass  # old unreachable chunks contain OS-protected data, never plaintext fallback

    def device_key(self, server, issuer, replace_key=False):
        if self.backend is None:
            raise AuthFailure("profile_vault_unavailable", 503)
        identifier = hashlib.sha256((server + "\0" + issuer).encode()).hexdigest()
        try:
            value = (
                None
                if replace_key
                else self.backend.get_password("email-messenger-profile-device", identifier)
            )
            if not value:
                key = ec.generate_private_key(ec.SECP256R1())
                value = key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ).decode()
                self.backend.set_password("email-messenger-profile-device", identifier, value)
            key = serialization.load_pem_private_key(value.encode(), password=None)
            if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
                raise ValueError()
            return value
        except Exception:
            raise AuthFailure("profile_vault_unavailable", 503) from None

    def clear(self):
        self.write({"logged_out": True})


def public_origin(value):
    if not isinstance(value, str) or len(value) > 2048:
        raise AuthFailure("invalid_profile_server", 422)
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        raise AuthFailure("invalid_profile_server", 422)
    return value.rstrip("/")


class NativeClient:
    """No Mail Core import, mail routes, provider credentials or body upload interface."""

    def __init__(self, server, ca_file=None, transport=None):
        self.server = public_origin(server)
        self.transport = transport
        self.tls = ssl.create_default_context(cafile=ca_file)
        self.metadata = None

    async def request(self, method, path, **kwargs):
        # Callers construct only fixed IdP/profile endpoints, never an untrusted redirect target.
        url = path if path.startswith("https://") else self.server + path
        try:
            async with httpx.AsyncClient(
                verify=self.tls, transport=self.transport, trust_env=False, follow_redirects=False, timeout=8
            ) as client:
                response = await client.request(method, url, **kwargs)
                if response.status_code >= 500:
                    raise AuthFailure("identity_unavailable", 503)
                if not response.is_success:
                    code = (
                        response.json().get("code")
                        if response.headers.get("content-type", "").startswith("application/json")
                        else None
                    )
                    raise AuthFailure(
                        code
                        if code
                        in {
                            "device_revoked",
                            "device_limit",
                            "fresh_mfa_required",
                            "session_expired",
                            "invalid_device_proof",
                        }
                        else "authentication_failed",
                        response.status_code,
                    )
                return response.json() if response.content else {}
        except AuthFailure:
            raise
        except Exception:
            raise AuthFailure("identity_unavailable", 503) from None

    async def configure(self):
        value = await self.request("GET", "/identity/config")
        issuer = value.get("issuer", "")
        url = urlsplit(issuer)
        if (
            value.get("origin") != self.server
            or url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or issuer.endswith("/")
            or not value.get("client_id")
        ):
            raise AuthFailure("invalid_profile_server")
        self.metadata = value
        # Keycloak endpoints are constructed from the configured issuer, not arbitrary discovery links.
        discovery = await self.request("GET", issuer + "/.well-known/openid-configuration")
        if discovery.get("issuer") != issuer:
            raise AuthFailure()
        for key, suffix in [
            ("authorization_endpoint", "auth"),
            ("token_endpoint", "token"),
            ("jwks_uri", "certs"),
            ("revocation_endpoint", "revoke"),
        ]:
            if discovery.get(key) != issuer + "/protocol/openid-connect/" + suffix:
                raise AuthFailure()
        return value

    def proof(self, state, method, path, access):
        key = JsonWebKey.import_key(state["private_key"].encode())
        public = key.as_dict(is_private=False)
        # kid is optional metadata; server stores a minimal public P-256 JWK.
        public = {k: public[k] for k in ["kty", "crv", "x", "y"]}
        return (
            JsonWebToken(["ES256"])
            .encode(
                {"alg": "ES256", "typ": "dpop+jwt", "jwk": public},
                {
                    "htm": method,
                    "htu": self.server + path,
                    "ath": digest_b64(access),
                    "iat": int(time.time()),
                    "jti": str(uuid4()),
                },
                key,
            )
            .decode()
        )

    async def profile_request(self, state, method, path, body=None):
        if path not in {
            "/identity/native/admit",
            "/identity/native/session",
            "/identity/native/devices",
            "/identity/native/devices/revoke",
            "/identity/native/logout",
            "/identity/native/mailboxes",
            "/identity/native/mailboxes/clear",
        }:
            raise AuthFailure("profile_endpoint_forbidden", 403)
        access = state["tokens"]["access_token"]
        headers = {"Authorization": "Bearer " + access, "DPoP": self.proof(state, method, path, access)}
        if state.get("device_id"):
            headers["X-EM-Device"] = state["device_id"]
        return await self.request(
            method, path, headers=headers, **({"json": body} if body is not None else {})
        )

    def validate(self, token, jwks, nonce, refresh=False):
        from types import SimpleNamespace

        verifier = OIDC(SimpleNamespace(issuer=self.metadata["issuer"], client_id=self.metadata["client_id"]))
        return verifier.validate(token, jwks, nonce, refresh=refresh)

    async def exchange(self, code, verifier, nonce, redirect):
        try:
            async with AsyncOAuth2Client(
                self.metadata["client_id"],
                redirect_uri=redirect,
                scope="openid profile",
                token_endpoint_auth_method="none",
                verify=self.tls,
                transport=self.transport,
                trust_env=False,
                timeout=8,
            ) as client:
                tokens = await client.fetch_token(
                    self.metadata["issuer"] + "/protocol/openid-connect/token",
                    code=code,
                    code_verifier=verifier,
                    grant_type="authorization_code",
                )
            jwks = await self.request("GET", self.metadata["issuer"] + "/protocol/openid-connect/certs")
            claims = self.validate(tokens["id_token"], jwks, nonce)
            if not tokens.get("refresh_token") or not tokens.get("access_token"):
                raise AuthFailure()
            return claims, tokens
        except AuthFailure:
            raise
        except Exception:
            raise AuthFailure() from None

    async def refresh(self, state):
        tokens = await self.request(
            "POST",
            self.metadata["issuer"] + "/protocol/openid-connect/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": state["tokens"]["refresh_token"],
                "client_id": self.metadata["client_id"],
            },
        )
        jwks = await self.request("GET", self.metadata["issuer"] + "/protocol/openid-connect/certs")
        claims = self.validate(tokens.get("id_token", ""), jwks, state["nonce"], refresh=True)
        if any(
            claims.get(k) != state["claims"].get(k) for k in ["sub", "iss", "sid", "auth_time"]
        ) or not tokens.get("refresh_token"):
            raise AuthFailure()
        return claims, tokens

    async def revoke(self, state):
        await self.request(
            "POST",
            self.metadata["issuer"] + "/protocol/openid-connect/revoke",
            data={
                "client_id": self.metadata["client_id"],
                "token": state["tokens"]["refresh_token"],
                "token_type_hint": "refresh_token",
            },
        )


class NativeIdentity:
    def __init__(self, vault=None, ca_file=None, client_factory=None):
        self.vault = vault or ProfileVault()
        self.ca_file = ca_file
        self.client_factory = client_factory or (lambda server: NativeClient(server, ca_file))
        self.lock = threading.RLock()
        self.state = None
        self.pending = None
        self.operations = asyncio.Lock()
        self.login = None
        self.listener = None
        self.error = None
        try:
            cached = self.vault.read()
            if cached and (not isinstance(cached, dict) or not cached.get("logged_out")):
                self.validate_cached(cached)
                # Refresh consumption was persisted before network I/O. Never retry it after crash.
                if cached.get("refreshing"):
                    cached = self.offline_admission(cached)
                    self.vault.write(cached)
                    self.state = cached
                    self.error = "signin_required"
                else:
                    cached["online"] = False
                    self.state = cached
        except AuthFailure:
            self.error = "profile_vault_unavailable"

    @staticmethod
    def validate_cached(value):
        try:
            if not isinstance(value, dict):
                raise ValueError()
            public_origin(value["server"])
            claims, profile = value["claims"], value["profile"]
            if (
                not isinstance(claims, dict)
                or not isinstance(profile, dict)
                or urlsplit(claims["iss"]).scheme != "https"
                or not isinstance(claims["sub"], str)
                or not 1 <= len(claims["sub"]) <= 256
                or not isinstance(profile["id"], str)
                or not 1 <= len(profile["id"]) <= 128
                or not isinstance(value["device_id"], str)
                or not 1 <= len(value["device_id"]) <= 128
            ):
                raise ValueError()
        except Exception:
            raise AuthFailure("profile_vault_unavailable", 503) from None

    @staticmethod
    def offline_admission(state):
        # Retain only OS-protected local ownership; never re-use consumed/revoked credentials.
        return {k: v for k, v in state.items() if k not in {"tokens", "private_key"}} | {
            "online": False,
            "refreshing": False,
            "requires_login": True,
        }

    def safe_status(self):
        with self.lock:
            state = self.state
            return {
                "profile": state.get("profile") if state else None,
                "pending_profile": self.pending.get("profile") if self.pending else None,
                "device_id": state.get("device_id") if state else None,
                "server": state.get("server") if state else None,
                "login_state": self.login.get("status") if self.login else None,
                "error": self.error,
                "secure_storage": self.vault.backend is not None,
                "verified": bool(state and state.get("online")),
            }

    async def begin(self, server, label="Desktop", new_device=False):
        if self.vault.backend is None:
            raise AuthFailure("profile_vault_unavailable", 503)
        with self.lock:
            if self.login and self.login["status"] in {"waiting", "finishing"}:
                raise AuthFailure("login_in_progress", 409)
            self.pending = None  # a new/failed login may never activate an older candidate
        client = self.client_factory(server)
        metadata = await client.configure()
        server = client.server
        pem = self.vault.device_key(server, metadata["issuer"], replace_key=new_device)
        key = JsonWebKey.import_key(pem.encode()).as_dict(is_private=False)
        public = {k: key[k] for k in ["kty", "crv", "x", "y"]}
        challenge = await client.request("POST", "/identity/native/challenge", json={"public_key": public})
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        generation = secrets.token_hex(16)
        owner = self

        class Callback(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                expected = owner.login
                if (
                    not expected
                    or parsed.path != "/oidc/callback"
                    or self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"
                    or query.get("state") != [state]
                    or len(self.path) > 8192
                ):
                    self.send_error(400)
                    return
                with owner.lock:
                    if (
                        not owner.login
                        or owner.login["generation"] != generation
                        or owner.login["status"] != "waiting"
                    ):
                        self.send_error(400)
                        return
                    owner.login["status"] = "finishing"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(
                    "Вернитесь в Email Messenger. Результат входа показан в приложении.".encode()
                )
                tokens = None
                try:
                    if (
                        query.get("iss", [metadata["issuer"]]) != [metadata["issuer"]]
                        or "error" in query
                        or len(query.get("code", [])) != 1
                    ):
                        raise AuthFailure()
                    claims, tokens = asyncio.run(
                        client.exchange(query["code"][0], verifier, challenge["nonce"], redirect)
                    )
                    candidate = {
                        "server": server,
                        "metadata": metadata,
                        "private_key": pem,
                        "nonce": challenge["nonce"],
                        "claims": claims,
                        "tokens": tokens,
                        "refreshing": False,
                        "online": True,
                    }
                    admitted = asyncio.run(
                        client.profile_request(
                            candidate,
                            "POST",
                            "/identity/native/admit",
                            {
                                "access_token": tokens["access_token"],
                                "id_token": tokens["id_token"],
                                "nonce": challenge["nonce"],
                                "public_key": public,
                                "label": label,
                            },
                        )
                    )
                    if (
                        admitted["profile"]["subject"] != claims["sub"]
                        or admitted["profile"]["issuer"] != claims["iss"]
                    ):
                        raise AuthFailure()
                    candidate.update(profile=admitted["profile"], device_id=admitted["device_id"])
                    with owner.lock:
                        if owner.login["generation"] != generation:
                            raise AuthFailure()
                        owner.pending = candidate
                        owner.error = None
                        owner.login["status"] = "complete"
                except Exception as error:
                    if tokens:
                        try:
                            asyncio.run(client.revoke({"tokens": tokens}))
                        except AuthFailure:
                            pass  # admission fails closed even if IdP cleanup is unavailable
                    with owner.lock:
                        if not owner.login or owner.login["generation"] != generation:
                            return
                        owner.error = (
                            error.code if isinstance(error, AuthFailure) else "authentication_failed"
                        )
                        owner.login["status"] = "failed"

            def parse_request(self):
                result = super().parse_request()
                self.read_deadline.cancel()
                return result

            def handle(self):
                def expire_read():
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

                self.read_deadline = threading.Timer(5, expire_read)
                self.read_deadline.daemon = True
                self.read_deadline.start()
                self.connection.settimeout(2)
                try:
                    super().handle()
                finally:
                    self.read_deadline.cancel()

        class Listener(HTTPServer):
            def handle_error(self, request, client_address):
                pass  # no callback parameters or raw socket exceptions in logs

        listener = Listener(("127.0.0.1", 0), Callback)
        redirect = f"http://127.0.0.1:{listener.server_port}/oidc/callback"
        # Authlib generates the S256 challenge; no password/OTP reaches our renderer.
        async with AsyncOAuth2Client(
            metadata["client_id"], redirect_uri=redirect, scope="openid profile", code_challenge_method="S256"
        ) as oauth:
            url, _ = oauth.create_authorization_url(
                metadata["issuer"] + "/protocol/openid-connect/auth",
                state=state,
                nonce=challenge["nonce"],
                code_verifier=verifier,
                acr_values="mfa",
                prompt="login",
                max_age=0,
                claims='{"id_token":{"acr":{"essential":true,"values":["mfa"]}}}',
            )
        with self.lock:
            self.login = {"status": "waiting", "generation": generation}
            self.listener = listener
            self.error = None

        def listen():
            deadline = time.monotonic() + 300
            listener.timeout = 0.5
            while (
                time.monotonic() < deadline
                and self.login
                and self.login.get("generation") == generation
                and self.login["status"] == "waiting"
            ):
                listener.handle_request()
            listener.server_close()
            with self.lock:
                if (
                    self.login
                    and self.login["generation"] == generation
                    and self.login["status"] == "waiting"
                ):
                    self.login["status"] = "failed"
                    self.error = "login_expired"

        threading.Thread(target=listen, name="native-oidc-callback", daemon=True).start()
        return {"authorization_url": url, "login_state": "waiting"}

    async def activate_pending(self):
        async with self.operations:
            return await self._activate_pending()

    async def _activate_pending(self):
        with self.lock:
            candidate = self.pending
            complete = bool(self.login and self.login["status"] == "complete")
        if not candidate or not complete:
            raise AuthFailure("signin_required")
        client = self.client_factory(candidate["server"])
        client.metadata = candidate["metadata"]
        await client.profile_request(candidate, "GET", "/identity/native/session")
        with self.lock:
            if self.pending is not candidate:
                raise AuthFailure("session_changed")
            self.vault.write(candidate)
            self.state = candidate
            self.pending = None
            self.login = None
        return candidate

    async def call(self, method, path, body=None):
        async with self.operations:
            return await self._call(method, path, body)

    async def _call(self, method, path, body=None):
        with self.lock:
            state = self.state
            if not state or state.get("requires_login"):
                raise AuthFailure("signin_required")
        client = self.client_factory(state["server"])
        client.metadata = state["metadata"]
        try:
            if state["claims"]["exp"] <= time.time() + 30:
                state = dict(state, refreshing=True)
                self.vault.write(state)
                claims, tokens = await client.refresh(state)
                state = dict(state, claims=claims, tokens=tokens, refreshing=False)
                self.vault.write(state)
                with self.lock:
                    self.state = state
            result = await client.profile_request(state, method, path, body)
            with self.lock:
                if self.state is None or self.state["device_id"] != state["device_id"]:
                    raise AuthFailure("session_changed")
                self.state["online"] = True
            return result
        except AuthFailure as error:
            with self.lock:
                if self.state:
                    self.state["online"] = False
            if error.status == 401 or error.code == "device_revoked" or state.get("refreshing"):
                with self.lock:
                    self.state = self.offline_admission(state)
                    self.error = error.code
                    self.vault.write(self.state)
            raise

    async def logout(self):
        async with self.operations:
            return await self._logout()

    async def _logout(self):
        with self.lock:
            state = self.state
            if self.login:
                self.login["generation"] = "cancelled"
            self.state = None
            self.pending = None
            try:
                self.vault.clear()
            except AuthFailure:
                self.error = "profile_vault_unavailable"
        if state and state.get("tokens"):
            client = self.client_factory(state["server"])
            client.metadata = state["metadata"]
            confirmed = True
            try:
                await client.profile_request(state, "POST", "/identity/native/logout", {})
            except AuthFailure:
                confirmed = False
            try:
                await client.revoke(state)
            except AuthFailure:
                confirmed = False
            return confirmed
        return state is None

    def close(self):
        with self.lock:
            if self.login:
                self.login["generation"] = "cancelled"
