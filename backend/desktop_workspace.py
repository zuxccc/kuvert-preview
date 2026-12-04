"""Trusted native workspace routing. No copying/rekeying mail, drafts, MIME or Outbox."""

from contextlib import AsyncExitStack
import hashlib
import json
import os
from pathlib import Path

from .auth.native import NativeIdentity
from .auth.oidc import AuthFailure
from .desktop import DesktopSecrets, PipeAPI, WorkspaceLock
from .storage import Store


def owner_key(state):
    claims = state["claims"]
    return hashlib.sha256((claims["iss"] + "\0" + claims["sub"]).encode()).hexdigest()


class ScopedDesktopSecrets(DesktopSecrets):
    def __init__(self, namespace=None):
        super().__init__()
        self.namespace = namespace

    def put(self, account_id, password, remember=False):
        if not self.namespace:
            return super().put(account_id, password, remember)
        if remember:
            if self._backend is None:
                from fastapi import HTTPException

                raise HTTPException(409, "Системное хранилище недоступно. Пароль не сохранён.")
            try:
                self._backend.set_password("email-messenger-desktop/" + self.namespace, account_id, password)
            except Exception:
                from fastapi import HTTPException

                raise HTTPException(409, "Пароль не сохранён.") from None
        with self._lock:
            self._memory[account_id] = password
        return remember

    def get(self, account_id):
        if not self.namespace:
            return super().get(account_id)
        with self._lock:
            value = self._memory.get(account_id)
        if value is not None:
            return value
        if self._backend:
            try:
                return self._backend.get_password("email-messenger-desktop/" + self.namespace, account_id)
            except Exception:
                return None
        return None


