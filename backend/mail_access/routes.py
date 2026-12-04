"""Explicit reviewed resource map. New M1 endpoints are NOT exposed automatically."""

import json
import re
import sqlite3
import secrets
from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, ValidationError

from ..auth.oidc import AuthFailure
from ..provider_config import ProviderId


class Connect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=320, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    provider: ProviderId
    password: SecretStr = Field(min_length=1, max_length=1024)
    server_read_consent: StrictBool = False


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    expected_epoch: int = Field(ge=0)


class PermissionBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    desired: dict[str, StrictBool]
    expected: dict[str, int]


class Credential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: SecretStr = Field(min_length=1, max_length=1024)
    server_read_consent: StrictBool = False


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["accepted", "failed", "uncertain", "sent_uncertain"]


class SyntheticConnect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=320, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    provider: ProviderId


READ_ROUTES = {
    "folders",
    "chats",
    "drafts",
    "draft-deletion-preview",
    r"chats/[A-Za-z0-9_-]{1,128}",
    r"drafts/[A-Za-z0-9_-]{1,128}",
    r"draft-deletions/[A-Za-z0-9_-]{1,128}",
    r"sends/[A-Za-z0-9_-]{1,128}",
    r"sends/[A-Za-z0-9_-]{1,128}/diagnostics",
}
WRITE_ROUTES = {
    ("POST", "sync"): {"interactive_read"},
    ("POST", "send"): {"interactive_read", "mail_send"},
    ("POST", r"drafts/[A-Za-z0-9_-]{1,128}/send"): {"interactive_read", "mail_send"},
    ("POST", r"sends/[A-Za-z0-9_-]{1,128}/sent"): {"interactive_read", "sent_persistence"},
    ("PUT", r"drafts/[A-Za-z0-9_-]{1,128}"): {"interactive_read"},
    ("DELETE", r"drafts/[A-Za-z0-9_-]{1,128}"): {"interactive_read"},
    ("POST", "draft-deletions"): {"interactive_read"},
    ("PUT", r"chats/[A-Za-z0-9_-]{1,128}/active-thread"): {"interactive_read"},
}


async def body(request):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > 512000:
            raise AuthFailure("mail_request_too_large", 413)
    return bytes(data)


async def model(request, kind):
    try:
        return kind.model_validate_json(await body(request))
    except ValidationError:
        raise AuthFailure("invalid_mail_request", 422) from None


