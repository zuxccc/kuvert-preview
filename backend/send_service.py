"""Prepare/claim/submit/finalize once; SMTP and SQLite are not one transaction."""

import json
from uuid import uuid4

from .conversations import digest
from .outbox import Outbox
from .sending import SendError, build_mail, SMTPTransport, address
from .provider_config import get_profile
from .normalize import addresses
from .identity import contact_key, equivalent_contacts, is_self
from .contact_views import find_chat, context_address


def message_destination(account, target):
    """Real reply destination, never a canonical/display address."""
    if target["direction"] == "incoming":
        destination = target["from"]["email"]
        reply_to = [
            value
            for key, values in target.get("headers", {}).items()
            if key.lower() == "reply-to"
            for value in values
        ]
        if reply_to:
            parsed = addresses(reply_to)
            if len(parsed) != 1 or not equivalent_contacts(parsed[0].email, destination):
                raise SendError("Адрес ответа отличается от адреса контакта.", "reply_recipient_changed")
            destination = parsed[0].email
    else:
        targets = {
            a["email"]
            for a in target["to"] + target["cc"]
            if not is_self(account["email"], a["email"], account["provider"])
        }
        if len(targets) != 1:
            raise SendError("Адресат не определён.", "reply_recipient_changed")
        destination = next(iter(targets))
    return address(destination)


class SendService:
    def __init__(self, store, secrets, transport_factory=None, *, auto_accounts=()):
        self.store, self.secrets, self.transport_factory = store, secrets, transport_factory
        self.auto_accounts = frozenset(auto_accounts)
        self.outbox = Outbox(store)

    def send(self, account_id, intent, *, recipient=None, on_reserve=None):
        existing = self.outbox.existing(account_id, intent)
        if existing:
            return existing
        account = self.store.account(account_id)
        chats, buckets = self.store.projections(account_id)
        chat = find_chat(chats, intent["chat_id"])
        if recipient is not None:
            recipient = address(recipient)
        if chat is None and recipient is not None and intent["mode"] == "new":
            if intent["chat_id"] != digest("personal:" + recipient):
                raise SendError("Некорректный адресат.", "invalid_recipient")
            chat = next(
                (
                    c
                    for c in chats
                    if c["kind"] == "personal" and equivalent_contacts(c["participants"][0], recipient)
                ),
                None,
            )
            if chat is None:
                chat = {"id": intent["chat_id"], "kind": "personal", "participants": [recipient]}
        if not chat or chat["kind"] != "personal":
            raise SendError("Отправка пока доступна только в личном чате.", "personal_chat_required")
        destination = recipient or context_address(chat, intent["chat_id"])
        if not equivalent_contacts(destination, chat["participants"][0]):
            raise SendError("Адрес не принадлежит контакту.", "invalid_recipient")
        # Alias views must not bypass an unresolved operation in another legacy
        # context. Never rewrite its UUID/hash or create a second SMTP intent.
        if not contact_key(destination).startswith("address:"):
            for row in self.store.db.execute(
                "SELECT chat_id,payload FROM outgoing WHERE account_id=? AND status IN ('in_flight','uncertain')",
                (account_id,),
            ):
                payload = json.loads(row["payload"])
                targets = payload.get("to", []) + payload.get("cc", [])
                if row["chat_id"] in chat.get("legacy_chat_ids", [chat["id"]]) or any(
                    equivalent_contacts(a["email"], destination) for a in targets
                ):
                    raise SendError(
                        "Сначала проверьте предыдущую отправку этому контакту.", "contact_attempt_active"
                    )
        messages = buckets.get(chat["id"], [])
        mode, target = intent["mode"], None
        if mode == "new":
            if intent.get("thread_id") or intent.get("reply_message_id"):
                raise SendError("Выберите новую тему без цели ответа.", "topic_required")
            subject = intent.get("subject") or ""
        else:
            if mode == "reply":
                target = next((m for m in messages if m["id"] == intent.get("reply_message_id")), None)
                if target is None:
                    raise SendError(
                        "Выбранное письмо недоступно. Выберите его заново.", "reply_target_missing"
                    )
                if intent.get("thread_id") and intent["thread_id"] != target["thread_id"]:
                    raise SendError(
                        "Цепочка выбранного письма изменилась. Выберите письмо заново.", "thread_changed"
                    )
            else:
                candidates = [
                    m for m in messages if m["thread_id"] == intent.get("thread_id") and m.get("message_id")
                ]
                if not candidates:
                    raise SendError("Выберите существующую цепочку.", "thread_required")
                target = candidates[-1]
            subject = target["subject"]
            # No external threading claim through a known ambiguous header ID.
            ambiguous = {
                r[0][len("ambiguous-id:") :]
                for r in self.store.db.execute(
                    "SELECT anchor FROM thread_ids WHERE account_id=? AND anchor LIKE 'ambiguous-id:%'",
                    (account_id,),
                )
            }
            if (
                target["message_id"] in ambiguous
                or set(target.get("references", [])) & ambiguous
                or target.get("in_reply_to") in ambiguous
            ):
                raise SendError(
                    "Заголовки этой цепочки неоднозначны. Создайте новую тему.", "ambiguous_reply_id"
                )
        if target is not None:
            destination = message_destination(account, target)
            if recipient is not None and recipient != destination:
                raise SendError("Проверьте адрес ответа выбранного письма.", "reply_recipient_changed")
            if not equivalent_contacts(destination, chat["participants"][0]):
                raise SendError("Адрес ответа не принадлежит контакту.", "reply_recipient_changed")
        password = self.secrets.get(account_id)
        if not password:
            raise SendError("Введите пароль приложения перед отправкой.", "credentials_required")
        send_id = uuid4().hex
        prepared = build_mail(
            account["email"],
            [destination],
            [],
            subject,
            intent["body"],
            target=target,
            send_id=send_id,
        )
        hint = digest(prepared.message_id) if mode == "new" else target["thread_id"]
        row, claimed = self.outbox.reserve(
            account_id,
            intent,
            prepared,
            intent["chat_id"],
            hint,
            send_id,
            automatic=account_id in self.auto_accounts,
            on_reserve=on_reserve,
        )
        if not claimed:
            return row
        try:
            transport = (
                self.transport_factory(account["email"], password)
                if self.transport_factory
                else SMTPTransport(account["email"], password, profile=get_profile(account["provider"]))
            )
            transport.send(prepared)
        except SendError as exc:
            return self.outbox.finish(account_id, intent["request_id"], exc.status, exc.reason)
        except Exception:
            # Unknown submission outcome is not permission for a second send.
            return self.outbox.finish(account_id, intent["request_id"], "uncertain", "smtp_result_unknown")
        return self.outbox.finish(account_id, intent["request_id"], "accepted", "smtp_accepted")
