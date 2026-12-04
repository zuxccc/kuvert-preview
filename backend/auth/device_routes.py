"""Profile-only device APIs. Native access never mounts mail workspace endpoints."""

from types import SimpleNamespace
import json
import re
import time
from urllib.parse import quote

from authlib.jose import JsonWebToken
from fastapi import Request

from .control import PrincipalContext
from .devices import public_jwk
from .oidc import AuthFailure, OIDC


class NativeVerifier:
    def __init__(self, config, identity):
        self.config, self.identity = config, identity

    async def access(self, raw):
        c = self.config
        if not isinstance(raw, str) or not 1 <= len(raw) <= 16384:
            raise AuthFailure()
        metadata = await self.identity.discovery()
        jwks = await self.identity._request("GET", metadata["jwks_uri"])
        try:
            claims = JsonWebToken(["RS256"]).decode(
                raw,
                jwks,
                claims_options={
                    "iss": {"essential": True, "value": c.issuer},
                    "aud": {"essential": True, "value": c.client_id},
                    **{k: {"essential": True} for k in ["exp", "iat", "sub", "sid", "auth_time"]},
                },
            )
            claims.validate(leeway=0)
            if (
                claims.get("azp") != c.native_client_id
                or claims.get("acr") != "mfa"
                or claims["iat"] > time.time() + 5
                or type(claims["auth_time"]) is not int
                or claims["auth_time"] > time.time() + 5
            ):
                raise ValueError()
        except Exception:
            raise AuthFailure() from None
        info = await self.identity._request(
            "POST",
            metadata["introspection_endpoint"],
            data={"token": raw},
            auth=(c.client_id, c.client_secret),
        )
        if not (
            info.get("active") is True
            and info.get("sub") == claims["sub"]
            and info.get("sid") == claims["sid"]
            and info.get("client_id") == c.native_client_id
            and info.get("acr") == "mfa"
            and info.get("exp", 0) > time.time()
        ):
            raise AuthFailure("session_expired")
        return dict(claims)

    async def admission(self, access, id_token, nonce):
        claims = await self.access(access)
        metadata = await self.identity.discovery()
        jwks = await self.identity._request("GET", metadata["jwks_uri"])
        verifier = OIDC(SimpleNamespace(issuer=self.config.issuer, client_id=self.config.native_client_id))
        identity = verifier.validate(id_token, jwks, nonce)
        amr = set(identity.get("amr", []))
        if (
            identity["sub"] != claims["sub"]
            or identity["sid"] != claims["sid"]
            or not (amr.intersection({"otp", "user-verified-webauthn"}) or {"pwd", "recovery-code"} <= amr)
        ):
            raise AuthFailure("mfa_required", 403)
        return identity

    async def revoke_sessions(self, sessions):
        c = self.config
        if not sessions:
            return True
        if not c.device_revoker_id or not c.device_revoker_secret:
            return False
        try:
            token = await self.identity._request(
                "POST",
                c.issuer + "/protocol/openid-connect/token",
                data={"grant_type": "client_credentials", "scope": "kc-admin-api"},
                auth=(c.device_revoker_id, c.device_revoker_secret),
            )
            base, realm = c.issuer.rsplit("/realms/", 1)
            for sid in sessions[:32]:
                if not re.fullmatch("[A-Za-z0-9_-]{1,128}", sid):
                    return False
                await self.identity._request(
                    "DELETE",
                    base + "/admin/realms/" + quote(realm, safe="") + "/sessions/" + sid,
                    headers={"Authorization": "Bearer " + token["access_token"]},
                    missing_ok=True,
                )
            return len(sessions) <= 32
        except (AuthFailure, ValueError, KeyError):
            return False


