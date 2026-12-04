"""One owned runtime per user. M1 stays unchanged and never receives public auth."""

import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import re
from pathlib import Path
import secrets
import threading
from uuid import UUID, uuid4

import httpx

from ..timing import timed, span
from ..app import create_app
from ..auth.control import PrincipalContext
from ..auth.oidc import AuthFailure
from ..sending import SendError
from ..storage import Store
from ..diagnostics import REASONS
from .probe_budget import ProbeBudget, CURRENT_PROBE
from .policy import Lease, MailPolicy

CURRENT = ContextVar("mail_owner_lease", default=None)


@contextmanager
def scope(lease):
    token = CURRENT.set(lease)
    try:
        yield
    finally:
        CURRENT.reset(token)


class ScopedStore(Store):
    def __init__(self, path, policy):
        self.policy = policy
        super().__init__(path)

    def sync(self, account_id, snapshots, limit):
        lease = CURRENT.get()
        if lease is None or lease.account_id != account_id:
            raise AuthFailure("owner_context_required", 403)
        with self.policy.guard(lease):
            budget = CURRENT_PROBE.get()
            if budget is not None:
                budget.check()
            return super().sync(account_id, snapshots, limit)


class ScopedVault:
    kind = "server_vault"

    def __init__(self, policy):
        self.policy = policy

    def get(self, account):
        lease = CURRENT.get()
        if lease is None or lease.account_id != account:
            raise AuthFailure("owner_context_required", 403)
        return self.policy.secret(lease)

    def put(self, *args, **kwargs):
        raise AuthFailure("use_credential_endpoint", 403)


