"""Account-scoped local drafts. Outbox remains the only SMTP outcome journal."""

import hashlib
import json

from .conversations import digest
from .contact_views import find_chat
from .identity import equivalent_contacts
from .sending import SendError, address
from .storage import now


class DraftError(Exception):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


class DraftStore:
    def __init__(self, store, sender):
        self.store, self.sender = store, sender
        # Additive only. No account/message/outgoing data is changed.
        with store.lock, store.db:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS drafts (
                    account_id TEXT NOT NULL REFERENCES accounts(id),
                    draft_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    context_key TEXT NOT NULL, completed INTEGER NOT NULL DEFAULT 0,
                    active_request TEXT, updated TEXT NOT NULL,
                    PRIMARY KEY(account_id,draft_id));
                CREATE UNIQUE INDEX IF NOT EXISTS active_chat_draft
                    ON drafts(account_id,context_key)
                    WHERE completed=0 AND context_key LIKE 'chat:%';
                CREATE TABLE IF NOT EXISTS draft_tombstones (
                    account_id TEXT NOT NULL REFERENCES accounts(id), draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, deleted_at TEXT NOT NULL,
                    PRIMARY KEY(account_id,draft_id));
                CREATE TABLE IF NOT EXISTS draft_delete_operations (
                    account_id TEXT NOT NULL REFERENCES accounts(id), operation_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL, result TEXT NOT NULL,
                    PRIMARY KEY(account_id,operation_id));
                CREATE INDEX IF NOT EXISTS draft_updated ON drafts(account_id,updated,draft_id);
                CREATE TABLE IF NOT EXISTS draft_versions (
                    account_id TEXT NOT NULL, draft_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    mutation_id TEXT NOT NULL, content TEXT NOT NULL, content_hash TEXT NOT NULL,
                    PRIMARY KEY(account_id,draft_id,revision),
                    UNIQUE(account_id,draft_id,mutation_id),
                    FOREIGN KEY(account_id,draft_id) REFERENCES drafts(account_id,draft_id));
                CREATE TABLE IF NOT EXISTS draft_submissions (
                    account_id TEXT NOT NULL, request_id TEXT NOT NULL, draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, retry_of TEXT,
                    PRIMARY KEY(account_id,request_id),
                    FOREIGN KEY(account_id,request_id) REFERENCES outgoing(account_id,request_id),
                    FOREIGN KEY(account_id,draft_id,revision)
                        REFERENCES draft_versions(account_id,draft_id,revision));
            """)

    def _not_deleted(self, account, draft):
        if self.store.db.execute(
            "SELECT 1 FROM draft_tombstones WHERE account_id=? AND draft_id=?", (account, draft)
        ).fetchone():
            raise DraftError("draft_deleted", 410)

    def _row(self, account, draft):
        self._not_deleted(account, draft)
        row = self.store.db.execute(
            "SELECT * FROM drafts WHERE account_id=? AND draft_id=?", (account, draft)
        ).fetchone()
        if row is None:
            raise DraftError("draft_not_found", 404)
        return dict(row)

    def _outcome(self, head):
        return (
            self.sender.outbox.get(head["account_id"], head["active_request"])
            if head["active_request"]
            else None
        )

    def _editable(self, head):
        outcome = self._outcome(head)
        if outcome and outcome["status"] not in {"failed", "accepted"}:
            raise DraftError("draft_attempt_active")
        if head["completed"] or outcome and outcome["status"] == "accepted":
            raise DraftError("draft_completed")

    def get(self, account, draft):
        with self.store.lock, self.store.db:
            head = self._row(account, draft)
            outcome = self._outcome(head)
            # Repair is derived from the authoritative journal, including late evidence.
            if outcome and outcome["status"] == "accepted":
                source = self.store.db.execute(
                    "SELECT revision FROM draft_submissions WHERE account_id=? AND request_id=?",
                    (account, head["active_request"]),
                ).fetchone()
                if source and source[0] == head["revision"]:
                    self.store.db.execute(
                        "UPDATE drafts SET completed=1 WHERE account_id=? AND draft_id=?",
                        (account, draft),
                    )
                    head["completed"] = 1
            version = self.store.db.execute(
                "SELECT content FROM draft_versions WHERE account_id=? AND draft_id=? AND revision=?",
                (account, draft, head["revision"]),
            ).fetchone()
            return {
                **head,
                "content": json.loads(version[0]),
                "send": self.sender.outbox.public(outcome) if outcome else None,
            }

    def listing(self, account, offset=0, chat_id=None):
        with self.store.lock:
            query = "SELECT draft_id FROM drafts WHERE account_id=? AND completed=0"
            parameters = [account]
            if chat_id is not None:
                chats, _ = self.store.projections(account)
                chat = find_chat(chats, chat_id)
                contexts = chat.get("legacy_chat_ids", [chat_id]) if chat else [chat_id]
                query += " AND context_key IN (" + ",".join("?" for _ in contexts) + ")"
                parameters.extend("chat:" + context for context in contexts)
            query += " ORDER BY updated DESC,draft_id LIMIT 51 OFFSET ?"
            parameters.append(offset)
            ids = [
                r[0]
                for r in self.store.db.execute(
                    query,
                    parameters,
                )
            ]
        rows = [self.get(account, draft) for draft in ids[:50]]
        return {
            "drafts": [
                {k: v for k, v in row.items() if k != "content"}
                | {"subject": row["content"]["subject"], "recipient": row["content"]["recipient_text"]}
                for row in rows
                if not row["completed"]
            ],
            "next_offset": offset + 50 if len(ids) > 50 else None,
        }

    def save(self, account, draft, expected, mutation, content):
        raw = json.dumps(content, ensure_ascii=False, sort_keys=True)
        hashed = hashlib.sha256(raw.encode()).hexdigest()
        with self.store.lock, self.store.db:
            self._not_deleted(account, draft)
            head = self.store.db.execute(
                "SELECT * FROM drafts WHERE account_id=? AND draft_id=?", (account, draft)
            ).fetchone()
            prior = self.store.db.execute(
                "SELECT revision,content_hash FROM draft_versions WHERE account_id=? AND draft_id=? AND mutation_id=?",
                (account, draft, mutation),
            ).fetchone()
            if prior:
                if prior[1] != hashed:
                    raise DraftError("request_conflict")
                if prior[0] != head["revision"]:
                    raise DraftError("draft_revision_conflict")
            else:
                if head:
                    self._editable(dict(head))
                    if head["revision"] != expected:
                        raise DraftError("draft_revision_conflict")
                elif expected != 0:
                    raise DraftError("draft_revision_conflict")
                context = "chat:" + content["chat_id"] if content.get("chat_id") else "new:" + draft
                if head and head["context_key"] != context:
                    raise DraftError("draft_destination_changed")
                if content.get("chat_id") and head:
                    previous = self.store.db.execute(
                        "SELECT content FROM draft_versions WHERE account_id=? AND draft_id=? AND revision=?",
                        (account, draft, head["revision"]),
                    ).fetchone()
                    if not equivalent_contacts(
                        content["recipient_text"], json.loads(previous[0])["recipient_text"]
                    ):
                        raise DraftError("draft_destination_changed")
                elif content.get("chat_id"):
                    chats, _ = self.store.projections(account)
                    chat = find_chat(chats, content["chat_id"])
                    if not chat or chat["kind"] != "personal":
                        raise DraftError("personal_chat_required", 422)
                    if not equivalent_contacts(content["recipient_text"], chat["participants"][0]):
                        raise DraftError("draft_destination_changed")
                if not head:
                    other = self.store.db.execute(
                        "SELECT draft_id FROM drafts WHERE account_id=? AND context_key=? AND completed=0",
                        (account, context),
                    ).fetchone()
                    if other:
                        raise DraftError("draft_context_exists")
                    self.store.db.execute(
                        "INSERT INTO drafts VALUES(?,?,0,?,0,NULL,?)", (account, draft, context, now())
                    )
                rev = expected + 1
                self.store.db.execute(
                    "INSERT INTO draft_versions VALUES(?,?,?,?,?,?)",
                    (account, draft, rev, mutation, raw, hashed),
                )
                self.store.db.execute(
                    "UPDATE drafts SET revision=?,updated=? WHERE account_id=? AND draft_id=?",
                    (rev, now(), account, draft),
                )
                self.store.db.execute(
                    """DELETE FROM draft_versions WHERE account_id=? AND draft_id=?
                    AND revision<>? AND revision NOT IN
                    (SELECT revision FROM draft_submissions WHERE account_id=? AND draft_id=?)""",
                    (account, draft, rev, account, draft),
                )
        return self.get(account, draft)

    def send(self, account, draft, revision, request_id, retry_of=None):
        with self.store.lock:
            link = self.store.db.execute(
                "SELECT * FROM draft_submissions WHERE account_id=? AND request_id=?", (account, request_id)
            ).fetchone()
            if link:
                if link["draft_id"] != draft or link["revision"] != revision:
                    raise DraftError("request_conflict")
                return self.sender.outbox.get(account, request_id)
            if self.sender.outbox.get(account, request_id):
                raise DraftError("request_conflict")
            head = self._row(account, draft)
            self._editable(head)
            if head["revision"] != revision:
                raise DraftError("draft_revision_conflict")
            if head["active_request"] != retry_of:
                raise DraftError("draft_attempt_active")
            if retry_of and self._outcome(head)["status"] != "failed":
                raise DraftError("draft_attempt_active")
            version = self.store.db.execute(
                "SELECT content FROM draft_versions WHERE account_id=? AND draft_id=? AND revision=?",
                (account, draft, revision),
            ).fetchone()
            content = json.loads(version[0])
        if content.get("chat_id") and content["mode"] == "new" and content.get("topic_chosen") is False:
            raise DraftError("topic_required", 422)
        recipient = address(content["recipient_text"])
        if not content["body"].strip():
            raise DraftError("body_required", 422)
        chat_id = content.get("chat_id") or digest("personal:" + recipient)
        intent = {
            "request_id": request_id,
            "chat_id": chat_id,
            "mode": content["mode"],
            "body": content["body"],
        }
        if content["mode"] == "new":
            intent["subject"] = content["subject"]
        else:
            if not content.get("chat_id"):
                raise DraftError("personal_chat_required", 422)
            intent["thread_id"] = content.get("compose_thread_id")
            if content["mode"] == "reply":
                intent["reply_message_id"] = content.get("reply_message_id")
        if content.get("selection_revision") is not None:
            intent["selection_revision"] = content["selection_revision"]

        def link_reserved():
            # Called inside Outbox.reserve's transaction BEFORE network I/O.
            current = self._row(account, draft)
            self._editable(current)
            if current["revision"] != revision or current["active_request"] != retry_of:
                raise DraftError("draft_revision_conflict")
            self.store.db.execute(
                "INSERT INTO draft_submissions VALUES(?,?,?,?,?)",
                (account, request_id, draft, revision, retry_of),
            )
            self.store.db.execute(
                "UPDATE drafts SET active_request=? WHERE account_id=? AND draft_id=?",
                (request_id, account, draft),
            )

        try:
            result = self.sender.send(
                account,
                intent,
                recipient=recipient,
                on_reserve=link_reserved,
            )
        except SendError:
            # Validation/preparation failure has not submitted SMTP. Keep draft editable.
            raise
        self.get(account, draft)
        return result

    def deletion_preview(self, account):
        with self.store.lock:
            rows = self.store.db.execute(
                """SELECT d.* FROM drafts d
                LEFT JOIN outgoing o ON o.account_id=d.account_id AND o.request_id=d.active_request
                WHERE d.account_id=? AND d.completed=0 AND
                (d.active_request IS NULL OR o.status='failed') AND NOT EXISTS
                (SELECT 1 FROM draft_submissions s JOIN outgoing old
                 ON old.account_id=s.account_id AND old.request_id=s.request_id
                 WHERE s.account_id=d.account_id AND s.draft_id=d.draft_id AND old.status<>'failed')
                ORDER BY d.draft_id""",
                (account,),
            ).fetchall()
            return {"items": [{"draft_id": r["draft_id"], "expected_revision": r["revision"]} for r in rows]}

    def _discard(self, account, draft, expected):
        prior = self.store.db.execute(
            "SELECT revision FROM draft_tombstones WHERE account_id=? AND draft_id=?", (account, draft)
        ).fetchone()
        if prior:
            if prior[0] != expected:
                raise DraftError("draft_revision_conflict")
            return
        row = self.store.db.execute(
            "SELECT * FROM drafts WHERE account_id=? AND draft_id=?", (account, draft)
        ).fetchone()
        if row is None:
            if expected != 0:
                raise DraftError("draft_revision_conflict")
        else:
            head = dict(row)
            self._editable(head)
            if head["revision"] != expected:
                raise DraftError("draft_revision_conflict")
            if head["active_request"] and (
                not self._outcome(head) or self._outcome(head)["status"] != "failed"
            ):
                raise DraftError("draft_attempt_active")
            protected = self.store.db.execute(
                """SELECT 1 FROM draft_submissions s JOIN outgoing o
                ON o.account_id=s.account_id AND o.request_id=s.request_id WHERE s.account_id=?
                AND s.draft_id=? AND o.status<>'failed' LIMIT 1""",
                (account, draft),
            ).fetchone()
            if protected:
                raise DraftError("draft_attempt_active")
            self.store.db.execute(
                "UPDATE drafts SET completed=2 WHERE account_id=? AND draft_id=?", (account, draft)
            )
            # Keep immutable submission-linked snapshots and journals. Only
            # unsent editor versions are removed by explicit discard.
            self.store.db.execute(
                """DELETE FROM draft_versions WHERE account_id=? AND draft_id=?
                AND revision NOT IN (SELECT revision FROM draft_submissions WHERE account_id=? AND draft_id=?)""",
                (account, draft, account, draft),
            )
        self.store.db.execute(
            "INSERT INTO draft_tombstones VALUES(?,?,?,?)", (account, draft, expected, now())
        )

    def discard(self, account, draft, expected):
        with self.store.lock, self.store.db:
            self._discard(account, draft, expected)
        return {"deleted": [{"draft_id": draft, "expected_revision": expected}]}

    def discard_many(self, account, operation, items):
        canonical = sorted(items, key=lambda item: item["draft_id"])
        hashed = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
        if len({i["draft_id"] for i in canonical}) != len(canonical):
            raise DraftError("request_conflict")
        with self.store.lock, self.store.db:
            prior = self.store.db.execute(
                "SELECT payload_hash,result FROM draft_delete_operations WHERE account_id=? AND operation_id=?",
                (account, operation),
            ).fetchone()
            if prior:
                if prior[0] != hashed:
                    raise DraftError("request_conflict")
                return json.loads(prior[1])
            for item in canonical:
                self._discard(account, item["draft_id"], item["expected_revision"])
            result = {"deleted": canonical}
            self.store.db.execute(
                "INSERT INTO draft_delete_operations VALUES(?,?,?,?)",
                (account, operation, hashed, json.dumps(result)),
            )
            return result
