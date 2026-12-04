"""Private-pipe Mail Core host. Optional profile OIDC has a separate one-use callback."""

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sys

import httpx
from fastapi import HTTPException

from .app import create_app
from .secrets import SecretStore

MAX_FRAME = 512_000  # text-only JSON request; MIME policy is independent
MAX_REPLY = 32 * 1024 * 1024
PATH = re.compile(
    r"/(?:health|session|accounts(?:/[a-zA-Z0-9_-]{1,128}(?:/(?:unlock|folders|sync|send|drafts|draft-deletion-preview|draft-deletions|chats|sends)(?:/[a-zA-Z0-9_-]{1,128}(?:/(?:send|sent|diagnostics|active-thread))?)?)?)?)(?:\?(?:section=(?:inbox|dialogs)|view=(?:inbox|all)|offset=[0-9]{1,7}|chat_id=[A-Za-z0-9_-]{1,128}))?"
)


class WorkspaceLock:
    """Acquire before Store/Outbox startup recovery. OS releases after crashes."""

    def __init__(self, root):
        self.file = None
        root = Path(root)
        if root.is_symlink():
            raise RuntimeError("unsafe_data_directory")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt" and root.stat().st_uid != os.getuid():
            raise RuntimeError("foreign_data_directory")
        path = root / "desktop.lock"
        if path.is_symlink():
            raise RuntimeError("unsafe_workspace_lock")
        handle = path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                if not handle.read(1):
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            handle.close()
            raise RuntimeError("workspace_already_open") from None
        self.file = handle

    def close(self):
        if self.file:
            self.file.close()
            self.file = None


class DesktopSecrets(SecretStore):
    """OS-only persistence. Explicit memory-only is allowed; failed save is visible."""

    def put(self, account_id, password, remember=False):
        if remember:
            if self._backend is None:
                raise HTTPException(409, "Системное хранилище недоступно. Пароль не сохранён.")
            try:
                self._backend.set_password("email-messenger-desktop", account_id, password)
            except Exception:
                raise HTTPException(409, "Не удалось сохранить пароль в системном хранилище.") from None
        with self._lock:
            self._memory[account_id] = password
        return remember

    def get(self, account_id):
        with self._lock:
            value = self._memory.get(account_id)
        if value is not None:
            return value
        if self._backend:
            try:
                return self._backend.get_password("email-messenger-desktop", account_id)
            except Exception:
                pass
        return None


class PipeAPI:
    def __init__(self, store, secret_store=None, **kwargs):
        self.token = secrets.token_urlsafe(32)  # stays entirely inside the sidecar
        self.app = create_app(
            store=store,
            secret_store=secret_store or DesktopSecrets(),
            token=self.token,
            port=18765,
            sending_enabled=True,
            **kwargs,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
            base_url="http://127.0.0.1:18765",
        )
        self.operations = asyncio.Lock()
        self.enroll()

    def enroll(self):
        # Connecting a local account authorizes local user-initiated mail + Sent.
        accounts = frozenset(a["id"] for a in self.app.state.store.accounts())
        self.app.state.send_service.auto_accounts = accounts
        self.app.state.sent_service.auto_accounts = accounts
        # create_app's session response captures this set; return actual set below.

    async def request(self, frame):
        if not isinstance(frame, dict) or set(frame) - {"id", "method", "path", "body"}:
            return {"status": 400, "body": {"detail": "Некорректный запрос Desktop."}}
        path, method = frame.get("path", ""), frame.get("method", "GET")
        if (
            not isinstance(path, str)
            or not PATH.fullmatch(path)
            or method not in {"GET", "POST", "PUT", "DELETE"}
        ):
            return {"status": 403, "body": {"detail": "Операция Desktop не разрешена."}}
        body = frame.get("body")
        if body is not None and (not isinstance(body, str) or len(body.encode("utf-8")) > MAX_FRAME):
            return {"status": 413, "body": {"detail": "Слишком большой запрос редактора."}}
        # The pipe is serial; retain that guarantee even for direct in-process callers.
        async with self.operations:
            self.enroll()
            service = self.app.state.sent_service
            previous_scope = service.scope
            scoped = re.fullmatch(r"/accounts/([A-Za-z0-9_-]+)/sends/([A-Za-z0-9_-]+)/sent", path)
            if method == "POST" and scoped and scoped[1] in service.auto_accounts:
                # Local account consent permits explicit Sent reconciliation, not SMTP replay.
                # Existing handler/ledger still enforce accepted source and no uncertain APPEND retry.
                service.scope = (scoped[1], scoped[2])
            try:
                response = await self.client.request(
                    method,
                    "/api" + path,
                    content=body,
                    headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
                )
            finally:
                service.scope = previous_scope
        if len(response.content) > MAX_REPLY:
            return {"status": 413, "body": {"detail": "Слишком большой ответ. Уменьшите объём истории."}}
        try:
            data = response.json()
        except ValueError:
            data = {"detail": "Локальная операция не подтверждена. Проверьте её состояние."}
        if path == "/session" and response.status_code == 200:
            data["automatic_sent_accounts"] = sorted(self.app.state.send_service.auto_accounts)
            data["local_sent_consent"] = True
            data["sent_append_enabled"] = True
        return {"status": response.status_code, "body": data}


async def serve(reader, writer):
    """EOF (including native parent crash) drains current request, then exits."""
    bootstrap = reader.readline(8193)
    host = None
    try:
        config = json.loads(bootstrap)
        if set(config) != {"data_dir", "nonce"} or not re.fullmatch(r"[a-f0-9]{64}", config["nonce"]):
            raise ValueError
        root = Path(config["data_dir"])
        if not root.is_absolute():
            raise ValueError
        import warnings
        from authlib.deprecate import AuthlibDeprecationWarning

        # Protocol stderr stays diagnostic-only; dependency deprecations are covered by tests.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", AuthlibDeprecationWarning)
            from .desktop_workspace import DesktopHost

        host = DesktopHost(root)
        await host.start()
        writer.write(json.dumps({"ready": True, "nonce": config["nonce"], "protocol": 1}) + "\n")
        writer.flush()
        while True:
            raw = await asyncio.to_thread(reader.readline, MAX_FRAME + 1)
            if not raw:
                break
            if len(raw.encode("utf-8")) > MAX_FRAME or not raw.endswith("\n"):
                break
            try:
                frame = json.loads(raw)
                if not isinstance(frame, dict) or set(frame) - {
                    "id",
                    "method",
                    "path",
                    "body",
                    "workspace_generation",
                }:
                    reply = {"status": 400, "body": {"detail": "Недопустимый IPC запрос."}}
                else:
                    reply = await host.request(frame)
                reply["id"] = frame.get("id")
            except Exception:
                reply = {"status": 503, "body": {"detail": "Проверьте состояние операции перед повтором."}}
            writer.write(json.dumps(reply, ensure_ascii=True, separators=(",", ":")) + "\n")
            writer.flush()
    finally:
        if host:
            await host.close()


def main():
    os.umask(0o077)
    # stdout is protocol only. Do not persist raw exceptions or mail diagnostics.
    logging.disable(logging.CRITICAL)
    writer = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        try:
            asyncio.run(serve(sys.stdin, writer))
        except Exception:
            writer.write('{"ready":false,"error":"desktop_start_failed"}\n')
            writer.flush()
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
