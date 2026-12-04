"""One bounded attempt per durable enrolled task; never a SMTP transport."""

import json
import logging
import threading

from .diagnostics import LOGGER
from .metrics import queue_wait


class SentWorker:
    def __init__(self, app):
        self.app = app
        self.store = app.state.store
        self.service = app.state.sent_service
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.thread = None
        self.last_account = None

    def notify(self, account_id=None):
        if account_id in self.service.auto_accounts:
            with self.store.lock, self.store.db:
                self.store.db.execute(
                    """UPDATE sent_persistence SET job_state='pending'
                    WHERE account_id=? AND auto_enrolled=1 AND job_state='waiting_credentials'
                    AND state='pending' AND attempt_count=0""",
                    (account_id,),
                )
        self.wake_event.set()

    def start(self):
        if self.thread is not None:
            return
        # Credentials may have become available from OS keyring after restart.
        for account_id in self.service.auto_accounts:
            self.notify(account_id)
        self.thread = threading.Thread(target=self.run, name="sent-persistence", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()
        if self.thread:
            self.thread.join(timeout=25)

    def run(self):
        while not self.stop_event.is_set():
            try:
                worked = self.run_once()
            except Exception:
                # No exception strings, account IDs or mail data in diagnostics.
                LOGGER.log(
                    logging.WARNING,
                    json.dumps({"event": "sent_worker_error", "reason_code": "worker_state_unavailable"}),
                )
                # A broken local journal cannot safely schedule more writes.
                # Leave durable claims intact and require backend restart.
                self.stop_event.set()
                break
            if not worked:
                self.wake_event.wait(timeout=1)
                self.wake_event.clear()

    def run_once(self):
        if self.stop_event.is_set() or not self.service.auto_accounts:
            return False
        with self.store.lock:
            jobs = []
            accounts = sorted(self.service.auto_accounts)
            if self.last_account in accounts:
                offset = accounts.index(self.last_account) + 1
                accounts = accounts[offset:] + accounts[:offset]
            for account_id in accounts:
                job = self.store.db.execute(
                    """SELECT s.account_id,s.request_id,o.created FROM sent_persistence s
                    JOIN outgoing o USING(account_id,request_id)
                    WHERE s.auto_enrolled=1 AND s.job_state='pending' AND o.status='accepted'
                    AND s.account_id=? ORDER BY o.created,o.request_id LIMIT 1""",
                    (account_id,),
                ).fetchone()
                if job:
                    jobs.append(job)
        for job in jobs:
            account_id, request_id, created = job
            if account_id not in self.service.auto_accounts:
                continue
            with self.app.state.locks_lock:
                lock = self.app.state.sync_locks.setdefault(account_id, threading.Lock())
            if not lock.acquire(blocking=False):
                continue
            try:
                with self.store.lock, self.store.db:
                    claimed = self.store.db.execute(
                        """UPDATE sent_persistence SET job_state='probing'
                        WHERE account_id=? AND request_id=? AND auto_enrolled=1 AND job_state='pending'""",
                        (account_id, request_id),
                    ).rowcount
                if not claimed:
                    continue
                self.last_account = account_id
                queue_wait(created)
                ledger = self.service.outbox.sent_state.get(account_id, request_id)
                if ledger["state"] == "persisted":
                    self.finish(account_id, request_id, "done")
                    return True
                if ledger["state"] != "pending" or ledger["attempt_count"]:
                    self.finish(account_id, request_id, "stopped")
                    return True
                try:
                    available = self.service.secrets.get(account_id)
                    if not available:
                        self.finish(account_id, request_id, "waiting_credentials")
                        return True
                    result = self.service.process(
                        account_id,
                        request_id,
                        persist=True,
                        automatic=True,
                        authorize=lambda: not self.stop_event.is_set(),
                    )
                    if result["state"] == "pending" and not self.stop_event.is_set():
                        self.service.outbox.sent_state.mark(
                            account_id, request_id, "failed", "sent_not_confirmed"
                        )
                    self.finish(
                        account_id,
                        request_id,
                        "done"
                        if result["state"] == "persisted"
                        else "pending"
                        if self.stop_event.is_set()
                        and result["state"] == "pending"
                        and not result["attempt_count"]
                        else "stopped",
                    )
                except Exception:
                    # A claimed APPEND may have reached the server. The ledger
                    # itself remains authoritative; never reset it or replay.
                    state = self.service.outbox.sent_state.get(account_id, request_id)
                    self.service.outbox.sent_state.mark(
                        account_id,
                        request_id,
                        "uncertain" if state["attempt_count"] else "failed",
                        "worker_state_unavailable",
                    )
                    self.finish(account_id, request_id, "stopped")
                return True
            finally:
                lock.release()
        return False

    def finish(self, account_id, request_id, state):
        with self.store.lock, self.store.db:
            self.store.db.execute(
                """UPDATE sent_persistence SET job_state=?
                WHERE account_id=? AND request_id=? AND job_state='probing'""",
                (state, account_id, request_id),
            )