class DesktopHost:
    def __init__(self, root, identity=None, api_factory=None):
        self.root = Path(root)
        self.global_lock = WorkspaceLock(self.root)
        try:
            self.identity = identity or NativeIdentity()
            self.api_factory = api_factory or (
                lambda root, secrets: PipeAPI(Store(root / "mail.sqlite3"), secret_store=secrets)
            )
            self.index_path = self.root / "workspace-bindings.json"
            self.index = {"original_owner": None, "profile_login_disabled": False}
            if self.index_path.exists():
                if self.index_path.is_symlink() or self.index_path.stat().st_size > 65536:
                    raise RuntimeError("invalid_workspace_bindings")
                self.index = json.loads(self.index_path.read_text())
                if (
                    set(self.index) != {"original_owner", "profile_login_disabled"}
                    or type(self.index["profile_login_disabled"]) is not bool
                ):
                    raise RuntimeError("invalid_workspace_bindings")
                owner = self.index.get("original_owner")
                if owner is not None and (
                    not isinstance(owner, str)
                    or len(owner) != 64
                    or any(c not in "0123456789abcdef" for c in owner)
                ):
                    raise RuntimeError("invalid_workspace_bindings")
            if self.index.get("profile_login_disabled"):
                self.identity.state = None
            self.api = None
            self.stack = None
            self.workspace_lock = None
            self.generation = 0
            self.scope = "legacy-local"
            self.active_owner = None
            self.ready = False
        except BaseException:
            self.global_lock.close()
            raise

    def save_index(self):
        temp = self.index_path.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(self.index, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, self.index_path)

    def target(self, state):
        if state:
            key = owner_key(state)
            if self.index["original_owner"] == key:
                return self.root, "legacy-local", None, key
            return self.root / "profiles" / key, "profile-" + key, key, key
        if self.index["original_owner"]:
            return self.root / "local-unbound", "local-unbound", "local-unbound", None
        return self.root, "legacy-local", None, None

    async def start(self):
        await self.open_workspace(self.identity.state)

    async def close_workspace(self):
        self.ready = False
        if self.stack:
            await self.stack.aclose()  # stop/drain original Sent worker before closing its SQLite
            self.stack = None
        if self.api:
            worker = self.api.app.state.sent_worker if hasattr(self.api.app.state, "sent_worker") else None
            if worker and worker.thread and worker.thread.is_alive():
                raise RuntimeError("workspace_worker_not_stopped")
            await self.api.client.aclose()
            vault = self.api.app.state.secrets
            if isinstance(vault, DesktopSecrets):
                with vault._lock:
                    vault._memory.clear()
            self.api.app.state.store.db.close()
            self.api = None
        if self.workspace_lock:
            self.workspace_lock.close()
            self.workspace_lock = None

    async def open_workspace(self, state):
        root, scope, namespace, key = self.target(state)
        if root != self.root:
            self.workspace_lock = WorkspaceLock(root)
        self.api = self.api_factory(root, ScopedDesktopSecrets(namespace))
        self.stack = AsyncExitStack()
        await self.stack.enter_async_context(self.api.app.router.lifespan_context(self.api.app))
        self.scope, self.active_owner = scope, key
        self.ready = True

    async def switch(self, state):
        self.generation += 1  # invalidate old requests BEFORE closing/opening resources
        self.ready = False  # failed drain/open must NEVER serve the previous owner's API
        await self.close_workspace()
        await self.open_workspace(state)

    def status(self):
        return self.identity.safe_status() | {
            "workspace_scope": self.scope,
            "workspace_generation": self.generation,
            "mode": "profile" if self.active_owner else "local",
            "workspace_ready": self.ready,
            "can_bind_original": bool(
                self.identity.state and not self.index["original_owner"] and self.scope != "legacy-local"
            ),
        }

    async def request(self, frame):
        path = frame.get("path", "")
        try:
            if path.startswith("/identity/"):
                return await self.identity_request(frame)
            supplied = frame.get("workspace_generation")
            legacy = (
                supplied is None
                and self.generation == 0
                and self.active_owner is None
                and self.scope == "legacy-local"
            )
            if not legacy and (type(supplied) is not int or supplied != self.generation):
                return {"status": 409, "body": {"code": "workspace_changed"}}
            if not self.ready or not self.api:
                return {"status": 503, "body": {"code": "workspace_unavailable"}}
            return await self.api.request({k: v for k, v in frame.items() if k != "workspace_generation"})
        except AuthFailure as error:
            return {"status": error.status, "body": {"code": error.code}}

    async def identity_request(self, frame):
        path, method = frame.get("path"), frame.get("method", "GET")
        try:
            body = json.loads(frame.get("body") or "{}")
        except Exception:
            raise AuthFailure("invalid_request", 422) from None
        if not isinstance(body, dict):
            raise AuthFailure("invalid_request", 422)
        if path not in {
            "/identity/status",
            "/identity/login",
            "/identity/activate",
            "/identity/local",
            "/identity/bind-original",
        } and (
            type(frame.get("workspace_generation")) is not int
            or frame.get("workspace_generation") != self.generation
        ):
            raise AuthFailure("workspace_changed", 409)
        if path == "/identity/status" and method == "GET":
            result = self.status()
        elif path == "/identity/login" and method == "POST":
            if set(body) - {"server", "label", "new_device"}:
                raise AuthFailure("invalid_request", 422)
            result = await self.identity.begin(
                body.get("server"), body.get("label", "Desktop"), body.get("new_device") is True
            )
        elif (
            path in {"/identity/activate", "/identity/local", "/identity/bind-original"} and method == "POST"
        ):
            if (
                set(body) - {"expected_generation", "confirm"}
                or type(body.get("expected_generation")) is not int
                or body.get("expected_generation") != self.generation
            ):
                raise AuthFailure("workspace_changed", 409)
            if path == "/identity/activate":
                state = await self.identity.activate_pending()
                self.index["profile_login_disabled"] = False
                self.save_index()
                await self.switch(state)
            elif path == "/identity/local":
                self.index["profile_login_disabled"] = True
                self.save_index()
                confirmed = await self.identity.logout()
                await self.switch(None)
            else:
                state = self.identity.state
                if body.get("confirm") is not True or not state or self.index["original_owner"] is not None:
                    raise AuthFailure("workspace_binding_denied", 403)
                await self.identity.call("GET", "/identity/native/session")
                if not self.ready:
                    raise AuthFailure("workspace_unavailable", 503)
                if self.api.app.state.store.accounts():
                    raise AuthFailure("profile_workspace_not_empty", 409)
                self.index["original_owner"] = owner_key(state)
                self.save_index()
                await self.switch(state)  # reference original SQLite; no copy/replay of any ledger
            result = self.status()
            if path == "/identity/local":
                result["provider_logout_confirmed"] = confirmed
        elif path == "/identity/check" and method == "POST":
            await self.identity.call("GET", "/identity/native/session")
            result = self.status()
        elif path == "/identity/devices" and method == "GET":
            result = await self.identity.call("GET", "/identity/native/devices")
        elif path == "/identity/devices/revoke" and method == "POST":
            if set(body) - {"device_id", "confirm_current"}:
                raise AuthFailure("invalid_request", 422)
            result = await self.identity.call("POST", "/identity/native/devices/revoke", body)
            if result.get("current"):
                self.identity.state = self.identity.offline_admission(self.identity.state)
                self.identity.error = "device_revoked"
                self.identity.vault.write(self.identity.state)
        elif path == "/identity/mailboxes/clear" and method == "POST":
            if set(body) != {"confirm"} or body.get("confirm") is not True:
                raise AuthFailure("metadata_consent_required", 403)
            result = await self.identity.call("POST", "/identity/native/mailboxes/clear", body)
        elif path == "/identity/mailboxes" and method == "GET":
            result = await self.identity.call("GET", "/identity/native/mailboxes")
        elif path == "/identity/mailboxes" and method == "POST":
            if (
                (set(body) != {"consent"} or body.get("consent") is not True)
                or not self.identity.state
                or not self.ready
                or self.active_owner != owner_key(self.identity.state)
            ):
                raise AuthFailure("metadata_consent_required", 403)
            # Only allowlisted metadata is assembled here; renderer cannot supply credentials/content.
            rows = [
                {"provider": r["provider"], "email": r["email"]} for r in self.api.app.state.store.accounts()
            ]
            result = await self.identity.call(
                "POST", "/identity/native/mailboxes", {"consent": True, "accounts": rows}
            )
        else:
            raise AuthFailure("operation_not_allowed", 403)
        return {"status": 200, "body": result}

    async def close(self):
        self.identity.close()
        await self.close_workspace()
        self.global_lock.close()  # failed drain retains ownership until the process exits
