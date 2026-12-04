"""Pure conversation projections, independent from transport and persistence."""

import hashlib

from .identity import is_self
from .contact_views import ephemeral_views


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def thread_anchors(messages: list[dict], ambiguous_ids=()) -> tuple[dict[str, str], set[str]]:
    """Repeated header IDs are ambiguous, even if copies look identical.

    No physical or visual deduplication is performed here. A reference to an
    ambiguous identifier cannot safely choose one occurrence as its parent.
    """
    occurrences = {}
    for message in messages:
        if message.get("message_id"):
            occurrences.setdefault(message["message_id"], set()).add(message["id"])
    ambiguous = set(ambiguous_ids) | {key for key, values in occurrences.items() if len(values) > 1}
    return {
        message["id"]: (
            message["message_id"]
            if message.get("message_id") and message["message_id"] not in ambiguous
            else "occurrence:" + message["id"]
        )
        for message in messages
    }, ambiguous


def project(
    account: str,
    messages: list[dict],
    thread_aliases: dict | None = None,
    ambiguous_ids=(),
    *,
    provider: str | None = None,
    resolve_contacts: bool = True,
) -> tuple[list[dict], dict[str, list[dict]]]:
    # Connect header IDs across the loaded dataset, never by subject.
    parent = {}
    anchors, ambiguous = thread_anchors(messages, ambiguous_ids)

    def root(value):
        parent.setdefault(value, value)
        trail = []
        current = value
        while parent[current] != current:
            trail.append(current)
            current = parent[current]
        for node in trail:
            parent[node] = current
        return current

    def union(a, b):
        a, b = root(a), root(b)
        if a != b:
            parent[a] = b

    for m in messages:
        anchor = anchors[m["id"]]
        root(anchor)
        ancestry = list(m.get("references", []))
        if m.get("in_reply_to") and m["in_reply_to"] not in ancestry:
            ancestry.append(m["in_reply_to"])
        # Do not bridge other roots through a chain with an ambiguous parent.
        # Replies to this isolated message can still form a new safe branch.
        if any(ref in ambiguous for ref in ancestry):
            ancestry = []
        if ancestry:
            oldest = ancestry[0]
            union(anchor, oldest)
            for ref in ancestry[1:]:
                union(ref, oldest)
    buckets = {}
    chats = {}
    for source in messages:
        m = dict(source)
        sender = m["from"]["email"]
        recipients = {a["email"] for a in m["to"] + m["cc"] + m.get("bcc", [])}
        participants = sorted(
            address
            for address in recipients | ({sender} if sender else set())
            if not is_self(account, address, provider)
        )
        # Preserve existing case-insensitive matching of the connected account.
        # Other contact local parts remain distinct; no provider alias guessing.
        visible_own = any(is_self(account, address, provider) for address in recipients)
        personal = (
            len(participants) == 1
            and not m.get("list_id")
            and (m["direction"] == "outgoing" or (m["direction"] == "incoming" and visible_own))
        )
        anchor = anchors[m["id"]]
        m["thread_id"] = digest(root(anchor))
        m["thread_id"] = (thread_aliases or {}).get(m["thread_id"], m["thread_id"])
        if personal:
            kind = "personal"
            chat_id = digest("personal:" + participants[0])
            title = sender if m["direction"] != "outgoing" else participants[0]
            if m["direction"] != "outgoing":
                title = m["from"]["name"] or title
        else:
            # Conservative: no universal group continuity. Header-connected thread
            # AND exact visible recipient set. Hidden/unknown recipients isolated.
            kind = "group" if len(participants) > 1 or m.get("list_id") else "uncertain"
            chat_id = digest(kind + ":" + ",".join(participants) + ":" + m["thread_id"])
            title = "Группа: " + ", ".join(participants) if kind == "group" else "Неопределённая переписка"
        m["unread"] = m["direction"] == "incoming" and "\\Seen" not in m["flags"]
        buckets.setdefault(chat_id, []).append(m)
        chat = chats.setdefault(
            chat_id,
            {
                "id": chat_id,
                "title": title,
                "kind": kind,
                "participants": participants,
                "last_message": "",
                "last_activity": "",
                "unread_count": 0,
                "in_inbox": False,
                "participated": False,
            },
        )
        chat["in_inbox"] |= m["in_inbox"]
        chat["participated"] |= m["direction"] == "outgoing"
        chat["unread_count"] += int(m["unread"])
        if m["date"] >= chat["last_activity"]:
            chat["last_activity"] = m["date"]
            chat["last_message"] = m["body"][:160] or m["subject"]
    for values in buckets.values():
        values.sort(key=lambda m: (m["date"], m["id"]))
    ordered = sorted(chats.values(), key=lambda c: (c["last_activity"], c["id"]), reverse=True)
    return ephemeral_views(ordered, buckets) if resolve_contacts else (ordered, buckets)