class MailRuntime:
    """No network factory defaults. Transports are server-injected, never HTTP supplied."""

    def __init__(self, control, root: Path, transports=None, online_authorize=None, image_proxy=None):
        self.control, self.policy = control, MailPolicy(control)
        self.root = Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.owner_file = open(self.root / "runtime.lock", "a+b")
        try:
            fcntl.flock(self.owner_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.owner_file.close()
            raise RuntimeError("mail_runtime_already_owned") from None
        self.transports = transports
        self.online_authorize = online_authorize
        self.image_proxy = image_proxy
        self.slots = {}
        self.sync_attempts = {}
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.worker = None
        with control.lock, control.db:
            control.db.execute("""CREATE TABLE IF NOT EXISTS sent_authorities (
                user_id TEXT NOT NULL,account_id TEXT NOT NULL,request_id TEXT NOT NULL,
                session_id TEXT NOT NULL,epochs TEXT NOT NULL,
                PRIMARY KEY(user_id,account_id,request_id))""")
            # Interrupted read jobs may retry only while their original session and epochs remain valid.
            control.db.execute("UPDATE mail_jobs SET state='pending',reason='restart' WHERE state='running'")

    @property
    def read_only(self):
        return bool(getattr(self.transports, "read_only", False))

    @property
    def real_mail(self):
        return bool(getattr(self.transports, "real_mail", False))

    def transport_for(self, principal, enrolling=None):
        if hasattr(self.transports, "owner"):
            return self.transports.owner(principal.user_id, enrolling)
        return self.transports

    def require_operation(self, method, tail, principal=None):
        if (
            (
                bool(getattr(self.transport_for(principal), "read_only", False))
                if principal is not None
                else self.read_only
            )
            and method == "POST"
            and (
                tail == "send" or tail.endswith("/send") or tail.endswith("/sent") or tail.startswith("jobs/")
            )
        ):
            raise AuthFailure("real_send_disabled", 403)

    def listing(self, principal):
        rows = self.policy.listing(principal)
        if not self.real_mail:
            return rows
        for row in rows:
            with self.control.lock:
                self.policy.owned(principal, row["id"], enabled=False)
                row["credential_available"] = bool(
                    self.control.db.execute(
                        "SELECT 1 FROM mail_credentials WHERE user_id=? AND account_id=?",
                        (principal.user_id, row["id"]),
                    ).fetchone()
                )
            slot = self.open(row["workspace_id"])
            saved = slot.store.account(row["id"])
            row.update(
                last_sync=saved["last_sync"],
                error=saved["error"],
                coverage=saved["coverage"],
                limit=saved["sync_limit"],
                freshness="current"
                if row["id"] in slot.app.state.synced_accounts and not saved["error"]
                else "stale",
                status="stored" if row["credential_available"] else "locked",
            )
        return rows

    def require_transports(self):
        if self.transports is None:
            raise AuthFailure("mail_network_disabled", 403)

    @timed("workspace")
    def open(self, workspace):
        workspace = str(UUID(workspace))
        with self.lock:
            if self.stop_event.is_set():
                raise AuthFailure("mail_runtime_stopped", 503)
            if workspace not in self.slots:
                store = ScopedStore(self.root / workspace / "mail.sqlite3", self.policy)
                token = secrets.token_urlsafe(32)
                app = create_app(
                    store=store,
                    token=token,
                    secret_store=ScopedVault(self.policy),
                    sending_enabled=not self.read_only,
                    provider_factory=self.reader,
                    transport_factory=self.sender,
                    sent_factory=self.sent,
                )
                slot = type("WorkspaceSlot", (), {})()
                slot.store, slot.app, slot.token = store, app, token
                slot.execution = threading.Lock()
                original_cache = app.state.sent_service.cache_evidence

                def guarded_cache(account, evidence):
                    try:
                        with self.policy.guard(CURRENT.get()):
                            original_cache(account, evidence)
                    except AuthFailure:
                        # Confirmed remote write still belongs in the durable ledger, not a revoked mail view.
                        return

                app.state.sent_service.cache_evidence = guarded_cache
                original_process = app.state.sent_service.process

                def guarded_process(account, request, **kwargs):
                    if kwargs.get("automatic"):
                        lease = self.sent_authority(CURRENT.get().user_id, account, request)
                    else:
                        lease = CURRENT.get()
                    with scope(lease), self.policy.guard(lease):
                        pass
                    with scope(lease):
                        return original_process(account, request, **kwargs)

                app.state.sent_service.process = guarded_process
                self.slots[workspace] = slot
            return self.slots[workspace]

    def reader(self, email, password):
        self.require_transports()
        lease = CURRENT.get()
        with self.policy.guard(lease):
            owned = self.policy.owned(self.principal(lease), lease.account_id)

            def checkpoint():
                with self.policy.guard(lease):
                    pass

            delegate = self.transport_for(self.principal(lease)).reader(
                email,
                password,
                owner=lease.user_id,
                account_id=lease.account_id,
                **({"provider": owned["provider"], "checkpoint": checkpoint} if self.real_mail else {}),
            )
        policy = self.policy
        runtime_read_only = self.real_mail

        class Reader:
            def check_connection(self):
                with policy.guard(lease):
                    pass
                return delegate.check_connection()

            def list_folders(self):
                with policy.guard(lease):
                    pass
                value = delegate.list_folders()
                with policy.guard(lease):
                    return value

            def fetch(self, *args, **kwargs):
                if (
                    getattr(delegate, "profile", None) is not None
                    and runtime_read_only
                    and not 1 <= args[0] <= 50
                ):
                    raise AuthFailure("mail_read_limit", 422)
                with policy.guard(lease):
                    pass
                value = delegate.fetch(*args, **kwargs)
                with policy.guard(lease):
                    return value

        return Reader()

    def sender(self, email, password):
        self.require_transports()
        lease = CURRENT.get()
        policy = self.policy
        runtime = self

        class Sender:
            def send(self, prepared):
                try:
                    with policy.guard(lease):
                        owned = policy.owned(runtime.principal(lease), lease.account_id)

                        def checkpoint():
                            with policy.guard(lease):
                                pass

                        delegate = runtime.transport_for(runtime.principal(lease)).sender(
                            email,
                            password,
                            owner=lease.user_id,
                            account_id=lease.account_id,
                            **(
                                {"provider": owned["provider"], "checkpoint": checkpoint}
                                if runtime.real_mail
                                else {}
                            ),
                        )
                except AuthFailure:
                    raise SendError(
                        "Отправка не начата: доступ отозван.", "permission_revoked", "failed"
                    ) from None
                if runtime.real_mail and getattr(
                    runtime.transport_for(runtime.principal(lease)), "personal_delivery", False
                ):
                    from datetime import datetime, timezone

                    now = datetime.now(timezone.utc)
                    slot = runtime.open(lease.workspace_id)
                    with slot.store.lock:
                        rows = slot.store.db.execute(
                            "SELECT payload,created FROM outgoing WHERE account_id=? ORDER BY created DESC LIMIT 21",
                            (lease.account_id,),
                        ).fetchall()
                    ages = [
                        (now - datetime.fromisoformat(row["created"].replace("Z", "+00:00"))).total_seconds()
                        for row in rows
                        if json.loads(row["payload"]).get("message_id") != prepared.message_id
                    ]
                    if sum(age < 3600 for age in ages) >= 20 or any(age < 5 for age in ages):
                        raise SendError(
                            "Лимит личной отправки: интервал 5 секунд, до 20 попыток в час.",
                            "personal_send_rate_limited",
                            "failed",
                        )
                # SMTP result is recorded even if authorization changes during DATA.
                return delegate.send(prepared)

        return Sender()

    def sent(self, email, password, allow_append=False):
        self.require_transports()
        lease = CURRENT.get()
        with self.policy.guard(lease):
            owned = self.policy.owned(self.principal(lease), lease.account_id)

            def checkpoint():
                with self.policy.guard(lease):
                    pass

            delegate = self.transport_for(self.principal(lease)).sent(
                email,
                password,
                allow_append=allow_append,
                owner=lease.user_id,
                account_id=lease.account_id,
                **({"provider": owned["provider"], "checkpoint": checkpoint} if self.real_mail else {}),
            )
        policy = self.policy

        class Sent:
            def process(self, local, wire, claim=None):
                with policy.guard(lease):
                    pass

                def guarded_claim():
                    try:
                        with policy.guard(lease):
                            return claim() if claim else False
                    except AuthFailure:
                        return False

                return delegate.process(local, wire, guarded_claim if claim else None)

        return Sent()

    def register(self, principal, email, provider, password, pending=False):
        self.require_transports()
        if self.real_mail:
            transport = self.transport_for(principal, enrolling=email)
            transport.enrollment()
            transport.validate(email, provider, password)
        workspace = self.policy.workspace(principal)
        slot = self.open(workspace)
        with slot.execution:
            with self.control.lock:
                self.policy.session(principal.user_id, principal.session_id)
                if (
                    self.real_mail
                    and self.control.db.execute(
                        "SELECT count(*) FROM connected_accounts WHERE user_id=?", (principal.user_id,)
                    ).fetchone()[0]
                    >= 5
                ):
                    raise AuthFailure("mail_account_limit", 409)
                if self.control.db.execute(
                    "SELECT 1 FROM connected_accounts WHERE user_id=? AND email=?",
                    (principal.user_id, email),
                ).fetchone():
                    raise AuthFailure("mail_account_conflict", 409)
                account = slot.store.add_account(email, provider)
                self.policy.bind(principal, workspace, account["id"], provider, email, password)
                if pending:
                    with self.control.db:
                        self.control.db.execute(
                            "UPDATE connected_accounts SET enabled=0 WHERE id=? AND user_id=?",
                            (account["id"], principal.user_id),
                        )
        return {"id": account["id"], "provider": provider, "email": email, "enabled": True}

    @staticmethod
    def reading_links(value, lease):
        if isinstance(value, dict):
            for message in value.get("messages", []):
                if message.get("html_body") and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", message.get("id", "")):
                    message["html_document"] = f"/mail/accounts/{lease.account_id}/messages/{message['id']}/html"
        return value

    async def dispatch(self, lease, method, tail, query="", body=b""):
        self.require_transports()
        self.require_operation(method, tail, self.principal(lease))
        if self.real_mail:
            transport = self.transport_for(self.principal(lease))
            if (method == "POST" and tail == "sync") or (method == "GET" and tail == "folders"):
                transport.enrollment()
            owned = self.policy.owned(self.principal(lease), lease.account_id)
            transport.validate(owned["email"], owned["provider"])
            if method == "POST" and tail == "sync":
                limit = json.loads(body).get("limit", 50)
                if type(limit) is not int or not 1 <= limit <= 50:
                    raise AuthFailure("mail_read_limit", 422)
        with self.policy.guard(lease):
            pass
        slot = self.open(lease.workspace_id)
        import anyio

        # Cached chat reads use Store's existing SQLite/projection lock, never the
        # provider execution slot or mutable Sent capability. Keep navigation usable
        # while a bounded IMAP/SMTP operation owns that slot.
        if (
            self.real_mail
            and method == "GET"
            and (
                tail == "chats"
                or re.fullmatch(r"chats/[A-Za-z0-9_-]{1,128}", tail)
                or re.fullmatch(r"sends/[a-fA-F0-9-]{36}(?:/diagnostics)?", tail)
            )
        ):
            with scope(lease):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=slot.app), base_url="http://127.0.0.1:8765"
                ) as client:
                    response = await client.get(
                        "/api/accounts/" + lease.account_id + "/" + tail,
                        params=query,
                        headers={"Authorization": "Bearer " + slot.token},
                    )
            with self.policy.guard(lease):
                pass
            value = self.reading_links(response.json(), lease)
            if response.status_code >= 400:
                value = {"code": "mail_operation_failed"}
            return response.status_code, value

        sync_key = (lease.user_id, lease.account_id)
        sync_id = json.loads(body or b"{}").get("operation_id") if method == "POST" and tail == "sync" else None
        if sync_id is not None:
            try:
                sync_id = str(UUID(sync_id))
            except (ValueError, TypeError, AttributeError):
                raise AuthFailure("invalid_mail_request", 422) from None
        sync_id = sync_id or (str(uuid4()) if method == "POST" and tail == "sync" else None)
        if self.real_mail:
            if not slot.execution.acquire(blocking=False):
                raise AuthFailure("mail_busy", 409)
        else:
            await anyio.to_thread.run_sync(slot.execution.acquire)
        sync_budget = ProbeBudget(90) if self.real_mail and method == "POST" and tail == "sync" else None
        if method == "POST" and tail == "sync":
            with self.control.lock:
                self.sync_attempts[sync_key] = {"state": "running", "operation_id": sync_id}
        try:
            with scope(lease), self.policy.guard(lease):
                pass
            with scope(lease):
                # Only explicit permission at enrollment permits automatic NEW Sent work.
                slot.app.state.send_service.auto_accounts = frozenset()
                if method == "POST" and (tail == "send" or tail.endswith("/send")):
                    intent = json.loads(body)
                    if not isinstance(intent.get("request_id"), str):
                        raise AuthFailure("invalid_mail_request", 422)
                    try:
                        p = self.principal(lease)
                        sent_lease = self.policy.lease(
                            p, lease.account_id, ["interactive_read", "sent_persistence"]
                        )
                        with self.control.lock, self.control.db:
                            self.control.db.execute(
                                "INSERT OR IGNORE INTO sent_authorities VALUES(?,?,?,?,?)",
                                (
                                    lease.user_id,
                                    lease.account_id,
                                    intent["request_id"],
                                    lease.session_id,
                                    json.dumps(sent_lease.epochs),
                                ),
                            )
                        slot.app.state.send_service.auto_accounts = frozenset({lease.account_id})
                    except AuthFailure:
                        pass
                slot.app.state.sent_service.scope = None
                if (
                    method == "POST"
                    and tail.endswith("/sent")
                    and json.loads(body).get("action") == "persist"
                ):
                    slot.app.state.sent_service.scope = (lease.account_id, tail.split("/")[1])
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=slot.app), base_url="http://127.0.0.1:8765"
                ) as client:
                    from contextlib import nullcontext
                    with span("core"), sync_budget if sync_budget else nullcontext():
                        response = await client.request(
                            method,
                            "/api/accounts/" + lease.account_id + "/" + tail,
                            params=query,
                            content=body,
                            headers={
                                "Authorization": "Bearer " + slot.token,
                                "Content-Type": "application/json",
                            },
                        )
                with self.policy.guard(lease):
                    pass
                value = self.reading_links(response.json(), lease)
                if method == "POST" and tail == "sync":
                    reason = response.headers.get("X-Sync-Reason", "provider_error")
                    reason = reason if reason in REASONS else "provider_error"
                    code = ("sync_timeout" if sync_budget and time.monotonic() >= sync_budget.deadline else
                            {"network_timeout":"sync_timeout", "dns_failed":"sync_dns_failed", "authentication_failed":"sync_auth_failed",
                             "network_io":"sync_network_failed", "connection_lost":"sync_network_failed", "tls_failed":"sync_tls_failed", "tls_verification_failed":"sync_tls_failed"}.get(reason, "sync_imap_failed" if response.status_code == 502 else "mail_operation_failed"))
                    with self.control.lock:
                        self.sync_attempts[sync_key] = {"state": "succeeded" if response.status_code < 400 else "failed", "code": code if response.status_code >= 400 else "", "operation_id": sync_id}
                    if response.status_code >= 400:
                        value = {"code": code}
                if response.status_code >= 400:
                    # Never forward transport/exception descriptions from an adapter.
                    value = {k: v for k, v in value.items() if k in {"code", "send", "active_thread_id"}}
                    value.setdefault("code", "mail_operation_failed")
                return response.status_code, value
        finally:
            if method == "POST" and tail == "sync":
                with self.control.lock:
                    if self.sync_attempts.get(sync_key, {}).get("state") == "running":
                        self.sync_attempts[sync_key] = {"state":"failed", "code":"sync_interrupted", "operation_id":sync_id}
            slot.app.state.sent_service.scope = None
            slot.execution.release()

    def principal(self, lease):
        with self.policy.guard(lease):
            row = self.control.db.execute(
                "SELECT auth_time FROM sessions WHERE id=?", (lease.session_id,)
            ).fetchone()
            return PrincipalContext(lease.user_id, lease.session_id, "", row[0], "mfa", "active")

    def sent_authority(self, user, account, request):
        with self.control.lock:
            row = self.control.db.execute(
                "SELECT * FROM sent_authorities WHERE user_id=? AND account_id=? AND request_id=?",
                (user, account, request),
            ).fetchone()
            if row is None:
                raise AuthFailure("sent_authority_missing", 403)
            p = PrincipalContext(user, row["session_id"], "", 0, "mfa", "active")
            owned = self.policy.owned(p, account)
            lease = Lease(
                user,
                row["session_id"],
                account,
                owned["workspace_id"],
                tuple(tuple(e) for e in json.loads(row["epochs"])),
            )
        with self.policy.guard(lease):
            return lease

    async def authorize_online(self, lease):
        with self.policy.guard(lease):
            pass
        if self.online_authorize is None:
            raise AuthFailure("background_authorization_unavailable", 503)
        await self.online_authorize(lease)
        with self.policy.guard(lease):
            pass

    def run_jobs_once(self):
        self.require_transports()
        if self.read_only:
            return 0
        c = self.control
        with c.lock:
            jobs = (
                []
                if self.real_mail
                else [
                    dict(r)
                    for r in c.db.execute(
                        "SELECT * FROM mail_jobs WHERE state='pending' ORDER BY created,id LIMIT 20"
                    )
                ]
            )
        for job in jobs:
            try:
                p = PrincipalContext(job["user_id"], job["session_id"], "", 0, "mfa", "active")
                owned = self.policy.owned(p, job["account_id"])
                lease = Lease(
                    job["user_id"],
                    job["session_id"],
                    job["account_id"],
                    owned["workspace_id"],
                    tuple(tuple(e) for e in json.loads(job["epochs"])),
                )
                asyncio.run(self.authorize_online(lease))
                with self.policy.guard(lease), c.db:
                    if (
                        c.db.execute(
                            "UPDATE mail_jobs SET state='running' WHERE id=? AND state='pending'",
                            (job["id"],),
                        ).rowcount
                        != 1
                    ):
                        continue
                status, _ = asyncio.run(self.dispatch(lease, "POST", "sync", body=b'{"limit":50}'))
                state = "done" if status == 200 else "failed"
            except AuthFailure:
                state = "blocked"
            except Exception:
                state = "failed"
            with c.lock, c.db:
                c.db.execute("UPDATE mail_jobs SET state=?,reason=? WHERE id=?", (state, state, job["id"]))
        # Reuse the original SentWorker + ledger; no second send/outcome queue.
        with c.lock:
            authorities = [
                dict(r)
                for r in c.db.execute("SELECT * FROM sent_authorities ORDER BY user_id,account_id,request_id")
            ]
        for row in authorities:
            try:
                lease = self.sent_authority(row["user_id"], row["account_id"], row["request_id"])
                with self.policy.guard(lease):
                    slot = self.open(lease.workspace_id)
                with slot.execution, scope(lease), self.policy.guard(lease):
                    state = slot.app.state.sent_service.outbox.sent_state.get(
                        lease.account_id, row["request_id"]
                    )
                    if not state or state["job_state"] != "pending":
                        continue
                asyncio.run(self.authorize_online(lease))
                with slot.execution, scope(lease):
                    slot.app.state.sent_service.auto_accounts = frozenset({lease.account_id})
                    slot.app.state.sent_worker.run_once()
            except AuthFailure:
                continue
        return len(jobs)

    def start(self):
        if self.transports is None or self.worker is not None or self.read_only:
            return

        def run():
            while not self.stop_event.wait(1):
                try:
                    self.run_jobs_once()
                except Exception:
                    # No raw exceptions/credentials/mail in logs; durable state stays authoritative.
                    self.stop_event.set()

        self.worker = threading.Thread(target=run, daemon=True, name="owned-mail-worker")
        self.worker.start()

    def close(self):
        if self.image_proxy is not None:
            self.image_proxy.close()
        self.stop_event.set()
        if self.worker:
            self.worker.join(timeout=30)
            if self.worker.is_alive():
                raise RuntimeError("mail_worker_still_active")
        with self.lock:
            for slot in self.slots.values():
                slot.app.state.sent_worker.stop()
                if not slot.execution.acquire(timeout=30):
                    raise RuntimeError("workspace_request_still_active")
                try:
                    slot.store.db.close()
                finally:
                    slot.execution.release()
            self.slots.clear()
            fcntl.flock(self.owner_file, fcntl.LOCK_UN)
            self.owner_file.close()
