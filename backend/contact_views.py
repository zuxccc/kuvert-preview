"""Automatic external alias views; legacy mail/draft/Outbox rows remain untouched."""

import hashlib
import json

from .identity import contact_key


def legacy_id(address):
    return hashlib.sha256(("personal:" + address).encode()).hexdigest()[:32]


def merge_views(chats, buckets, anchors=None, members=None):
    anchors, members = anchors or {}, members or {}
    result, merged = {}, {}
    for chat in chats:
        source_id = chat["id"]
        key = contact_key(chat["participants"][0]) if chat["kind"] == "personal" else "chat:" + source_id
        target_id = anchors.get(key, source_id)
        if target_id not in result:
            result[target_id] = {**chat, "id": target_id, "participants": [], "legacy_chat_ids": []}
            merged[target_id] = []
        target = result[target_id]
        target["participants"] = sorted(set(target["participants"]) | set(chat["participants"]))
        target["legacy_chat_ids"].append(source_id)
        if source_id != target["legacy_chat_ids"][0]:
            target["unread_count"] += chat["unread_count"]
        target["in_inbox"] |= chat["in_inbox"]
        target["participated"] |= chat["participated"]
        if chat["last_activity"] >= target["last_activity"]:
            for field in ("last_activity", "last_message", "title"):
                target[field] = chat[field]
        merged[target_id].extend({**message, "legacy_chat_id": source_id} for message in buckets[source_id])
    for chat in result.values():
        if chat["kind"] == "personal":
            key = contact_key(chat["participants"][0])
            contexts = members.get(key) or {legacy_id(a): a for a in chat["participants"]}
            chat["legacy_chat_ids"] = sorted(set(chat["legacy_chat_ids"]) | set(contexts))
            chat["addresses"] = sorted(set(chat["participants"]) | set(contexts.values()))
            chat["legacy_contexts"] = [
                {"chat_id": old, "address": raw} for old, raw in sorted(contexts.items())
            ]
        values = merged[chat["id"]]
        values.sort(key=lambda m: (m["date"], m["id"]))
    return sorted(result.values(), key=lambda c: (c["last_activity"], c["id"]), reverse=True), merged


def ephemeral_views(chats, buckets):
    # Pure engine callers get automatic identity without persistent state.
    groups = {}
    for chat in chats:
        if chat["kind"] == "personal":
            groups.setdefault(contact_key(chat["participants"][0]), []).append(chat["id"])
    return merge_views(chats, buckets, {key: min(ids) for key, ids in groups.items()})


class ContactRegistry:
    def __init__(self, store):
        self.store = store
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS contact_views (
                account_id TEXT NOT NULL REFERENCES accounts(id), identity TEXT NOT NULL,
                primary_chat TEXT NOT NULL, PRIMARY KEY(account_id,identity));
            CREATE TABLE IF NOT EXISTS contact_view_members (
                account_id TEXT NOT NULL, legacy_chat TEXT NOT NULL, identity TEXT NOT NULL,
                raw_address TEXT NOT NULL, PRIMARY KEY(account_id,legacy_chat),
                FOREIGN KEY(account_id,identity) REFERENCES contact_views(account_id,identity));
            CREATE INDEX IF NOT EXISTS contact_members_identity
                ON contact_view_members(account_id,identity);
        """)

    def merge(self, account, chats, buckets):
        # Caller owns Store.projections transaction/lock. Register only observed
        # addresses; no mass update, synthetic message, or rewrite of old IDs.
        groups = {}
        for chat in chats:
            if chat["kind"] == "personal":
                raw = chat["participants"][0]
                if not contact_key(raw).startswith("address:"):
                    groups.setdefault(contact_key(raw), {})[chat["id"]] = raw
        # Preserve contexts whose mail has left the bounded cache but still has
        # a durable draft. Latest versions only; no body is copied to this table.
        has_drafts = self.store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='draft_versions'"
        ).fetchone()
        if has_drafts:
            for row in self.store.db.execute(
                """SELECT v.content FROM drafts d JOIN draft_versions v
                ON v.account_id=d.account_id AND v.draft_id=d.draft_id AND v.revision=d.revision
                WHERE d.account_id=?""",
                (account,),
            ):
                content = json.loads(row[0])
                raw = content["recipient_text"]
                key = contact_key(raw)
                if key in groups:
                    groups[key][legacy_id(raw)] = raw
        anchors, members = {}, {}
        for key, entries in groups.items():
            current = self.store.db.execute(
                "SELECT primary_chat FROM contact_views WHERE account_id=? AND identity=?", (account, key)
            ).fetchone()
            anchor = current[0] if current else min(entries)
            self.store.db.execute("INSERT OR IGNORE INTO contact_views VALUES(?,?,?)", (account, key, anchor))
            for old, raw in entries.items():
                self.store.db.execute(
                    "INSERT OR IGNORE INTO contact_view_members VALUES(?,?,?,?)", (account, old, key, raw)
                )
            anchors[key] = anchor
            members[key] = {
                row[0]: row[1]
                for row in self.store.db.execute(
                    "SELECT legacy_chat,raw_address FROM contact_view_members WHERE account_id=? AND identity=?",
                    (account, key),
                )
            }
        return merge_views(chats, buckets, anchors, members)


def find_chat(chats, identifier):
    return next(
        (c for c in chats if c["id"] == identifier or identifier in c.get("legacy_chat_ids", [])), None
    )


def context_address(chat, identifier):
    return next(
        (c["address"] for c in chat.get("legacy_contexts", []) if c["chat_id"] == identifier),
        chat["participants"][0],
    )
