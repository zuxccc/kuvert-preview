"""Device-local bounded mail cache separate from chat settings."""

from .timing import timed

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .conversations import digest, project, thread_anchors
from .contact_views import ContactRegistry
from .models import ProviderError, SyncResult
from .provider_config import get_profile
from .identity import direction as mail_direction
from .normalize import addresses


def now():
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path: str | Path, *, connection_factory=None):
        self.path = str(path)
        if self.path != ":memory:":
            path = Path(path)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.outbox = None
        self.lock = threading.RLock()
        self.db = (
            connection_factory(self.path)
            if connection_factory is not None
            else sqlite3.connect(self.path, check_same_thread=False)
        )
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE IF NOT EXISTS accounts (
          id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, provider TEXT NOT NULL,
          last_sync TEXT, error TEXT, coverage TEXT NOT NULL DEFAULT 'stale',
          sync_limit INTEGER NOT NULL DEFAULT 50);
        CREATE TABLE IF NOT EXISTS messages (
          account_id TEXT NOT NULL, id TEXT NOT NULL, folder TEXT NOT NULL,
          uidvalidity TEXT NOT NULL, uid TEXT NOT NULL, payload TEXT NOT NULL,
          PRIMARY KEY(account_id,id));
        CREATE TABLE IF NOT EXISTS folders (
          account_id TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
          uidvalidity TEXT NOT NULL, total INTEGER NOT NULL, loaded INTEGER NOT NULL,
          PRIMARY KEY(account_id,name));
        CREATE TABLE IF NOT EXISTS thread_ids (
          account_id TEXT NOT NULL, anchor TEXT NOT NULL, thread_id TEXT NOT NULL,
          PRIMARY KEY(account_id,anchor));
        CREATE TABLE IF NOT EXISTS chat_settings (
          account_id TEXT NOT NULL, chat_id TEXT NOT NULL, active_thread TEXT,
          PRIMARY KEY(account_id,chat_id));
        """)
        self.contacts = ContactRegistry(self)
        if self.path != ":memory:":
            Path(self.path).chmod(0o600)

    def accounts(self):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM accounts ORDER BY rowid")]

    def account(self, account_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
            return dict(row) if row else None

    def add_account(self, email, provider="yandex"):
        get_profile(provider)
        with self.lock, self.db:
            account_id = uuid4().hex
            self.db.execute(
                "INSERT INTO accounts(id,email,provider) VALUES(?,?,?)", (account_id, email, provider)
            )
            return self.account(account_id)

    def _validate_snapshot(self, account_id, result):
        snapshots = result.snapshots
        incoming = {snapshot.name: snapshot for snapshot in snapshots}
        known = {
            r["name"]: dict(r)
            for r in self.db.execute("SELECT * FROM folders WHERE account_id=?", (account_id,))
        }
        invalid = (
            len(incoming) != len(snapshots)
            or not snapshots
            or not any(snapshot.role == "inbox" for snapshot in snapshots)
            or bool(set(result.deleted_folders) & set(result.renamed_folders))
            or bool(set(result.deleted_folders) & set(incoming))
            or bool(set(result.deleted_folders) & set(result.renamed_folders.values()))
            or len(set(result.renamed_folders.values())) != len(result.renamed_folders)
        )
        if set(known) - set(incoming) - set(result.deleted_folders) - set(result.renamed_folders):
            raise ProviderError(
                "Неполный снимок папок. Кеш сохранён; повторите обновление после восстановления доступа."
            )
        for old, new in result.renamed_folders.items():
            target = incoming.get(new)
            if old not in known and new in known and target is not None:
                if known[new]["uidvalidity"] != target.uidvalidity or known[new]["role"] != target.role:
                    invalid = True
                continue  # replay of already committed rename evidence
            if old not in known or old in incoming or new in known or target is None:
                invalid = True
                continue
            # A confirmed rename preserves the same UID generation. A different
            # generation is not enough evidence to map cached occurrences.
            if known[old]["uidvalidity"] != target.uidvalidity or known[old]["role"] != target.role:
                invalid = True
            loaded = {m.uid for m in target.messages} | set(target.flags_by_uid)
            retained = {
                r[0]
                for r in self.db.execute(
                    "SELECT uid FROM messages WHERE account_id=? AND folder=?", (account_id, old)
                )
            }
            if retained & set(target.all_uids) - loaded:
                invalid = True
        for snapshot in snapshots:
            inventory = set(snapshot.all_uids)
            if (
                not snapshot.inventory_complete
                or not snapshot.uidvalidity
                or len(inventory) != len(snapshot.all_uids)
                or any(not uid.isdecimal() or int(uid) < 1 for uid in inventory)
                or not set(snapshot.flags_by_uid).issubset(inventory)
                or len({m.uid for m in snapshot.messages}) != len(snapshot.messages)
            ):
                invalid = True
            for message in snapshot.messages:
                if (
                    message.folder != snapshot.name
                    or message.uidvalidity != snapshot.uidvalidity
                    or message.uid not in inventory
                    or message.body_state not in {"loaded", "metadata_only"}
                    or (
                        message.body_state == "metadata_only"
                        and (
                            message.body
                            or message.html_body
                            or message.display_body
                            or message.remote_images
                            or message.image_status
                            or message.attachments
                            or not message.size_bytes
                            or message.size_bytes < 1
                            or message.body_unavailable_reason != "message_too_large"
                        )
                    )
                ):
                    invalid = True
        if invalid:
            raise ProviderError(
                "Неподтверждённый снимок или изменение папок. Кеш сохранён; повторите обновление."
            )

    def _rename_folder(self, account_id, old, new):
        email = self.account(account_id)["email"]
        rows = self.db.execute(
            "SELECT * FROM messages WHERE account_id=? AND folder=?", (account_id, old)
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            key = hashlib.sha256(f"{email}\0{new}\0{row['uidvalidity']}\0{row['uid']}".encode()).hexdigest()
            payload.update(id=key, folder=new)
            self.db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?,?)",
                (
                    account_id,
                    key,
                    new,
                    row["uidvalidity"],
                    row["uid"],
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
            # Preserve thread evidence for missing/colliding header IDs as well.
            self.db.execute(
                "INSERT OR REPLACE INTO thread_ids SELECT account_id,?,thread_id FROM thread_ids "
                "WHERE account_id=? AND anchor=?",
                ("occurrence:" + key, account_id, "occurrence:" + row["id"]),
            )
        self.db.execute("DELETE FROM messages WHERE account_id=? AND folder=?", (account_id, old))
        self.db.execute("UPDATE folders SET name=? WHERE account_id=? AND name=?", (new, account_id, old))

    @timed("sqlite")
    def sync(self, account_id, snapshots, limit):
        result = snapshots if isinstance(snapshots, SyncResult) else SyncResult(list(snapshots))
        with self.lock, self.db:
            self._validate_snapshot(account_id, result)
            for old, new in result.renamed_folders.items():
                self._rename_folder(account_id, old, new)
            for folder in result.deleted_folders:
                self.db.execute("DELETE FROM messages WHERE account_id=? AND folder=?", (account_id, folder))
                self.db.execute("DELETE FROM folders WHERE account_id=? AND name=?", (account_id, folder))
            snapshots = result.snapshots
            complete = True
            for snapshot in snapshots:
                complete &= len(snapshot.messages) == len(snapshot.all_uids)
                valid_uids = set(snapshot.all_uids)
                for row in self.db.execute(
                    "SELECT id,uidvalidity,uid FROM messages WHERE account_id=? AND folder=?",
                    (account_id, snapshot.name),
                ).fetchall():
                    if row["uidvalidity"] != snapshot.uidvalidity or row["uid"] not in valid_uids:
                        self.db.execute(
                            "DELETE FROM messages WHERE account_id=? AND id=?", (account_id, row["id"])
                        )
                for uid, flags in snapshot.flags_by_uid.items():
                    row = self.db.execute(
                        "SELECT id,payload FROM messages WHERE account_id=? AND folder=? AND uidvalidity=? AND uid=?",
                        (account_id, snapshot.name, snapshot.uidvalidity, uid),
                    ).fetchone()
                    if row:
                        payload = json.loads(row["payload"])
                        payload["flags"] = flags
                        payload["in_inbox"] = (
                            snapshot.role == "inbox"
                            and payload["direction"] == "incoming"
                            and "\\Deleted" not in flags
                        )
                        self.db.execute(
                            "UPDATE messages SET payload=? WHERE account_id=? AND id=?",
                            (json.dumps(payload, ensure_ascii=False), account_id, row["id"]),
                        )
                body_loaded = 0
                for message in snapshot.messages:
                    payload = message.dump()
                    if message.body_state == "metadata_only":
                        previous = self.db.execute(
                            "SELECT payload FROM messages WHERE account_id=? AND id=? AND folder=? AND uidvalidity=? AND uid=?",
                            (account_id, message.id, message.folder, message.uidvalidity, message.uid),
                        ).fetchone()
                        if previous:
                            old = json.loads(previous[0])
                            if old.get("body_state", "loaded") == "loaded":
                                payload.update(
                                    body=old["body"],
                                    attachments=old["attachments"],
                                    body_state="loaded",
                                    body_unavailable_reason=None,
                                )
                                for field in ("html_body", "display_body", "remote_images", "image_status"):
                                    if field in old:
                                        payload[field] = old[field]
                    available = payload.get("body_state", "loaded") == "loaded"
                    body_loaded += int(available)
                    complete &= available
                    self.db.execute(
                        "INSERT OR REPLACE INTO messages VALUES(?,?,?,?,?,?)",
                        (
                            account_id,
                            message.id,
                            message.folder,
                            message.uidvalidity,
                            message.uid,
                            json.dumps(payload, ensure_ascii=False),
                        ),
                    )
                self.db.execute(
                    "INSERT OR REPLACE INTO folders VALUES(?,?,?,?,?,?)",
                    (
                        account_id,
                        snapshot.name,
                        snapshot.role,
                        snapshot.uidvalidity,
                        len(snapshot.all_uids),
                        body_loaded,
                    ),
                )
            # Complete means all messages in the supported folders, not entire mailbox.
            coverage = "complete" if complete and any(s.role == "sent" for s in snapshots) else "partial"
            self.db.execute(
                "UPDATE accounts SET last_sync=?,error=NULL,coverage=?,sync_limit=? WHERE id=?",
                (now(), coverage, limit, account_id),
            )

    def error(self, account_id):
        with self.lock, self.db:
            self.db.execute(
                "UPDATE accounts SET error=?,coverage='stale' WHERE id=?",
                ("Не удалось обновить почту. Кеш доступен; проверьте подключение.", account_id),
            )

    def cached_uids(self, account_id):
        with self.lock:
            result = {}
            for row in self.db.execute(
                "SELECT folder,uidvalidity,uid FROM messages WHERE account_id=?", (account_id,)
            ):
                entry = result.setdefault(row["folder"], {"uidvalidity": row["uidvalidity"], "uids": []})
                entry["uids"].append(row["uid"])
            return result

    def projections(self, account_id):
        account = self.account(account_id)
        with self.lock, self.db:
            messages = [
                json.loads(r[0])
                for r in self.db.execute(
                    "SELECT payload FROM messages WHERE account_id=? ORDER BY id", (account_id,)
                )
            ]
            # Reclassify legacy cached payloads in memory using trusted folder roles.
            # No cache rewrite, account/chat ID migration or header alteration.
            roles = {
                r[0]: r[1]
                for r in self.db.execute("SELECT name,role FROM folders WHERE account_id=?", (account_id,))
            }
            for message in messages:
                role = roles.get(message["folder"])
                if role is not None:
                    senders = [
                        a.email
                        for a in addresses(
                            [
                                value
                                for key, values in message.get("headers", {}).items()
                                if key.lower() == "from"
                                for value in values
                            ]
                        )
                    ]
                    # Old synthetic/legacy payloads may not have original headers.
                    if not message.get("headers") and message["from"]["email"]:
                        senders = [message["from"]["email"]]
                    message["direction"] = mail_direction(
                        account["email"], senders, role, account["provider"]
                    )
                    message["in_inbox"] = (
                        role == "inbox"
                        and message["direction"] == "incoming"
                        and "\\Deleted" not in message["flags"]
                    )
            if self.outbox is not None:
                messages = self.outbox.presentation(account_id, messages)
            old = {
                r["anchor"]: r["thread_id"]
                for r in self.db.execute(
                    "SELECT * FROM thread_ids WHERE account_id=? ORDER BY rowid", (account_id,)
                )
            }
            # Remember observed ambiguity even if one conflicting copy later
            # leaves the cached window/provider. No schema migration is needed.
            prefix = "ambiguous-id:"
            remembered = {anchor[len(prefix) :] for anchor in old if anchor.startswith(prefix)}
            anchors, ambiguous = thread_anchors(messages, remembered)
            _, buckets = project(
                account["email"],
                messages,
                ambiguous_ids=ambiguous,
                provider=account["provider"],
                resolve_contacts=False,
            )
            groups = {}
            for values in buckets.values():
                for message in values:
                    groups.setdefault(message["thread_id"], []).append(message)
            physical_known = {m.get("message_id") for m in messages if "occurrence:" + m["id"] in old}
            candidates, owners = {}, {}
            for current, values in groups.items():
                evidence = []
                for m in values:
                    physical = "occurrence:" + m["id"]
                    evidence.append(physical)
                    if m.get("message_id") not in ambiguous:
                        evidence.append(anchors[m["id"]])
                    elif m["message_id"] not in physical_known:
                        # Legacy stores have only Message-ID aliases. If that
                        # alias could refer to multiple new branches, retire the
                        # selection instead of picking one occurrence arbitrarily.
                        evidence.append(m["message_id"])
                candidates[current] = list(dict.fromkeys(old[a] for a in evidence if a in old))
                for previous in candidates[current]:
                    owners.setdefault(previous, set()).add(current)
            split = {previous for previous, components in owners.items() if len(components) > 1}
            for previous in split:
                self.db.execute(
                    "UPDATE chat_settings SET active_thread=NULL WHERE account_id=? AND active_thread=?",
                    (account_id, previous),
                )
            selected = {
                r[0]
                for r in self.db.execute(
                    "SELECT active_thread FROM chat_settings WHERE account_id=?", (account_id,)
                )
            }
            aliases = {}
            for current, values in groups.items():
                safe = [previous for previous in candidates[current] if previous not in split]
                fallback = digest("split:" + current) if current in split else current
                stable = next(
                    (previous for previous in safe if previous in selected), safe[0] if safe else fallback
                )
                aliases[current] = stable
                for previous in safe:
                    if previous != stable:
                        self.db.execute(
                            "UPDATE chat_settings SET active_thread=? WHERE account_id=? AND active_thread=?",
                            (stable, account_id, previous),
                        )
                        self.db.execute(
                            "UPDATE thread_ids SET thread_id=? WHERE account_id=? AND thread_id=?",
                            (stable, account_id, previous),
                        )
                for message in values:
                    for anchor in {"occurrence:" + message["id"], anchors[message["id"]]}:
                        self.db.execute(
                            "INSERT OR REPLACE INTO thread_ids VALUES(?,?,?)", (account_id, anchor, stable)
                        )
            for identifier in ambiguous:
                self.db.execute(
                    "INSERT OR REPLACE INTO thread_ids VALUES(?,?,?)", (account_id, prefix + identifier, "")
                )
            chats, buckets = project(
                account["email"],
                messages,
                aliases,
                ambiguous_ids=ambiguous,
                provider=account["provider"],
                resolve_contacts=False,
            )
            return self.contacts.merge(account_id, chats, buckets)

    def active_thread(self, account_id, chat_id):
        with self.lock:
            row = self.db.execute(
                "SELECT active_thread FROM chat_settings WHERE account_id=? AND chat_id=?",
                (account_id, chat_id),
            ).fetchone()
            return row[0] if row else None

    def set_thread(self, account_id, chat_id, thread_id):
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO chat_settings VALUES(?,?,?)", (account_id, chat_id, thread_id)
            )
            if self.outbox is not None:
                self.outbox.bump_revision(account_id, chat_id)
