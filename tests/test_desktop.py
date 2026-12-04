"""Desktop boundaries; synthetic mail only. No OS vault or provider accounts touched."""

import asyncio
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from backend.desktop import DesktopSecrets, PipeAPI, WorkspaceLock
from backend.storage import Store
from test_backend import FakeProvider, FakeSecrets


@pytest.fixture(autouse=True)
def disable_system_keyring(monkeypatch):
    import keyring
    from keyring.backends.fail import Keyring

    backend = Keyring()
    monkeypatch.setattr(keyring, "get_keyring", lambda: backend)


def test_workspace_single_owner_before_store_and_unicode_restart(tmp_path):
    root = tmp_path / "Пользователь ☂" / "mail"
    first = WorkspaceLock(root)
    with pytest.raises(RuntimeError, match="already_open"):
        WorkspaceLock(root)
    store = Store(root / "mail.sqlite3")
    account = store.add_account("synthetic@example.test")
    store.db.close()
    first.close()
    with_lock = WorkspaceLock(root)
    again = Store(root / "mail.sqlite3")
    assert again.account(account["id"])["email"] == "synthetic@example.test"
    again.db.close()
    with_lock.close()


def test_foreign_symlink_workspace_rejected(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "target")
    with pytest.raises(RuntimeError, match="unsafe"):
        WorkspaceLock(link)


def test_vault_failure_never_becomes_plaintext_or_saved_memory(monkeypatch):
    secret = DesktopSecrets()
    secret._backend = None
    with pytest.raises(Exception) as failure:
        secret.put("synthetic-id", "synthetic-password", True)
    assert failure.value.status_code == 409
    assert secret.get("synthetic-id") is None
    assert secret.put("synthetic-id", "synthetic-password", False) is False
    assert secret.get("synthetic-id") == "synthetic-password"


def test_os_backend_service_namespace_and_unavailable_save():
    secret = DesktopSecrets()

    class Backend:
        def set_password(self, service, account, password):
            assert service == "email-messenger-desktop"
            raise RuntimeError("synthetic-private-error")

        def get_password(self, *args):
            return None

    secret._backend = Backend()
    with pytest.raises(Exception) as failure:
        secret.put("test-id", "synthetic-password", True)
    assert "synthetic-private" not in str(failure.value)
    assert secret._memory == {}


def test_pipe_api_has_no_network_listener_cloud_or_foreign_routes(tmp_path):
    async def run():
        host = PipeAPI(
            Store(tmp_path / "mail.sqlite3"), secret_store=FakeSecrets(), provider_factory=FakeProvider
        )
        assert not any("web" in r.path or "oidc" in r.path for r in host.app.routes)
        for path in [
            "/../session",
            "//accounts",
            "/accounts/%2e%2e",
            "https://foreign.test",
            "/auth/login",
            "/accounts?a=b",
        ]:
            result = await host.request({"path": path})
            assert result["status"] == 403
        assert (await host.request({"path": "/accounts", "headers": {"Authorization": "other"}}))[
            "status"
        ] == 400
        assert (await host.request({"path": "/accounts", "method": "POST", "body": "x" * 512001}))[
            "status"
        ] == 413
        response = await host.client.get("/api/accounts")
        assert response.status_code == 401  # even internal HTTP requires capability
        assert (
            await host.client.get(
                "/api/accounts", headers={"Authorization": "Bearer " + host.token, "Host": "foreign.test"}
            )
        ).status_code == 403
        assert (
            await host.client.get(
                "/api/accounts",
                headers={"Authorization": "Bearer " + host.token, "Origin": "https://foreign.test"},
            )
        ).status_code == 403
        session = await host.request({"path": "/session"})
        assert session["status"] == 200 and session["body"]["sending_enabled"]
        assert host.token not in json.dumps(session)
        await host.client.aclose()
        host.app.state.store.db.close()

    asyncio.run(run())