def attach(app, runtime, principal, csrf, require_fresh=None):
    async def owner(request):
        context, row, payload = await principal(request)
        expected_session = request.headers.get("x-em-session")
        if expected_session is not None and expected_session != context.session_id:
            raise AuthFailure("session_changed")
        if request.method not in {"GET", "HEAD"}:
            csrf(request, payload)
        return context

    @app.get("/mail/capabilities")
    async def capabilities(request: Request):
        context = await owner(request)
        transport = runtime.transport_for(context)
        from .synthetic import SyntheticTransports

        return {
            "synthetic_accounts": isinstance(runtime.transports, SyntheticTransports),
            "read_only": bool(getattr(transport, "read_only", False))
            if runtime.real_mail
            else not isinstance(runtime.transports, SyntheticTransports),
            **(
                {
                    "real_read_accounts": True,
                    **(
                        {
                            "development": True,
                            "developer": runtime.transports.development.developer(context),
                            "personal_mail_available": runtime.transports.development.personal_available()
                            or runtime.transports.development.policy(context.user_id)["personal"],
                            "development_test_protocol": bool(
                                getattr(runtime.transports.development, "protocol_fixture", False)
                            ),
                            "onboarding": True,
                            "confirm_real_send": False,
                        }
                        if hasattr(runtime.transports, "development")
                        else {}
                    ),
                    "network_authorized": transport.network_authorized,
                    "delivery_scope": "personal"
                    if getattr(transport, "personal_delivery", False)
                    else "restricted",
                    **(
                        {"real_sending": not bool(getattr(transport, "read_only", False))}
                        if hasattr(transport, "send_authorized")
                        else {}
                    ),
                }
                if runtime.real_mail
                else {}
            ),
        }

    @app.post("/mail/synthetic-accounts", status_code=201)
    async def synthetic_connect(request: Request):
        context = await owner(request)
        if require_fresh:
            require_fresh(context)
        from .synthetic import SyntheticTransports

        if not isinstance(runtime.transports, SyntheticTransports):
            raise AuthFailure("mail_network_disabled", 403)
        value = await model(request, SyntheticConnect)
        if not value.email.rsplit("@", 1)[1].lower().endswith(".test"):
            raise AuthFailure("synthetic_address_required", 422)
        import anyio

        return await anyio.to_thread.run_sync(
            lambda: runtime.register(context, value.email, value.provider, secrets.token_urlsafe(32))
        )

    @app.get("/mail/accounts/{account_id}/synthetic-scenario")
    async def scenario_read(account_id: str, request: Request):
        context = await owner(request)
        lease = runtime.policy.lease(context, account_id, ["interactive_read"])
        from .synthetic import SyntheticTransports

        if not isinstance(runtime.transports, SyntheticTransports):
            raise AuthFailure("mail_network_disabled", 403)
        with runtime.policy.guard(lease), runtime.transports.lock:
            return {"mode": runtime.transports.scenarios.get((context.user_id, account_id), "accepted")}

    @app.put("/mail/accounts/{account_id}/synthetic-scenario")
    async def scenario(account_id: str, request: Request):
        context = await owner(request)
        lease = runtime.policy.lease(context, account_id, ["interactive_read", "mail_send"])
        from .synthetic import SyntheticTransports

        if not isinstance(runtime.transports, SyntheticTransports):
            raise AuthFailure("mail_network_disabled", 403)
        value = await model(request, Scenario)
        with runtime.policy.guard(lease), runtime.transports.lock:
            runtime.transports.scenarios[(context.user_id, account_id)] = value.mode
        return {"mode": value.mode}

    @app.get("/mail/accounts")
    async def accounts(request: Request):
        return {"accounts": runtime.listing(await owner(request))}

    @app.post("/mail/accounts", status_code=201)
    async def connect(request: Request):
        context = await owner(request)
        if require_fresh:
            require_fresh(context)
        runtime.require_transports()  # Do not even read/store a submitted real secret in the default configuration.
        if runtime.real_mail:
            runtime.transport_for(context).enrollment()
        value = await model(request, Connect)
        if runtime.real_mail and not value.server_read_consent:
            raise AuthFailure("mail_consent_required", 403)
        import anyio

        try:
            return await anyio.to_thread.run_sync(
                lambda: runtime.register(
                    context, value.email, value.provider, value.password.get_secret_value()
                )
            )
        except sqlite3.IntegrityError:
            raise AuthFailure("mail_account_conflict", 409) from None

    @app.get("/mail/accounts/{account_id}/permissions")
    async def permissions(account_id: str, request: Request):
        return {"permissions": runtime.policy.permissions(await owner(request), account_id)}

    @app.put("/mail/accounts/{account_id}/permission-bundle")
    async def permission_bundle(account_id: str, request: Request):
        context = await owner(request)
        runtime.policy.owned(context, account_id)
        value = await model(request, PermissionBundle)
        if any(value.desired.values()) and require_fresh:
            require_fresh(context)
        if (
            runtime.real_mail
            and not hasattr(runtime.transports, "development")
            and runtime.read_only
            and any(v and k != "interactive_read" for k, v in value.desired.items())
        ):
            raise AuthFailure("purpose_unavailable", 403)
        return {
            "permissions": runtime.policy.change_bundle(context, account_id, value.desired, value.expected)
        }

    @app.put("/mail/accounts/{account_id}/permissions/{purpose}")
    async def permission(account_id: str, purpose: str, request: Request):
        context = await owner(request)
        runtime.policy.owned(context, account_id)
        value = await model(request, Grant)
        if (
            hasattr(runtime.transports, "development")
            and value.enabled
            and purpose not in {"interactive_read", "mail_send", "sent_persistence"}
        ):
            raise AuthFailure("purpose_unavailable", 403)
        if (
            runtime.real_mail
            and not hasattr(runtime.transports, "development")
            and value.enabled
            and purpose
            not in (
                {"interactive_read"}
                if runtime.read_only
                else {"interactive_read", "mail_send", "sent_persistence"}
            )
        ):
            raise AuthFailure("purpose_unavailable", 403)
        return {
            "permissions": runtime.policy.change(
                context, account_id, purpose, value.enabled, value.expected_epoch
            )
        }

    @app.put("/mail/accounts/{account_id}/credentials")
    async def credential(account_id: str, request: Request):
        context = await owner(request)
        runtime.policy.owned(context, account_id)
        if require_fresh:
            require_fresh(context)
        runtime.require_transports()
        if runtime.real_mail:
            runtime.transport_for(context).enrollment()
        value = await model(request, Credential)
        if runtime.real_mail:
            if not value.server_read_consent:
                raise AuthFailure("mail_consent_required", 403)
            owned = runtime.policy.owned(context, account_id)
            runtime.transport_for(context).validate(
                owned["email"], owned["provider"], value.password.get_secret_value()
            )
        runtime.policy.put_secret(context, account_id, value.password.get_secret_value())
        return {"stored": True}

    @app.delete("/mail/accounts/{account_id}/credentials")
    async def delete_credential(account_id: str, request: Request):
        runtime.policy.disconnect(await owner(request), account_id, credentials_only=True)
        return {"revoked": True}

    @app.delete("/mail/accounts/{account_id}")
    async def disconnect(account_id: str, request: Request):
        runtime.policy.disconnect(await owner(request), account_id)
        return {"revoked": True}

    @app.post("/mail/accounts/{account_id}/jobs/sync", status_code=202)
    async def queue_sync(account_id: str, request: Request):
        context = await owner(request)
        if runtime.real_mail:
            raise AuthFailure("purpose_unavailable", 403)
        lease = runtime.policy.lease(context, account_id, ["interactive_read", "background_detection"])
        runtime.require_transports()
        return {"job_id": runtime.policy.enqueue(lease)}

    @app.get("/mail/accounts/{account_id}/jobs/{job_id}")
    async def job_state(account_id: str, job_id: str, request: Request):
        context = await owner(request)
        runtime.policy.owned(context, account_id, enabled=False)
        with runtime.control.lock:
            row = runtime.control.db.execute(
                "SELECT id,state,reason FROM mail_jobs WHERE id=? AND user_id=? AND account_id=?",
                (job_id, context.user_id, account_id),
            ).fetchone()
        if row is None:
            raise AuthFailure("resource_not_found", 404)
        return dict(row)

    @app.api_route("/mail/accounts/{account_id}/{tail:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def resource(account_id: str, tail: str, request: Request):
        context = await owner(request)
        runtime.policy.owned(context, account_id)  # BEFORE touching any workspace or reading a body.
        runtime.require_operation(request.method, tail, context)
        purposes = None
        if request.method == "GET" and any(re.fullmatch(pattern, tail) for pattern in READ_ROUTES):
            purposes = {"interactive_read"}
        else:
            for (method, pattern), required in WRITE_ROUTES.items():
                if method == request.method and re.fullmatch(pattern, tail):
                    purposes = required
                    break
        if purposes is None:
            raise AuthFailure("resource_not_found", 404)
        lease = runtime.policy.lease(context, account_id, purposes)
        payload = await body(request) if request.method != "GET" else b""
        # Reject malformed JSON before reserving send authority metadata.
        if payload:
            try:
                if not isinstance(json.loads(payload), dict):
                    raise ValueError()
            except ValueError:
                raise AuthFailure("invalid_mail_request", 422) from None
        status, result = await runtime.dispatch(lease, request.method, tail, request.url.query, payload)
        await principal(request)  # Late logout/IdP revoke cannot return an old user's data.
        with runtime.policy.guard(lease):
            return JSONResponse(result, status_code=status)
