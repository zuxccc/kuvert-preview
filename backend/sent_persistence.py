"""One target, independent of SMTP; no historical sweep or automatic uncertain retry."""

import json

from .sent_adapter import PersistenceError, ImapSentAdapter
from .provider_config import get_profile


class SentPersistence:
    def __init__(self, outbox, secrets, factory=None, scope=None, auto_accounts=()):
        self.outbox, self.store, self.secrets = outbox, outbox.store, secrets
        self.factory = factory
        self.auto_accounts = frozenset(auto_accounts)
        self.scope = scope  # exact (account_id, request_id), default no write capability

    def allowed(self, account_id, request_id, automatic=False):
        if not automatic:
            return self.scope == (account_id, request_id)
        state = self.outbox.sent_state.get(account_id, request_id)
        return bool(
            account_id in self.auto_accounts
            and state
            and state["auto_enrolled"]
            and state["job_state"] == "probing"
        )

    def cache_evidence(self, account_id, evidence):
        # These are individually verified occurrences, NOT a complete folder
        # snapshot. Never call sync() with this partial evidence or purge rows.
        with self.store.lock, self.store.db:
            for message in evidence.messages:
                self.store.db.execute(
                    "INSERT OR REPLACE INTO messages VALUES(?,?,?,?,?,?)",
                    (
                        account_id,
                        message.id,
                        message.folder,
                        message.uidvalidity,
                        message.uid,
                        json.dumps(message.dump(), ensure_ascii=False),
                    ),
                )
            if evidence.messages:
                self.store.db.execute(
                    "INSERT OR IGNORE INTO folders VALUES(?,?,?,?,?,?)",
                    (account_id, evidence.folder, "sent", evidence.uidvalidity, -1, len(evidence.messages)),
                )
                self.store.db.execute("UPDATE accounts SET coverage='partial' WHERE id=?", (account_id,))

    def process(
        self, account_id, request_id, *, persist=False, retry_rejected=False, automatic=False, authorize=None
    ):
        row = self.outbox.get(account_id, request_id)
        if row is None or row["status"] != "accepted" or not row["wire"]:
            raise PersistenceError("smtp_acceptance_required")
        state = self.outbox.sent_state
        previous = state.ensure(row)
        permitted = persist and self.allowed(account_id, request_id, automatic)
        eligible = (
            previous["state"] in ("pending", "failed")
            and previous["attempt_count"] == 0
            or retry_rejected
            and previous["state"] == "failed"
            and previous["reason_code"] == "append_rejected"
        )

        def claim():
            if not self.allowed(account_id, request_id, automatic) or (authorize and not authorize()):
                return False
            return state.claim(account_id, request_id, retry_rejected)

        try:
            password = self.secrets.get(account_id)
            if not password:
                raise PersistenceError("credentials_required")
            account = self.store.account(account_id)
            adapter = (
                self.factory(account["email"], password, allow_append=permitted)
                if self.factory
                else ImapSentAdapter(
                    account["email"],
                    password,
                    profile=get_profile(account["provider"]),
                    allow_append=permitted,
                )
            )
            result = adapter.process(
                json.loads(row["payload"]), bytes(row["wire"]), claim if permitted and eligible else None
            )
            if result.reason == "append_not_claimed":
                return state.get(account_id, request_id)  # another attempt owns the durable claim
            if result.state == "persisted":
                self.cache_evidence(account_id, result)
                return state.mark(
                    account_id,
                    request_id,
                    "persisted",
                    result.reason,
                    result.folder,
                    result.uidvalidity,
                    result.uid,
                )
            current = state.get(account_id, request_id)
            if current["state"] == "persisted":
                return current
            if result.reason in ("append_rejected", "append_result_unknown"):
                return state.mark(
                    account_id,
                    request_id,
                    result.state,
                    result.reason,
                    result.folder,
                    result.uidvalidity,
                    result.uid,
                )
            if current["state"] in ("persisting", "uncertain") or current["attempt_count"]:
                # Absence is not evidence that an earlier unknown APPEND failed.
                return current
            return state.mark(account_id, request_id, result.state, result.reason)
        except PersistenceError as exc:
            current = state.get(account_id, request_id)
            if current["state"] == "persisted":
                return current  # a failed follow-up read cannot undo tagged OK
            uncertain = exc.uncertain or current["state"] in ("persisting", "uncertain")
            return state.mark(account_id, request_id, "uncertain" if uncertain else "failed", exc.reason)
        except Exception:
            current = state.get(account_id, request_id)
            if current["state"] == "persisted":
                return current
            return state.mark(
                account_id,
                request_id,
                "uncertain" if current["attempt_count"] else "failed",
                "append_result_unknown" if current["attempt_count"] else "sent_probe_failed",
            )
