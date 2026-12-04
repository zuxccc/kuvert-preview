"""HTTPS Web BFF; optional owned mail facade, never the public local M1 API."""

from .mail_html import HTML_STYLE_HASH
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .auth.control import PrincipalContext, digest
from .timing import CURRENT as TIMING, span, header as timing_header, emit as emit_timing
from .auth.oidc import AuthFailure, OIDC

SESSION_COOKIE = "__Host-em_session"
LOGIN_COOKIE = "__Host-em_login"
DEVICE_COOKIE = "__Host-em_device"


def create_web_app(config, store, oidc=None, frontend_dir=None, mail_runtime=None, development=None):
    from contextlib import asynccontextmanager
    from anyio.to_thread import run_sync

    @asynccontextmanager
    async def lifespan(app):
        if mail_runtime:
            mail_runtime.start()
        try:
            yield
        finally:
            if mail_runtime:
                await run_sync(mail_runtime.close)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    identity = oidc or OIDC(config)
    app.state.control = store
    app.state.identity = identity
    app.state.config = config
    from .auth.lifecycle import Lifecycle

    lifecycle = Lifecycle(store, config, identity) if config.session_lifecycle else None
    if (
        development
        and not lifecycle
        and (
            development.value.get("self_service_registration") is True
            or development.value.get("personal_mail_enabled") is True
        )
    ):
        raise ValueError("Local MVP requires the accepted MFA/session lifecycle; no legacy fallback")
    app.state.lifecycle = lifecycle
    from .auth.devices import Devices

    devices = Devices(store) if config.trusted_devices else None
    app.state.devices = devices

    def fail(code, status):
        return JSONResponse({"code": code}, status_code=status)

    def cookie(response, name, value, age):
        response.set_cookie(
            name,
            value,
            max_age=None if age is None else max(0, int(age)),
            httponly=True,
            secure=True,
            samesite="lax",
            path="/",
        )

    def clear(response, name):
        response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")

    @app.middleware("http")
    async def boundary(request, call_next):
        if request.url.scheme != "https" or request.headers.get("host") != urlsplit(config.origin).netloc:
            return fail("invalid_origin", 403)
        native_transport = config.trusted_devices and request.url.path.startswith("/identity/native/")
        if native_transport and (request.headers.get("origin") is not None or request.cookies):
            return fail("native_transport_required", 403)
        if request.url.path != "/auth/callback" and request.url.path.startswith(("/auth/", "/mail/")):
            if request.headers.get("origin") not in {None, config.origin}:
                return fail("invalid_origin", 403)
            if request.headers.get("sec-fetch-site") == "cross-site":
                return fail("cross_site_request", 403)
        if request.headers.get("sec-fetch-site") == "cross-site" and request.method not in {"GET", "HEAD"}:
            return fail("cross_site_request", 403)
        if (
            request.method not in {"GET", "HEAD", "OPTIONS"}
            and not native_transport
            and request.headers.get("origin") != config.origin
        ):
            return fail("invalid_origin", 403)
        values = {}
        marker = TIMING.set(values)
        try:
            with span("request"):
                try:
                    response = await call_next(request)
                except Exception:
                    response = fail("identity_state_unavailable", 503)
        finally:
            TIMING.reset(marker)
        response.headers["Server-Timing"] = timing_header(values)
        emit_timing(values)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": response.headers["Content-Security-Policy"] if getattr(request.state, "mail_document", False) else f"default-src 'self'; script-src 'self'; style-src 'self' '{HTML_STYLE_HASH}'; frame-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
                "Strict-Transport-Security": "max-age=31536000",
            }
        )
        return response

    def browser_error(request, code, status):
        if (
            request.url.path in {"/auth/login", "/auth/callback"}
            and request.headers.get("sec-fetch-mode") == "navigate"
        ):
            safe = (
                "identity_unavailable"
                if status == 503
                else code
                if development
                and code
                in {
                    "development_activation_required",
                    "registration_signin_required",
                    "registration_login_required",
                    "registration_capacity",
                    "fresh_mfa_required",
                }
                else "authentication_failed"
            )
            if code in {"device_limit", "device_revoked", "device_registration_required"}:
                safe = code
            return RedirectResponse("/?auth_error=" + safe, status_code=303)
        return fail(code, status)

    @app.exception_handler(AuthFailure)
    async def auth_error(request, error):
        response = browser_error(request, error.code, error.status)
        return response

    def local_session(request):
        row = store.lookup(request.cookies.get(SESSION_COOKIE))
        if row is None or row["issuer"] != config.issuer:
            if lifecycle:
                try:
                    rotated = lifecycle.find(request.cookies.get(SESSION_COOKIE), previous=True)
                    if rotated["token_hash"] != digest(request.cookies.get(SESSION_COOKIE)):
                        raise AuthFailure("credential_rotated", 409)
                except AuthFailure as error:
                    if error.status == 409:
                        raise
            raise AuthFailure("session_expired")
        if lifecycle:
            state = lifecycle.state(row["id"])
            if not state:
                raise AuthFailure(
                    "session_expired"
                )  # explicit migration: old TTL sessions never gain remembered access
            lifecycle.find(
                request.cookies.get(SESSION_COOKIE)
            )  # absolute family deadline, not cleanup cadence
            if state["credential_deadline"] <= time.time() or state["access_deadline"] <= time.time():
                raise AuthFailure("credentials_expired")
        return row

    async def principal(request):
        row = local_session(request)
        if devices:
            devices.require_web(row, request.cookies.get(DEVICE_COOKIE))
        payload = store.unseal(row["sealed"])
        try:
            with span("auth"):
                await identity.active(payload["access_token"], row["subject"], row["oidc_sid"])
        except AuthFailure as error:
            if error.status == 401:
                store.revoke(row["id"])
            raise
        # Introspection may race local revoke. Re-read epoch/status before returning any data.
        if development:
            development.admitted(row["subject"])
        latest = local_session(request)
        if latest["id"] != row["id"]:
            raise AuthFailure("session_expired")
        context = PrincipalContext(
            row["user_id"],
            row["id"],
            row["device_id"],
            row["auth_time"],
            row["assurance"],
            "active",
            lifecycle.state(row["id"])["generation"] if lifecycle else 0,
        )
        request.state.principal = context
        if devices:
            devices.require_web(latest, request.cookies.get(DEVICE_COOKIE))
            devices.touch(context.user_id, context.device_id)
        return context, row, payload

    def csrf(request, payload):
        supplied = request.headers.get("x-csrf-token", "")
        if not secrets.compare_digest(supplied, payload["csrf"]):
            raise AuthFailure("csrf_failed", 403)

    @app.get("/auth/register")
    @app.get("/auth/recovery")
    @app.get("/auth/login")
    async def login(request: Request):
        if request.headers.get("sec-fetch-site") == "cross-site":
            raise AuthFailure("cross_site_request", 403)
        state, binding, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(4))
        target = await identity.authorization(state, nonce, verifier)
        if request.url.path != "/auth/login":
            if not development:
                raise AuthFailure("resource_not_found", 404)
            from urllib.parse import urlsplit as split, urlunsplit

            parts = split(target)
            if request.url.path == "/auth/register":
                target = urlunsplit(
                    (
                        parts.scheme,
                        parts.netloc,
                        parts.path.removesuffix("auth") + "registrations",
                        parts.query,
                        parts.fragment,
                    )
                )
            # Recovery uses the native login form and its supported Forgot Password link.
        previous_session = None
        if lifecycle:
            try:
                previous_session = lifecycle.find(request.cookies.get(SESSION_COOKIE), previous=True)["id"]
            except AuthFailure:
                pass
        store.begin(
            state,
            binding,
            nonce,
            verifier,
            remember=(request.query_params.get("remember") == "1") if lifecycle else None,
            previous_session=previous_session,
            registration=bool(development and request.url.path == "/auth/register"),
            new_device=bool(devices and request.query_params.get("new_device") == "1"),
        )
        response = RedirectResponse(target, status_code=302)
        cookie(response, LOGIN_COOKIE, binding, 300)
        return response

    @app.get("/auth/callback")
    async def callback(request: Request):
        # All expected parameters are server-owned. Query user_id never determines ownership.
        state = request.query_params.get("state", "")
        binding = request.cookies.get(LOGIN_COOKIE, "")
        if not state or len(state) > 256 or not binding:
            raise AuthFailure()
        transaction = store.consume(state, binding)
        if transaction is None:
            raise AuthFailure()
        try:
            code = request.query_params.get("code", "")
            if (
                not code
                or len(code) > 4096
                or "error" in request.query_params
                or request.query_params.get("iss", config.issuer) != config.issuer
            ):
                raise AuthFailure()
            claims, tokens = await identity.exchange(code, transaction["verifier"], transaction["nonce"])
            await identity.active(tokens["access_token"], claims["sub"], claims["sid"])
            if lifecycle and (
                claims["auth_time"] < transaction.get("started_at", int(time.time())) - 5
                or not (
                    set(claims.get("amr", [])).intersection({"otp", "user-verified-webauthn"})
                    or (config.recovery_codes and {"pwd", "recovery-code"} <= set(claims.get("amr", [])))
                )
            ):
                raise AuthFailure("fresh_mfa_required")
            if lifecycle and transaction.get("previous_session"):
                store.revoke(transaction["previous_session"])
            if development:
                development.admitted(claims["sub"], claims.get("email_verified") is True, mfa_verified=True)
            remembered = (
                await development.remembered(claims) if development else transaction.get("remember", False)
            )
            device_raw = request.cookies.get(DEVICE_COOKIE, "")
            if not device_raw or len(device_raw) > 128 or transaction.get("new_device"):
                device_raw = secrets.token_urlsafe(32)
            trusted_device_id = None
            if devices:
                _, trusted_device_id = devices.register(claims, digest(device_raw), "web", "Web browser")
            raw = store.issue(
                claims,
                tokens,
                config.session_ttl,
                request.cookies.get(SESSION_COOKIE),
                trusted_device_id=trusted_device_id,
            )
            if lifecycle:
                lifecycle.attach(raw, claims, tokens, remembered, transaction["nonce"])
            row = store.lookup(raw)
            response = RedirectResponse("/", status_code=303)
            state = lifecycle.state(row["id"]) if lifecycle else None
            age = (
                state["deadline"] - time.time()
                if state and state["remembered"]
                else None
                if state
                else row["expires"] - time.time()
            )
            cookie(response, SESSION_COOKIE, raw, age)
            if devices:
                cookie(response, DEVICE_COOKIE, device_raw, 30 * 86400)
        except AuthFailure as error:
            code = (
                "registration_signin_required"
                if development and transaction.get("registration") and error.code == "authentication_failed"
                else error.code
            )
            if (
                development
                and development.value.get("self_service_registration") is True
                and transaction.get("registration")
                and error.code in {"authentication_failed", "fresh_mfa_required"}
            ):
                code = "registration_login_required"
            response = browser_error(request, code, error.status)
        except (ValueError, KeyError):
            response = browser_error(request, "authentication_failed", 401)
        clear(response, LOGIN_COOKIE)
        return response

    @app.get("/auth/session")
    async def current(request: Request):
        context, row, payload = await principal(request)
        return {
            "profile": {
                "id": context.user_id,
                "status": row["profile_status"],
                "created": row["user_created"],
                **(
                    {
                        "username": store.db.execute(
                            "SELECT label FROM profile_names WHERE user_id=?", (context.user_id,)
                        ).fetchone()[0]
                    }
                    if devices
                    else {}
                ),
            },
            "session": {
                "id": context.session_id,
                "device_id": context.device_id,
                "auth_time": context.auth_time,
                "assurance": context.assurance,
                "state": context.session_state,
                "expires": row["expires"],
                **(
                    {
                        "renewal": True,
                        "family_id": context.session_id,
                        "credential_expires": lifecycle.state(row["id"])["credential_deadline"],
                        "remembered": bool(lifecycle.state(row["id"])["remembered"]),
                        "remembered_expires": lifecycle.state(row["id"])["deadline"],
                        "generation": lifecycle.state(row["id"])["generation"],
                        "fresh_mfa_until": row["auth_time"] + config.fresh_mfa_ttl,
                    }
                    if lifecycle and lifecycle.state(row["id"])
                    else {}
                ),
            },
            "csrf_token": payload["csrf"],
        }

    @app.post("/auth/logout")
    async def logout(request: Request):
        # Local logout must work even while the IdP is unavailable.
        if lifecycle:
            row, payload = lifecycle.admission(request.cookies.get(SESSION_COOKIE))
        else:
            row = local_session(request)
            payload = store.unseal(row["sealed"])
        csrf(request, payload)
        store.revoke(row["id"])
        remote_confirmed = True
        try:
            await identity.revoke_grant(payload.get("refresh_token"))
        except AuthFailure:
            remote_confirmed = False
        response = JSONResponse({"logged_out": True, "provider_revocation_confirmed": remote_confirmed})
        clear(response, SESSION_COOKIE)
        clear(response, LOGIN_COOKIE)
        return response

    @app.get("/auth/sessions")
    async def sessions(request: Request):
        context, _, _ = await principal(request)
        if request.headers.get("x-em-session") not in {None, context.session_id}:
            raise AuthFailure("session_changed")
        with store.lock:
            rows = store.db.execute(
                "SELECT id,created,expires FROM sessions WHERE user_id=? AND revoked=0 AND expires>? ORDER BY created DESC LIMIT 50",
                (context.user_id, time.time()),
            ).fetchall()
            return {
                "sessions": [
                    dict(
                        id=r["id"],
                        created=r["created"],
                        expires=r["expires"],
                        current=r["id"] == context.session_id,
                    )
                    for r in rows
                ]
            }

    @app.get("/auth/account")
    async def native_account(request: Request):
        await principal(request)
        return RedirectResponse(config.issuer + "/account", status_code=303)

    @app.post("/auth/sessions/revoke-all")
    async def revoke_all(request: Request):
        context, row, payload = await principal(request)
        csrf(request, payload)
        if lifecycle and row["auth_time"] + config.fresh_mfa_ttl < time.time():
            raise AuthFailure("fresh_mfa_required", 403)
        grants = []
        if lifecycle:
            with store.lock:
                rows = store.db.execute(
                    "SELECT sealed FROM sessions WHERE user_id=? AND revoked=0", (context.user_id,)
                ).fetchall()
                grants = [store.unseal(r["sealed"]).get("refresh_token") for r in rows[:20]]
        native_sids = []
        if devices:
            with store.lock:
                native_sids = [
                    r[0]
                    for r in store.db.execute(
                        "SELECT DISTINCT oidc_sid FROM native_device_sessions WHERE user_id=? AND revoked=0",
                        (context.user_id,),
                    )
                ]
        store.revoke_user(context.user_id)  # local epoch invalidation precedes all remote I/O
        remote_confirmed = lifecycle is not None and len(rows) <= 20 if lifecycle else False
        if lifecycle:
            import anyio

            limiter = anyio.CapacityLimiter(4)

            async def revoke_remote(token):
                nonlocal remote_confirmed
                async with limiter:
                    try:
                        await identity.revoke_grant(token)
                    except AuthFailure:
                        remote_confirmed = False

            async with anyio.create_task_group() as tasks:
                for grant in grants:
                    tasks.start_soon(revoke_remote, grant)
        if devices:
            from .auth.device_routes import NativeVerifier

            native_confirmed = await NativeVerifier(config, identity).revoke_sessions(native_sids)
            remote_confirmed = remote_confirmed and native_confirmed
        response = JSONResponse({"revoked": True, "provider_revocation_confirmed": remote_confirmed})
        clear(response, SESSION_COOKIE)
        return response

    @app.get("/auth/options")
    async def options():
        return {
            "remember_me": lifecycle is not None,
            **({"trusted_devices": True} if devices is not None else {}),
            **(
                {
                    "development": True,
                    "native_remember": True,
                    "registration": True,
                    "self_service": development.value.get("self_service_registration") is True,
                }
                if development
                else {}
            ),
        }  # deployment capability only

    @app.get("/auth/admission")
    async def admission(request: Request):
        if not lifecycle:
            raise AuthFailure("session_expired")
        row, payload = lifecycle.admission(request.cookies.get(SESSION_COOKIE))
        if devices:
            devices.require_web(row, request.cookies.get(DEVICE_COOKIE))
        # No profile/mail data or authorization: only same-origin CSRF bootstrap.
        return {"session_id": row["id"], "csrf_token": payload["csrf"]}

    @app.post("/auth/renew")
    async def renew(request: Request):
        if not lifecycle:
            raise AuthFailure("session_expired")
        from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

        class Renewal(BaseModel):
            model_config = ConfigDict(extra="forbid")
            mutation_id: str
            activity: StrictBool

        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 1024:
                raise AuthFailure("invalid_renewal", 413)
        try:
            value = Renewal.model_validate_json(data)
        except ValidationError:
            raise AuthFailure("invalid_renewal", 422) from None
        if devices:
            admission_row, _ = lifecycle.admission(request.cookies.get(SESSION_COOKIE))
            devices.require_web(admission_row, request.cookies.get(DEVICE_COOKIE))
        raw, row = await lifecycle.renew(
            request.cookies.get(SESSION_COOKIE),
            request.headers.get("x-csrf-token", ""),
            request.headers.get("x-em-session", ""),
            value.mutation_id,
            value.activity,
        )
        response = JSONResponse({"renewed": True, "session_id": row["id"]})
        cookie(response, SESSION_COOKIE, raw, row["deadline"] - time.time() if row["remembered"] else None)
        return response

    if mail_runtime:
        from .mail_access.routes import attach

        app.state.mail_runtime = mail_runtime

        async def authorize_job(lease):
            with mail_runtime.policy.guard(lease):
                row = store.db.execute(
                    "SELECT s.sealed,s.oidc_sid,u.subject,u.issuer FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.id=? AND s.user_id=?",
                    (lease.session_id, lease.user_id),
                ).fetchone()
                if row is None or row["issuer"] != config.issuer:
                    raise AuthFailure("session_expired")
                credentials = store.unseal(row["sealed"])
            if lifecycle:
                state = lifecycle.state(lease.session_id)
                if state and state["access_deadline"] <= time.time():
                    raise AuthFailure("credentials_expired")  # background work never renews user presence
            try:
                await identity.active(credentials["access_token"], row["subject"], row["oidc_sid"])
            except AuthFailure as error:
                if error.status == 401:
                    store.revoke(lease.session_id)
                raise

        if mail_runtime.online_authorize is None:
            mail_runtime.online_authorize = authorize_job

        def require_fresh(context, *, force=False):
            if (lifecycle or force) and context.auth_time + config.fresh_mfa_ttl < time.time():
                raise AuthFailure("fresh_mfa_required", 403)

        if development:
            from .development_routes import attach as attach_development

            attach_development(app, development, mail_runtime, principal, csrf, require_fresh)
        attach(app, mail_runtime, principal, csrf, require_fresh)

    if frontend_dir:
        dist = Path(frontend_dir)
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        @app.get("/")
        def root():
            return FileResponse(dist / "web.html")

    if devices:
        from .auth.device_routes import mount

        mount(app, config, store, identity, devices, principal, csrf, mail_runtime, development)
    return app