def mount(app, config, store, identity, devices, web_principal, csrf, mail_runtime=None, development=None):
    verifier = NativeVerifier(config, identity)

    async def body(request, keys):
        if (
            request.headers.get("content-length", "").isdigit()
            and int(request.headers["content-length"]) > 32768
        ):
            raise AuthFailure("request_too_large", 413)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 32768:
                raise AuthFailure("request_too_large", 413)
        try:
            data = json.loads(raw)
        except Exception:
            raise AuthFailure("invalid_request", 422) from None
        if not isinstance(data, dict) or set(data) - set(keys):
            raise AuthFailure("invalid_request", 422)
        return data

    async def native(request):
        if request.headers.get("origin") is not None or request.cookies:
            raise AuthFailure("native_transport_required", 403)
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            raise AuthFailure()
        raw = auth[7:]
        claims = await verifier.access(raw)
        if development:
            development.admitted(claims["sub"])
        row = devices.native_session(claims, request.headers.get("x-em-device", ""))
        devices.proof(
            request.headers.get("dpop"),
            json.loads(row["public_key"]),
            request.method,
            config.origin + request.url.path,
            raw,
        )
        # Authorization checked again after network I/O/proof consumption.
        row = devices.native_session(claims, row["device_id"])
        devices.touch(row["user_id"], row["device_id"])
        context = PrincipalContext(
            row["user_id"],
            row["id"],
            row["device_id"],
            min(row["auth_time"], claims["auth_time"]),
            "mfa",
            "active",
        )
        return context, row

    async def actor(request):
        if request.url.path.startswith("/identity/native/"):
            return (await native(request))[0]
        context, row, payload = await web_principal(request)
        if request.headers.get("x-em-session") != context.session_id:
            raise AuthFailure("session_changed")
        if request.method != "GET":
            csrf(request, payload)
        return context

    def check(context):
        with store.lock:
            if not store.db.execute(
                "SELECT 1 FROM devices d JOIN users u ON u.id=d.user_id WHERE d.id=? AND d.user_id=? AND d.revoked=0 AND u.status='active'",
                (context.device_id, context.user_id),
            ).fetchone():
                raise AuthFailure("device_revoked")

    @app.get("/identity/config")
    async def public_config():
        return {
            "issuer": config.issuer,
            "client_id": config.native_client_id,
            "origin": config.origin,
            "device_limit": 4,
        }

    @app.post("/identity/native/challenge")
    async def challenge(request: Request):
        value = await body(request, {"public_key"})
        key, binding = public_jwk(value.get("public_key"))
        return {"nonce": devices.challenge(binding)}

    @app.post("/identity/native/admit")
    async def admit(request: Request):
        data = await body(request, {"access_token", "id_token", "nonce", "public_key", "label"})
        key, binding = public_jwk(data.get("public_key"))
        claims = await verifier.admission(data.get("access_token"), data.get("id_token"), data.get("nonce"))
        devices.proof(
            request.headers.get("dpop"),
            key,
            request.method,
            config.origin + request.url.path,
            data["access_token"],
        )
        if development:
            development.admitted(claims["sub"], claims.get("email_verified") is True, mfa_verified=True)
        user, device = devices.register(
            claims, binding, "desktop", data.get("label", "Desktop"), key, data.get("nonce")
        )
        return {
            "profile": {
                "id": user,
                "subject": claims["sub"],
                "issuer": claims["iss"],
                "username": claims.get("preferred_username", "Профиль"),
            },
            "device_id": device,
        }

    @app.get("/identity/native/session")
    async def current(request: Request):
        context, row = await native(request)
        with store.lock:
            label = store.db.execute(
                "SELECT label FROM profile_names WHERE user_id=?", (context.user_id,)
            ).fetchone()
        return {
            "profile": {"id": context.user_id, "username": label[0] if label else "Профиль"},
            "device_id": context.device_id,
            "auth_time": context.auth_time,
        }

    @app.get("/identity/devices")
    @app.get("/identity/native/devices")
    async def listing(request: Request):
        context = await actor(request)
        check(context)
        return devices.listing(context.user_id, context.device_id)

    @app.post("/identity/devices/revoke")
    @app.post("/identity/native/devices/revoke")
    async def revoke(request: Request):
        context = await actor(request)
        if context.auth_time + config.fresh_mfa_ttl < time.time():
            raise AuthFailure("fresh_mfa_required", 403)
        value = await body(request, {"device_id", "confirm_current"})
        ids = devices.revoke(
            context.user_id, value.get("device_id"), context.device_id, value.get("confirm_current") is True
        )
        confirmed = await verifier.revoke_sessions(ids)
        return {
            "revoked": True,
            "provider_revocation_confirmed": confirmed,
            "current": value.get("device_id") == context.device_id,
        }

    @app.post("/identity/native/logout")
    async def logout(request: Request):
        context, row = await native(request)
        with store.lock, store.db:
            store.db.execute("UPDATE native_device_sessions SET revoked=1 WHERE id=?", (row["id"],))
        return {"logged_out": True}

    @app.get("/identity/mailboxes")
    @app.get("/identity/native/mailboxes")
    async def mailboxes(request: Request):
        context = await actor(request)
        check(context)
        with store.lock:
            rows = store.db.execute(
                "SELECT id,provider,email FROM profile_mail_metadata WHERE user_id=? ORDER BY id",
                (context.user_id,),
            ).fetchall()
        return {"accounts": [dict(r) | {"credential_state": "requires_connection"} for r in rows]}

    @app.post("/identity/native/mailboxes/clear")
    async def clear_mailboxes(request: Request):
        context = await actor(request)
        data = await body(request, {"confirm"})
        if data.get("confirm") is not True:
            raise AuthFailure("metadata_consent_required", 403)
        with store.lock, store.db:
            check(context)
            store.db.execute("DELETE FROM profile_mail_metadata WHERE user_id=?", (context.user_id,))
        return {"cleared": True}

    @app.post("/identity/native/mailboxes")
    async def sync_mailboxes(request: Request):
        context = await actor(request)
        data = await body(request, {"accounts", "consent"})
        if (
            data.get("consent") is not True
            or not isinstance(data.get("accounts"), list)
            or len(data["accounts"]) > 20
        ):
            raise AuthFailure("metadata_consent_required", 422)
        from ..sending import address, SendError

        values = []
        for value in data["accounts"]:
            if (
                not isinstance(value, dict)
                or set(value) != {"provider", "email"}
                or value["provider"] not in {"yandex", "mailru"}
                or not isinstance(value["email"], str)
                or len(value["email"]) > 254
            ):
                raise AuthFailure("invalid_metadata", 422)
            try:
                email = address(value["email"]).lower()
            except SendError:
                raise AuthFailure("invalid_metadata", 422) from None
            if not email or "@" not in email or any(c.isspace() for c in email):
                raise AuthFailure("invalid_metadata", 422)
            values.append((value["provider"], email))
        from uuid import uuid4

        with store.lock, store.db:
            check(context)
            for provider, email in values:
                store.db.execute(
                    "INSERT OR IGNORE INTO profile_mail_metadata VALUES(?,?,?,?)",
                    (str(uuid4()), context.user_id, provider, email),
                )
            if (
                store.db.execute(
                    "SELECT count(*) FROM profile_mail_metadata WHERE user_id=?", (context.user_id,)
                ).fetchone()[0]
                > 50
            ):
                raise AuthFailure("metadata_limit", 409)
        return {"synchronized": True}
