"""Durable background Sent tasks, only synthetic IMAP/SMTP and temp SQLite."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from backend.app import create_app
from backend.sent_state import SentState
from backend.storage import Store
from backend.sending import SendError
from test_backend import TestClient, message, snap
from test_sent_persistence import env as env, send, sent, history, Client


def enable(env):
    app, account = env[2], env[4]
    app.state.send_service.auto_accounts = frozenset({account})
    app.state.sent_service.auto_accounts = frozenset({account})
    return app.state.sent_worker


def state(env, data):
    return env[2].state.send_service.outbox.sent_state.get(env[4], data["request_id"])


def restart(env, *, enabled=True, secrets=None):
    server, old, previous, _, account, _ = env
    previous.state.sent_worker.stop()
    app = create_app(
        store=Store(old.path),
        provider_factory=server.reader,
        secret_store=secrets or previous.state.secrets,
        token="test-token",
        sending_enabled=False,
        transport_factory=server.smtp,
        automatic_sent_accounts=[account] if enabled else [],
    )
    return app


def wait_until(predicate):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if predicate():
            return
        threading.Event().wait(0.01)
    assert predicate()


@pytest.mark.parametrize("auto_copy", [False, True])
def test_background_completes_after_browser_stops_and_keeps_one_outgoing(env, auto_copy):
    server = env[0]
    server.auto_copy = auto_copy
    worker = enable(env)
    worker.start()
    try:
        data, response = send(env)
        assert response.status_code == 202 and response.json()["send"]["status"] == "accepted"
        # No further HTTP request is needed for background completion.
        wait_until(lambda: state(env, data)["job_state"] == "done")
        assert state(env, data)["state"] == "persisted"
        assert len(server.append_wires) == (0 if auto_copy else 1)
        assert server.smtp_calls == 1
        assert len([m for m in history(env)["messages"] if m["direction"] == "outgoing"]) == 1
        assert env[3].post(f"/api/accounts/{env[4]}/sync", json={}).status_code == 200
        assert len([m for m in history(env)["messages"] if m["direction"] == "outgoing"]) == 1
    finally:
        worker.stop()


def test_http_does_not_wait_for_append_and_user_can_continue(env):
    server = env[0]
    server.pause_append = True
    worker = enable(env)
    worker.start()
    try:
        data, response = send(env)
        assert response.status_code == 202 and response.json()["send"]["status"] == "accepted"
        assert server.append_entered.wait(3)
        assert state(env, data)["job_state"] == "probing"
        # HTTP and local thread/draft state remain accessible while IMAP waits.
        assert env[3].get(f"/api/accounts/{env[4]}/chats").status_code == 200
        assert env[3].post(f"/api/accounts/{env[4]}/send", json=data).json()["send"]["status"] == "accepted"
        assert server.smtp_calls == 1
    finally:
        server.append_release.set()
        worker.stop()
    assert state(env, data)["state"] == "persisted"


@pytest.mark.parametrize("interrupted_probe", [False, True])
def test_restart_after_accepted_or_before_append_resumes_only_enrolled_job(env, interrupted_probe):
    enable(env)
    data, response = send(env)
    assert response.json()["send"]["sent_job_state"] == "pending"
    if interrupted_probe:
        with env[1].lock, env[1].db:
            env[1].db.execute("UPDATE sent_persistence SET job_state='probing'")
    app = restart(env)
    assert app.state.sent_worker.run_once()
    result = app.state.send_service.outbox.sent_state.get(env[4], data["request_id"])
    assert result["state"] == "persisted" and result["job_state"] == "done"
    assert len(env[0].append_wires) == 1 and env[0].smtp_calls == 1
    assert not app.state.sent_worker.run_once()


@pytest.mark.parametrize("mode", ["timeout", "lost_ack"])
def test_unknown_append_is_stopped_on_restart_and_late_copy_is_readonly(env, mode):
    worker = enable(env)
    env[0].mode = mode
    data, _ = send(env)
    assert worker.run_once()
    assert state(env, data)["state"] == "uncertain" and state(env, data)["job_state"] == "stopped"
    app = restart(env)
    assert not app.state.sent_worker.run_once()
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer test-token"})
    result = client.post(f"/api/accounts/{env[4]}/sends/{data['request_id']}/sent", json={"action": "check"})
    assert result.json()["send"]["sent_persistence"] == ("persisted" if mode == "lost_ack" else "uncertain")
    assert len(env[0].append_wires) == 1 and env[0].smtp_calls == 1


def test_crash_with_durable_append_claim_never_requeues_write(env):
    enable(env)
    data, _ = send(env)
    ledger = env[2].state.send_service.outbox.sent_state
    with env[1].lock, env[1].db:
        env[1].db.execute("UPDATE sent_persistence SET job_state='probing'")
    assert ledger.claim(env[4], data["request_id"])
    app = restart(env)
    recovered = app.state.send_service.outbox.sent_state.get(env[4], data["request_id"])
    assert recovered["state"] == "uncertain" and recovered["job_state"] == "stopped"
    assert not app.state.sent_worker.run_once() and not env[0].append_wires
    assert env[0].smtp_calls == 1


def test_concurrent_worker_ticks_cannot_append_same_job_twice(env):
    worker = enable(env)
    data, _ = send(env)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: worker.run_once(), range(2)))
    assert results.count(True) == 1
    assert state(env, data)["job_state"] == "done"
    assert len(env[0].append_wires) == 1 and env[0].smtp_calls == 1


def test_search_failure_stops_job_without_retry_or_outbox_loss(env, monkeypatch):
    worker = enable(env)
    data, _ = send(env)
    original = Client.uid

    def uid(self, command, *args):
        if command == "search":
            return "NO", [b"PRIVATE response"]
        return original(self, command, *args)

    monkeypatch.setattr(Client, "uid", uid)
    assert worker.run_once()
    assert state(env, data)["state"] == "failed" and state(env, data)["job_state"] == "stopped"
    assert state(env, data)["attempt_count"] == 0
    assert not worker.run_once() and not env[0].append_wires
    assert len([m for m in history(env)["messages"] if m["direction"] == "outgoing"]) == 1
    monkeypatch.setattr(Client, "uid", original)
    assert sent(env, data).json()["send"]["sent_persistence"] == "pending"
    assert not worker.run_once()  # read-only recovery never re-enrolls a stopped write
    assert env[0].smtp_calls == 1


def test_large_sent_folder_fallback_stops_before_all_inventory(env, monkeypatch):
    worker = enable(env)
    data, _ = send(env)
    original_select, original_uid = Client.select, Client.uid
    searches = []

    def select(self, folder, readonly=False):
        original_select(self, folder, readonly)
        return "OK", [b"101"]

    def uid(self, command, *args):
        if command == "search":
            searches.append(args)
            return "NO", []
        return original_uid(self, command, *args)

    monkeypatch.setattr(Client, "select", select)
    monkeypatch.setattr(Client, "uid", uid)
    assert worker.run_once()
    assert all(args != (None, "ALL") for args in searches)
    assert state(env, data)["reason_code"] == "sent_search_limit"
    assert state(env, data)["attempt_count"] == 0 and not env[0].append_wires


def test_default_off_old_rows_never_enrolled_and_restart_without_permission_pauses(env):
    old, _ = send(env)
    assert state(env, old) is None
    worker = enable(env)
    assert not worker.run_once() and not env[0].append_wires
    new, _ = send(env)
    assert state(env, new)["auto_enrolled"] == 1
    app = restart(env, enabled=False)
    assert not app.state.sent_worker.run_once()
    assert app.state.send_service.outbox.sent_state.get(env[4], old["request_id"]) is None
    assert not env[0].append_wires and env[0].smtp_calls == 2


def test_only_specific_account_new_sends_enroll(env):
    enable(env)
    server, store, app, client, account, _ = env
    second = store.add_account("second@yandex.ru")["id"]
    app.state.secrets.put(second, "synthetic", False)
    store.sync(second, [snap([message("91", to="second@yandex.ru")]), snap([], "sent")], 50)
    chat = client.get(f"/api/accounts/{second}/chats").json()["chats"][0]["id"]
    result = client.post(
        f"/api/accounts/{second}/send",
        json={
            "request_id": str(uuid4()),
            "chat_id": chat,
            "mode": "new",
            "subject": "Second",
            "body": "Body",
        },
    )
    assert result.status_code == 202
    assert not result.json()["send"]["sent_automatic"]
    assert not app.state.sent_worker.run_once()
    first, _ = send(env)
    assert app.state.sent_worker.run_once() and state(env, first)["job_state"] == "done"
    assert len(server.append_wires) == 1 and server.smtp_calls == 2
    assert (
        client.get("/api/session").json()["automatic_sent_accounts"] == []
    )  # fixture modifies services only


def test_acceptance_and_task_transition_roll_back_together(env):
    enable(env)
    store, app, account = env[1], env[2], env[4]
    original = app.state.send_service.outbox.finish

    def fail_after_acceptance(account_id, request_id, status, reason):
        with store.lock, store.db:
            store.db.execute("""CREATE TRIGGER reject_pending BEFORE UPDATE OF job_state ON sent_persistence
                WHEN NEW.job_state='pending' BEGIN SELECT RAISE(ABORT,'synthetic'); END""")
        return original(account_id, request_id, status, reason)

    app.state.send_service.outbox.finish = fail_after_acceptance
    data, result = send(env)
    assert result.status_code == 503
    row = app.state.send_service.outbox.get(account, data["request_id"])
    assert row["status"] == "in_flight"  # no false local acceptance after rollback
    assert state(env, data)["job_state"] == "reserved"
    assert not app.state.sent_worker.run_once() and env[0].smtp_calls == 1
    with store.lock, store.db:
        store.db.execute("DROP TRIGGER reject_pending")
    recovered = restart(env)
    assert recovered.state.send_service.outbox.get(account, data["request_id"])["status"] == "uncertain"
    assert not recovered.state.sent_worker.run_once() and not env[0].append_wires


def test_additive_migration_retains_existing_ledger_without_enrollment(tmp_path):
    store = Store(tmp_path / "old.db")
    with store.lock, store.db:
        store.db.execute("""CREATE TABLE sent_persistence(account_id TEXT,request_id TEXT,state TEXT,
            reason_code TEXT,attempt_count INTEGER,folder TEXT,uidvalidity TEXT,uid TEXT,
            PRIMARY KEY(account_id,request_id))""")
        store.db.execute(
            "INSERT INTO sent_persistence VALUES('a','r','persisted','append_confirmed',1,'F','10','20')"
        )
    row = SentState(store).get("a", "r")
    assert row["auto_enrolled"] == 0 and row["job_state"] == "none"
    assert (row["state"], row["folder"], row["uid"]) == ("persisted", "F", "20")


def test_lifespan_starts_and_stops_worker(env):
    worker = enable(env)
    data, _ = send(env)

    async def lifecycle():
        async def heartbeat():
            while True:
                await asyncio.sleep(0.01)

        pulse = asyncio.create_task(heartbeat())
        try:
            async with env[2].router.lifespan_context(env[2]):
                deadline = time.monotonic() + 4
                while state(env, data)["job_state"] != "done" and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                assert state(env, data)["job_state"] == "done"
        finally:
            pulse.cancel()

    asyncio.run(lifecycle())
    assert worker.thread is not None and not worker.thread.is_alive()
    assert len(env[0].append_wires) == 1


def test_smtp_rejection_never_schedules_imap(env):
    worker = enable(env)

    def factory(*args):
        class Transport:
            def send(self, prepared):
                raise SendError("synthetic", "smtp_auth_failed")

        return Transport()

    env[2].state.send_service.transport_factory = factory
    data, response = send(env)
    assert response.json()["send"]["status"] == "failed"
    assert state(env, data)["job_state"] == "stopped"
    assert not worker.run_once() and not env[0].clients and not env[0].append_wires


@pytest.mark.parametrize("mode", ["new", "reply"])
def test_worker_preserves_original_wire_and_chosen_thread(env, mode):
    from email import policy
    from email.parser import BytesParser

    worker = enable(env)
    target = history(env)["messages"][0]
    options = {"mode": mode}
    if mode == "reply":
        options.update(reply_message_id=target["id"], thread_id=target["thread_id"])
    data, _ = send(env, **options)
    # User explicitly selects another already loaded thread while Sent is pending.
    other = next(t for t in history(env)["threads"] if t["id"] != target["thread_id"])
    response = env[3].put(
        f"/api/accounts/{env[4]}/chats/{env[5]}/active-thread", json={"thread_id": other["id"]}
    )
    assert response.status_code == 200
    assert worker.run_once()
    assert env[0].smtp_wires[0] == env[0].append_wires[0]
    mail = BytesParser(policy=policy.default).parsebytes(env[0].append_wires[0])
    assert (str(mail["In-Reply-To"]) if mail["In-Reply-To"] else None) == (
        target["message_id"] if mode == "reply" else None
    )
    assert history(env)["active_thread_id"] == other["id"]
    assert len([m for m in history(env)["messages"] if m["direction"] == "outgoing"]) == 1


def test_pending_job_waits_for_unlock_without_repeated_keyring_or_imap(env):
    from test_backend import FakeSecrets

    enable(env)
    data, _ = send(env)
    app = restart(env, secrets=FakeSecrets())
    worker = app.state.sent_worker
    assert worker.run_once()
    row = app.state.send_service.outbox.sent_state.get(env[4], data["request_id"])
    assert row["job_state"] == "waiting_credentials" and row["attempt_count"] == 0
    assert not worker.run_once() and not env[0].clients
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer test-token"})
    assert (
        client.post(f"/api/accounts/{env[4]}/unlock", json={"password": "synthetic-only"}).status_code == 200
    )
    assert worker.run_once()
    assert app.state.send_service.outbox.sent_state.get(env[4], data["request_id"])["job_state"] == "done"
    assert env[0].smtp_calls == 1 and len(env[0].append_wires) == 1
    session = client.get("/api/session").json()
    assert not session["sending_enabled"] and session["sent_append_enabled"]
    assert session["automatic_sent_accounts"] == [env[4]]


def test_next_smtp_send_is_not_blocked_by_background_imap(env):
    server = env[0]
    server.pause_append = True
    worker = enable(env)
    worker.start()
    try:
        first, _ = send(env)
        assert server.append_entered.wait(3)
        second, response = send(env, subject="Next independent topic")
        assert response.status_code == 202 and response.json()["send"]["status"] == "accepted"
        assert server.smtp_calls == 2
        assert state(env, second)["job_state"] == "pending"
    finally:
        server.append_release.set()
        wait_until(
            lambda: state(env, first)["job_state"] == "done" and state(env, second)["job_state"] == "done"
        )
        worker.stop()
    assert len(server.append_wires) == 2


def test_shutdown_before_write_claim_preserves_pending_for_next_process(env, monkeypatch):
    worker = enable(env)
    data, _ = send(env)
    original = Client.uid

    def uid(self, command, *args):
        result = original(self, command, *args)
        if command == "search":
            worker.stop_event.set()
        return result

    monkeypatch.setattr(Client, "uid", uid)
    assert worker.run_once()
    assert state(env, data)["attempt_count"] == 0 and state(env, data)["job_state"] == "pending"
    assert not env[0].append_wires
    monkeypatch.setattr(Client, "uid", original)
    app = restart(env)
    assert app.state.sent_worker.run_once()
    assert len(env[0].append_wires) == 1 and env[0].smtp_calls == 1


def test_sync_and_manual_check_share_imap_lock_but_cannot_replay_job(env):
    worker = enable(env)
    data, _ = send(env)
    with env[2].state.locks_lock:
        lock = env[2].state.sync_locks.setdefault(env[4], threading.Lock())
    lock.acquire()
    try:
        assert not worker.run_once()
        assert sent(env, data).status_code == 409
        assert state(env, data)["job_state"] == "pending"
    finally:
        lock.release()
    assert worker.run_once() and len(env[0].append_wires) == 1


def test_repeated_post_cannot_enroll_historical_send_after_optin(env):
    data, _ = send(env)
    worker = enable(env)
    assert env[3].post(f"/api/accounts/{env[4]}/send", json=data).json()["send"]["status"] == "accepted"
    assert state(env, data) is None
    assert not worker.run_once() and env[0].smtp_calls == 1 and not env[0].append_wires


def test_late_auto_filed_copy_is_detected_before_worker_append(env):
    worker = enable(env)
    data, _ = send(env)
    env[0].add(env[0].smtp_wires[0])  # provider files after HTTP response, before worker
    assert worker.run_once()
    assert state(env, data)["state"] == "persisted" and state(env, data)["attempt_count"] == 0
    assert not env[0].append_wires and env[0].smtp_calls == 1
    assert len([m for m in history(env)["messages"] if m["direction"] == "outgoing"]) == 1


def test_ack_journal_commit_failure_never_repeats_append_or_smtp(env):
    worker = enable(env)
    data, _ = send(env)
    store = env[1]
    with store.lock, store.db:
        store.db.execute("""CREATE TRIGGER fail_sent_ack BEFORE UPDATE OF state ON sent_persistence
            WHEN NEW.state='persisted' BEGIN SELECT RAISE(ABORT,'synthetic'); END""")
    assert worker.run_once()
    assert state(env, data)["state"] == "uncertain" and state(env, data)["job_state"] == "stopped"
    with store.lock, store.db:
        store.db.execute("DROP TRIGGER fail_sent_ack")
    app = restart(env)
    assert not app.state.sent_worker.run_once()
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer test-token"})
    result = client.post(f"/api/accounts/{env[4]}/sends/{data['request_id']}/sent", json={"action": "check"})
    assert result.json()["send"]["sent_persistence"] == "persisted"
    assert len(env[0].append_wires) == 1 and env[0].smtp_calls == 1


def test_fatal_journal_error_halts_dispatcher_without_loop_or_sensitive_logs(env, monkeypatch, caplog):
    worker = enable(env)
    calls = []

    def broken():
        calls.append(1)
        raise RuntimeError("PRIVATE password address@example.test raw mail")

    monkeypatch.setattr(worker, "run_once", broken)
    worker.run()
    assert calls == [1] and worker.stop_event.is_set()
    assert "worker_state_unavailable" in caplog.text and "PRIVATE" not in caplog.text
    assert not env[0].append_wires and not env[0].smtp_calls


def test_busy_account_does_not_starve_second_account(env):
    """A persistent first-account backlog must yield on the next dispatch."""
    worker = enable(env)
    store, app, client, first = env[1], env[2], env[3], env[4]
    second = store.add_account("second@example.test", "mailru")["id"]
    app.state.secrets.put(second, "synthetic-second", False)
    store.sync(second, [snap([message("90", to="second@example.test")]), snap([], "sent")], 50)
    chat = client.get(f"/api/accounts/{second}/chats").json()["chats"][0]["id"]
    # IDs are opaque; ensure the busy account really is first in old sort order.
    busy, quiet = sorted([first, second])
    app.state.send_service.auto_accounts = frozenset({first, second})
    app.state.sent_service.auto_accounts = frozenset({first, second})
    from backend.sent_adapter import ImapSentAdapter

    app.state.sent_service.factory = lambda email, password, **kw: ImapSentAdapter(email, password, **kw)
    requests = {}
    for account in (busy, quiet):
        target = env[5] if account == first else chat
        for _ in range(8 if account == busy else 1):
            request = str(uuid4())
            result = client.post(
                f"/api/accounts/{account}/send",
                json={
                    "request_id": request,
                    "chat_id": target,
                    "mode": "new",
                    "subject": "Synthetic fairness",
                    "body": "Synthetic body",
                },
            )
            assert result.status_code == 202
            requests[account] = request
    assert worker.run_once() and worker.run_once()
    assert app.state.send_service.outbox.sent_state.get(quiet, requests[quiet])["job_state"] == "done"


def test_queue_metrics_are_numeric_and_never_include_mail_data(env, caplog):
    import json

    caplog.set_level("INFO", logger="email_messenger.metrics")
    worker = enable(env)
    send(env)
    assert worker.run_once()
    records = [json.loads(r.message) for r in caplog.records if r.name == "email_messenger.metrics"]
    queued = next(r for r in records if r["event"] == "queue_metrics")
    assert queued["queue_wait_upper_bound_ms"] >= 0
    assert queued["queue_wait_basis"] == "reservation_age_includes_smtp"
    assert len(queued["attempt_id"]) == 32
    for record in records:
        assert env[4] not in json.dumps(record)
        assert "@" not in json.dumps(record) and "synthetic-only" not in json.dumps(record)
