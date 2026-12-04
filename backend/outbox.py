"""Durable send-intent ledger and narrowly scoped local/Sent reconciliation."""

import hashlib
import json
from uuid import uuid4

from .normalize import normalize
from .storage import now
from .sending import SendError
from .sent_state import SentState


def fingerprint(intent):
    return hashlib.sha256(
        json.dumps(
            {key: value for key, value in intent.items() if key != "selection_revision"},
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def same_mail(local, remote):
    """Multi-field evidence; Message-ID alone is never sufficient."""

    def recipients(value):
        return sorted(a["email"] for a in value)

    def text(value):
        return value.replace("\r\n", "\n").replace("\r", "\n")

    remote_origin = [
        value
        for key, values in remote.get("headers", {}).items()
        if key.lower() == "x-email-messenger-send-id"
        for value in values
    ]
    local_origin = [
        value
        for key, values in local.get("headers", {}).items()
        if key.lower() == "x-email-messenger-send-id"
        for value in values
    ]
    return (
        (not remote_origin or remote_origin == local_origin)
        and local["message_id"] == remote.get("message_id")
        and local["from"]["email"] == remote["from"]["email"]
        and recipients(local["to"]) == recipients(remote["to"])
        and recipients(local["cc"]) == recipients(remote["cc"])
        and local["subject"] == remote["subject"]
        and local["date"] == remote["date"]
        and text(local["body"]) == text(remote["body"])
        and local["in_reply_to"] == remote.get("in_reply_to")
        and local["references"] == remote.get("references", [])
        and not remote.get("attachments")
    )


class Outbox:
    def __init__(self, store):
        self.store = store
        with store.lock, store.db:
            store.db.execute("""CREATE TABLE IF NOT EXISTS outgoing (
                account_id TEXT NOT NULL, request_id TEXT NOT NULL, id TEXT NOT NULL,
                intent_hash TEXT NOT NULL, status TEXT NOT NULL, reason_code TEXT NOT NULL,
                chat_id TEXT NOT NULL, thread_hint TEXT NOT NULL, payload TEXT NOT NULL,
                wire BLOB NOT NULL, reconciled INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL,
                PRIMARY KEY(account_id,request_id))""")
            store.db.execute(
                "CREATE TABLE IF NOT EXISTS chat_selection_versions (account_id TEXT NOT NULL, chat_id TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(account_id,chat_id))"
            )
            # A crash can happen after DATA acceptance and before the DB ack.
            # Never replay an in-flight request on restart.
            store.db.execute(
                "UPDATE outgoing SET status='uncertain',reason_code='process_interrupted' WHERE status='in_flight'"
            )
        self.sent_state = SentState(store)
        store.outbox = self

    def revision(self, account_id, chat_id):
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT revision FROM chat_selection_versions WHERE account_id=? AND chat_id=?",
                (account_id, chat_id),
            ).fetchone()
            return row[0] if row else 0

    def bump_revision(self, account_id, chat_id):
        self.store.db.execute(
            "INSERT INTO chat_selection_versions VALUES(?,?,1) ON CONFLICT(account_id,chat_id) DO UPDATE SET revision=revision+1",
            (account_id, chat_id),
        )

    def get(self, account_id, request_id):
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT * FROM outgoing WHERE account_id=? AND request_id=?", (account_id, request_id)
            ).fetchone()
            return dict(row) if row else None

    def public(self, row):
        payload = json.loads(row["payload"])
        return {key: row[key] for key in ("id", "request_id", "status", "reason_code", "chat_id")} | {
            "message_id": payload["message_id"],
            "reconciled": bool(row["reconciled"]),
            **self.sent_state.fields(row),
        }

    def existing(self, account_id, intent):
        row = self.get(account_id, intent["request_id"])
        if row and row["intent_hash"] != fingerprint(intent):
            raise SendError("Этот идентификатор уже относится к другому сообщению.", "idempotency_conflict")
        return row

    def reserve(
        self, account_id, intent, prepared, chat_id, thread_hint, send_id, *, automatic=False, on_reserve=None
    ):
        with self.store.lock, self.store.db:
            existing = self.existing(account_id, intent)
            if existing:
                return existing, False
            account = self.store.account(account_id)
            payload = normalize(
                prepared.wire,
                account["email"],
                "__local_outbox__",
                "local",
                send_id,
                ["\\Seen"],
                "sent",
                provider=account["provider"],
            ).dump()
            payload["_selection_revision"] = intent.get(
                "selection_revision", self.revision(account_id, chat_id)
            )
            payload.update(
                id="local:" + send_id, local_send_id=send_id, send_status="accepted", send_reconciled=False
            )
            self.store.db.execute(
                "INSERT INTO outgoing VALUES(?,?,?,?,?,?,?,?,?,?,0,?)",
                (
                    account_id,
                    intent["request_id"],
                    send_id,
                    fingerprint(intent),
                    "in_flight",
                    "smtp_in_flight",
                    chat_id,
                    thread_hint,
                    json.dumps(payload, ensure_ascii=False),
                    prepared.wire,
                    now(),
                ),
            )
            if on_reserve:
                on_reserve()
            if automatic:
                self.sent_state.enroll(account_id, intent["request_id"])
            return self.get(account_id, intent["request_id"]), True

    def reject(self, account_id, intent, reason):
        """Terminal no-submission tombstone prevents a delayed POST replay."""
        with self.store.lock, self.store.db:
            existing = self.existing(account_id, intent)
            if existing:
                return existing
            self.store.db.execute(
                "INSERT INTO outgoing VALUES(?,?,?,?,?,?,?,?,?,?,0,?)",
                (
                    account_id,
                    intent["request_id"],
                    uuid4().hex,
                    fingerprint(intent),
                    "failed",
                    reason,
                    intent["chat_id"],
                    "",
                    json.dumps({"message_id": None}),
                    b"",
                    now(),
                ),
            )
            return self.get(account_id, intent["request_id"])

    def finish(self, account_id, request_id, status, reason):
        with self.store.lock, self.store.db:
            self.store.db.execute(
                "UPDATE outgoing SET status=?,reason_code=? WHERE account_id=? AND request_id=?",
                (status, reason, account_id, request_id),
            )
            self.store.db.execute(
                """UPDATE sent_persistence SET job_state=?
                WHERE account_id=? AND request_id=? AND auto_enrolled=1 AND job_state='reserved'""",
                ("pending" if status == "accepted" else "stopped", account_id, request_id),
            )
            row = self.get(account_id, request_id)
            if (
                status == "accepted"
                and self.revision(account_id, row["chat_id"])
                == json.loads(row["payload"])["_selection_revision"]
            ):
                # No nested connection context: acceptance, pending job and
                # selection commit or roll back together.
                self.store.db.execute(
                    "INSERT OR REPLACE INTO chat_settings VALUES(?,?,?)",
                    (account_id, row["chat_id"], row["thread_hint"]),
                )
                self.bump_revision(account_id, row["chat_id"])
        return self.get(account_id, request_id)

    def presentation(self, account_id, physical):
        # Called under Store's transaction/lock. Physical records are untouched.
        sent_names = {
            r[0]
            for r in self.store.db.execute(
                "SELECT name FROM folders WHERE account_id=? AND role='sent'", (account_id,)
            )
        }
        result = [dict(message) for message in physical]
        rows = self.store.db.execute(
            "SELECT * FROM outgoing WHERE account_id=? AND status IN ('accepted','uncertain','in_flight')",
            (account_id,),
        ).fetchall()
        for record in rows:
            row = dict(record)
            local = json.loads(row["payload"])
            local.update(send_request_id=row["request_id"], **self.sent_state.fields(row))
            evidence = self.sent_state.get(account_id, row["request_id"])
            matches = [
                message
                for message in result
                if message["folder"] in sent_names
                and message["direction"] == "outgoing"
                and (
                    same_mail(local, message)
                    or (
                        evidence
                        and evidence["state"] == "persisted"
                        and evidence["uid"]
                        and evidence["folder"] == message["folder"]
                        and evidence["uidvalidity"] == message["uidvalidity"]
                        and evidence["uid"] == message["uid"]
                    )
                )
            ]
            if matches:
                self.store.db.execute(
                    "INSERT INTO sent_persistence (account_id,request_id,state,reason_code,attempt_count,folder,uidvalidity,uid) VALUES(?,?, 'persisted','sent_observed',0,?,?,?) "
                    "ON CONFLICT(account_id,request_id) DO UPDATE SET state='persisted',reason_code='sent_observed',folder=COALESCE(sent_persistence.folder,excluded.folder),uidvalidity=COALESCE(sent_persistence.uidvalidity,excluded.uidvalidity),uid=COALESCE(sent_persistence.uid,excluded.uid)",
                    (
                        account_id,
                        row["request_id"],
                        matches[0]["folder"],
                        matches[0]["uidvalidity"],
                        matches[0]["uid"] if len(matches) == 1 else None,
                    ),
                )
                self.store.db.execute(
                    "UPDATE outgoing SET reconciled=1,status='accepted',reason_code='sent_confirmed' "
                    "WHERE account_id=? AND request_id=?",
                    (account_id, row["request_id"]),
                )
                for message in matches:
                    # Proven local/server correspondence is independent of a
                    # provider's re-encoded Message-ID. Keep a stable alias when
                    # no earlier physical mapping exists.
                    self.store.db.execute(
                        "INSERT OR IGNORE INTO thread_ids VALUES(?,?,?)",
                        (account_id, "occurrence:" + message["id"], row["thread_hint"]),
                    )
                    message.update(
                        local_send_id=row["id"],
                        send_request_id=row["request_id"],
                        send_status="accepted",
                        send_reconciled=True,
                        sent_persistence="persisted",
                        sent_reason_code="sent_observed",
                    )
            elif row["status"] == "accepted" and not row["reconciled"]:
                result.append(local)
            # Once observed in Sent, never resurrect the local projection after
            # remote deletion/eviction. Multiple physical matches stay visible:
            # this is not universal QA-005 deduplication.
        return result
