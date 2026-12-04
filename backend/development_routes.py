"""Owner-scoped development tools and explicit onboarding. Routes absent outside local dev."""

import time
import os
import anyio
from fastapi import Request
from pydantic import BaseModel, ConfigDict, StrictBool, Field
from .auth.oidc import AuthFailure
from .mail_access.routes import Connect, model
from .mail_access.runtime import scope
from .mail_access.probe_budget import ProbeBudget


class MailPolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    network: StrictBool
    send: StrictBool
    personal: StrictBool = False
    providers: list[str] = Field(max_length=2)
    recipients: list[str] = Field(max_length=5)


class PersonalPolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    enabled: StrictBool


class OnboardStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)
    provider: str = Field(pattern=r"^(yandex|mailru)$")


class Onboard(Connect):
    read: StrictBool = True
    send: StrictBool = False
    sent: StrictBool = False


class Bundle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    desired: dict[str, StrictBool]
    expected: dict[str, int]


def attach(app, dev, runtime, principal, csrf, fresh):
    async def owner(request, developer=False, sensitive=False):
        p, _, payload = await principal(request)
        if request.headers.get("x-em-session") not in {None, p.session_id}:
            raise AuthFailure("session_changed")
        if request.method != "GET":
            csrf(request, payload)
        if developer:
            dev.require_developer(p)
        if sensitive:
            fresh(p)
        return p

    @app.get("/mail/development")
    async def status(request: Request):
        p = await owner(request, True)
        rows = runtime.listing(p)
        with dev.store.lock:
            checks = [
                dict(r)
                for r in dev.store.db.execute(
                    "SELECT account_id,kind,ok,checked FROM dev_provider_checks WHERE user_id=?", (p.user_id,)
                )
            ]
        sends = []
        if rows:
            slot = runtime.open(runtime.policy.workspace(p))
            with slot.store.lock:
                sends = [
                    dict(r)
                    for r in slot.store.db.execute(
                        "SELECT account_id,request_id,status FROM outgoing ORDER BY created DESC LIMIT 20"
                    )
                ]
        return dict(
            environment="persistent-local-development",
            protocol_fixture=bool(getattr(dev, "protocol_fixture", False)),
            user_id=p.user_id,
            policy=dev.policy(p.user_id),
            accounts=rows,
            checks=checks,
            outbox=sends,
            version="N2-UX/DevEx · " + os.environ.get("EM_DEV_BUILD", "working-tree"),
        )

    @app.put("/mail/development/policy")
    async def policy(request: Request):
        p = await owner(request, True, True)
        v = await model(request, MailPolicyInput)
        result = dev.configure(
            p, v.expected_revision, v.network, v.send, v.providers, v.recipients, v.personal
        )
        await owner(request, True)
        return result

    @app.get("/mail/personal-policy")
    async def personal_status(request: Request):
        p = await owner(request)
        policy = dev.policy(p.user_id)
        return dict(
            available=dev.personal_available(),
            revision=policy["revision"],
            enabled=policy["personal"] and policy["network"] and policy["send"],
        )

    @app.put("/mail/personal-policy")
    async def personal_policy(request: Request):
        p = await owner(request)
        v = await model(request, PersonalPolicyInput)
        if v.enabled:
            fresh(p, force=True)
        with dev.store.lock, dev.store.db:
            runtime.policy.session(p.user_id, p.session_id)
            dev.configure_personal(p, v.expected_revision, v.enabled)
        await owner(request)
        return await personal_status(request)

    @app.post("/mail/onboard/status")
    async def onboarding_status(request: Request):
        p = await owner(request)
        v = await model(request, OnboardStatus)
        with dev.store.lock:
            runtime.policy.session(p.user_id, p.session_id)
            row = dev.store.db.execute(
                "SELECT id,enabled FROM connected_accounts WHERE user_id=? AND lower(email)=? AND provider=?",
                (p.user_id, v.email.strip().lower(), v.provider),
            ).fetchone()
            checking = (p.user_id, v.email.strip().lower()) in dev.enrollments
            state = "checking" if checking else "connected" if row and row["enabled"] else "incomplete" if row else "absent"
            return {"state": state, **({"id": row["id"]} if row and state == "connected" else {})}

    @app.post("/mail/onboard", status_code=201)
    async def onboard(request: Request):
        p = await owner(request, sensitive=True)
        v = await model(request, Onboard)
        with dev.enrolling(p.user_id, v.email):
            return await perform_onboard(request, p, v)

    async def perform_onboard(request, p, v):
        if not v.server_read_consent or not v.read:
            raise AuthFailure("mail_consent_required", 403)
        transport = runtime.transport_for(p, enrolling=v.email)
        transport.enrollment()
        transport.validate(v.email, v.provider, v.password.get_secret_value())
        with dev.store.lock:
            runtime.policy.session(p.user_id, p.session_id)
            account = dev.pending(p, v.email, v.provider, v.password.get_secret_value())
        if account is None:
            account = await anyio.to_thread.run_sync(
                lambda: runtime.register(p, v.email, v.provider, v.password.get_secret_value(), pending=True)
            )
        aid = account["id"]
        desired = {"interactive_read": v.read, "mail_send": v.send, "sent_persistence": v.sent}

        budget = ProbeBudget()

        def checkpoint():
            budget.check()
            with dev.store.lock:
                runtime.policy.session(p.user_id, p.session_id)
                row = runtime.policy.owned(p, aid, enabled=False)
                grants = runtime.policy.permissions(p, aid)
                if row["enabled"] or any(g["enabled"] or g["epoch"] for g in grants):
                    raise AuthFailure("onboarding_changed", 409)
                transport.enrollment()
                budget.check()

        def probe():
            checkpoint()
            reader = transport.reader(
                v.email,
                v.password.get_secret_value(),
                owner=p.user_id,
                account_id=aid,
                provider=v.provider,
                checkpoint=checkpoint,
            )
            reader.check_connection()
            if v.send:
                transport.smtp_probe(
                    v.email, v.password.get_secret_value(), provider=v.provider, checkpoint=checkpoint
                )
            checkpoint()

        def check():
            with budget:
                probe()

        try:
            await anyio.to_thread.run_sync(check)
            await owner(request)
            with dev.store.lock, dev.store.db:
                checkpoint()
                dev.store.db.execute(
                    "UPDATE connected_accounts SET enabled=1 WHERE id=? AND user_id=?", (aid, p.user_id)
                )
                # The account was never usable before this transaction; all consent epochs start at zero.
                for purpose, enabled in desired.items():
                    dev.store.db.execute(
                        "UPDATE mail_permissions SET enabled=?,epoch=1,updated=?,reason='onboarding_consent' WHERE user_id=? AND account_id=? AND purpose=?",
                        (int(enabled), int(time.time()), p.user_id, aid, purpose),
                    )
                for kind in ["imap", "smtp"] if v.send else ["imap"]:
                    dev.store.db.execute(
                        "INSERT OR REPLACE INTO dev_provider_checks VALUES(?,?,?,?,?)",
                        (p.user_id, aid, kind, 1, int(time.time())),
                    )
        except Exception as failure:
            # Only fresh, never-enabled enrollment metadata can be compensated; no mailbox/draft/outbox data existed.
            with dev.store.lock, dev.store.db:
                row = dev.store.db.execute(
                    "SELECT enabled,workspace_id FROM connected_accounts WHERE id=? AND user_id=?",
                    (aid, p.user_id),
                ).fetchone()
                if row and not row["enabled"]:
                    dev.store.db.execute(
                        "DELETE FROM mail_credentials WHERE user_id=? AND account_id=?", (p.user_id, aid)
                    )
                    dev.store.db.execute(
                        "DELETE FROM mail_permissions WHERE user_id=? AND account_id=?", (p.user_id, aid)
                    )
                    dev.store.db.execute(
                        "DELETE FROM connected_accounts WHERE id=? AND user_id=?", (aid, p.user_id)
                    )
                    slot = runtime.open(row["workspace_id"])
                    with slot.store.lock, slot.store.db:
                        slot.store.db.execute("DELETE FROM accounts WHERE id=?", (aid,))
            await owner(request)
            if isinstance(failure, TimeoutError) or time.monotonic() >= budget.deadline:
                raise AuthFailure("onboarding_timeout", 504) from None
            raise AuthFailure("connection_failed_permissions_revoked", 502) from None
        return {"id": aid, "connected": True, "permissions": runtime.policy.permissions(p, aid)}

    @app.post("/mail/accounts/{account}/connection-check/{kind}")
    @app.post("/mail/development/accounts/{account}/check/{kind}")
    async def check(account: str, kind: str, request: Request):
        diagnostic = request.url.path.startswith("/mail/development/")
        p = await owner(request, diagnostic)
        if kind not in {"imap", "smtp"}:
            raise AuthFailure("resource_not_found", 404)
        purpose = "interactive_read" if kind == "imap" else "mail_send"
        lease = runtime.policy.lease(p, account, [purpose])
        owned = runtime.policy.owned(p, account)
        with dev.store.lock:
            previous = dev.store.db.execute(
                "SELECT checked FROM dev_provider_checks WHERE user_id=? AND account_id=? AND kind=?",
                (p.user_id, account, kind),
            ).fetchone()
            if previous and time.time() - previous[0] < 2:
                raise AuthFailure("diagnostic_throttled", 429)

        def probe():
            with scope(lease):
                secret = runtime.policy.secret(lease)
                if kind == "imap":
                    runtime.reader(owned["email"], secret).check_connection()
                else:

                    def checkpoint():
                        with runtime.policy.guard(lease):
                            pass

                    runtime.transport_for(p).smtp_probe(
                        owned["email"], secret, provider=owned["provider"], checkpoint=checkpoint
                    )
                with runtime.policy.guard(lease):
                    pass

        try:
            await anyio.to_thread.run_sync(probe)
            ok = True
        except Exception:
            ok = False
        await owner(request, diagnostic)
        with runtime.policy.guard(lease), dev.store.db:
            dev.store.db.execute(
                "INSERT OR REPLACE INTO dev_provider_checks VALUES(?,?,?,?,?)",
                (p.user_id, account, kind, int(ok), int(time.time())),
            )
        return {
            "ok": ok,
            "kind": kind,
            "code": "connected" if ok else "connection_failed",
            "submission": False,
        }