def test_real_process_private_bootstrap_no_argv_token_and_eof_exit(tmp_path):
    process = subprocess.Popen(
        [sys.executable, "-m", "scripts.desktop.synthetic_smoke_entry"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    config = {"data_dir": str(tmp_path / "Приватная почта"), "nonce": "b" * 64}
    out, err = process.communicate(
        json.dumps(config) + "\n" + json.dumps({"id": 1, "path": "/session"}) + "\n", timeout=15
    )
    assert process.returncode == 0 and err == ""
    ready, session = map(json.loads, out.splitlines())
    assert ready == {"ready": True, "nonce": "b" * 64, "protocol": 1}
    assert session["id"] == 1 and session["status"] == 200
    assert "token" not in out and "password" not in out
    assert (Path(config["data_dir"]) / "mail.sqlite3").exists()


def test_bootstrap_rejects_relative_path(tmp_path):
    from backend.desktop import serve

    with pytest.raises(ValueError):
        asyncio.run(
            serve(io.StringIO(json.dumps({"data_dir": "relative", "nonce": "b" * 64}) + "\n"), io.StringIO())
        )


def test_private_pipe_chat_query_whitelist_and_headers_are_not_renderer_controlled(tmp_path):
    async def run():
        host = PipeAPI(Store(tmp_path / "mail.sqlite3"), secret_store=FakeSecrets())
        account = host.app.state.store.add_account("synthetic@example.test")
        result = await host.request({"path": f"/accounts/{account['id']}/drafts?chat_id=synthetic-chat"})
        assert result["status"] == 200
        assert (await host.request({"path": "/session", "headers": {"Host": "foreign"}}))["status"] == 400
        await host.client.aclose()
        host.app.state.store.db.close()

    asyncio.run(run())


def test_real_pipe_process_crash_restores_unknown_original_uuid_without_resend(tmp_path):
    import os
    from uuid import uuid4

    root = tmp_path / "crash-mail"
    env = {**os.environ, "N3_FAKE_SMTP_CRASH": "1"}

    def start():
        process = subprocess.Popen(
            [sys.executable, "scripts/desktop/synthetic_host.py"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        process.stdin.write(json.dumps({"data_dir": str(root), "nonce": "b" * 64}) + "\n")
        process.stdin.flush()
        assert json.loads(process.stdout.readline())["ready"]
        return process

    def call(process, path, method="GET", body=None):
        process.stdin.write(
            json.dumps(
                {
                    "id": 1,
                    "path": path,
                    "method": method,
                    "body": json.dumps(body) if body is not None else None,
                }
            )
            + "\n"
        )
        process.stdin.flush()
        raw = process.stdout.readline()
        return json.loads(raw) if raw else None

    process = start()
    try:
        account = call(
            process, "/accounts", "POST", {"email": "me@yandex.ru", "password": "synthetic-password"}
        )["body"]["id"]
        assert call(process, f"/accounts/{account}/sync", "POST", {})["status"] == 200
        chat = call(process, f"/accounts/{account}/chats")["body"]["chats"][0]["id"]
        request = str(uuid4())
        intent = {
            "request_id": request,
            "chat_id": chat,
            "mode": "new",
            "subject": "crash",
            "body": "synthetic immutable",
        }
        assert call(process, f"/accounts/{account}/send", "POST", intent) is None
        assert process.wait(timeout=5) == 17
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    process = start()
    try:
        result = call(process, f"/accounts/{account}/sends/{request}")
        assert result["body"]["send"]["status"] == "uncertain"
        assert result["body"]["send"]["request_id"] == request
        # The same crash callback remains armed. A duplicate must never reach it.
        duplicate = call(process, f"/accounts/{account}/send", "POST", intent)
        assert duplicate["body"]["send"]["status"] == "uncertain"
        process.stdin.close()
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_desktop_manual_sent_uses_account_consent_without_changing_smtp_ledger(tmp_path):
    from uuid import uuid4
    from backend.sent_adapter import SentEvidence
    from test_backend import message, snap
    from test_sending import FakeTransport

    class Sent:
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        def process(self, local, wire, claim=None):
            type(self).calls += 1
            assert claim() is True
            return SentEvidence("persisted", "synthetic_confirmed", "Sent", "1", "99")

    async def run():
        FakeProvider.fail = False
        FakeProvider.snapshots = [snap([message("1")]), snap([], "sent")]
        FakeTransport.calls, FakeTransport.failure, FakeTransport.callback = [], None, None
        host = PipeAPI(
            Store(tmp_path / "mail.sqlite3"),
            secret_store=FakeSecrets(),
            provider_factory=FakeProvider,
            transport_factory=FakeTransport,
            sent_factory=Sent,
        )

        async def call(path, method="GET", body=None):
            return await host.request(
                {"path": path, "method": method, "body": json.dumps(body) if body is not None else None}
            )

        account = (
            await call("/accounts", "POST", {"email": "me@yandex.ru", "password": "synthetic-password"})
        )["body"]["id"]
        assert (await call(f"/accounts/{account}/sync", "POST", {}))["status"] == 200
        chat = (await call(f"/accounts/{account}/chats"))["body"]["chats"][0]["id"]
        request = str(uuid4())
        result = await call(
            f"/accounts/{account}/send",
            "POST",
            {"request_id": request, "chat_id": chat, "mode": "new", "subject": "Sent", "body": "synthetic"},
        )
        assert result["body"]["send"]["status"] == "accepted" and len(FakeTransport.calls) == 1
        result = await call(f"/accounts/{account}/sends/{request}/sent", "POST", {"action": "persist"})
        assert result["status"] == 200 and result["body"]["send"]["sent_persistence"] == "persisted"
        assert Sent.calls == 1 and len(FakeTransport.calls) == 1
        assert host.app.state.sent_service.scope is None
        await host.client.aclose()
        host.app.state.store.db.close()

    asyncio.run(run())
