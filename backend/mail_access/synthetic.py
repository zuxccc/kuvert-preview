"""Opt-in local QA transports. No socket imports; no network fallback."""

from collections import defaultdict
import threading
from pathlib import Path
import os
from uuid import UUID, uuid4

from ..sending import SendError
from ..sent_adapter import PersistenceError
from ..models import FolderSnapshot
from ..normalize import normalize
from ..outbox import same_mail
from ..sent_adapter import SentEvidence


class SyntheticTransports:
    def __init__(self, ui_fixtures=False, mailbox_root=None):
        self.mailbox_root = Path(mailbox_root) if mailbox_root else None
        self.loaded = set()
        self.ui_fixtures = ui_fixtures
        self.scenarios = {}
        self.sent_wires = defaultdict(list)
        self.sent_calls = 0
        self.append_calls = 0
        self.read_calls = 0
        self.lock = threading.RLock()
        self.before_fetch = None
        self.during_send = None
        self.before_claim = None
        self.after_append = None

    def fixture_directory(self, owner, account):
        # Server-generated UUIDs only, never a caller filesystem path.
        path = self.mailbox_root / str(UUID(owner)) / str(UUID(account))
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    def messages(self, owner, account_id, email):
        if self.mailbox_root and (owner, account_id) not in self.loaded:
            with self.lock:
                directory = self.fixture_directory(owner, account_id)
                self.sent_wires[(owner, account_id)] = [
                    p.read_bytes() for p in sorted(directory.glob("*.eml"))
                ]
                self.loaded.add((owner, account_id))
        return [
            normalize(wire, email, "Sent", "1", str(i), ["\\Seen"], "sent")
            for i, wire in enumerate(
                self.sent_wires[(owner, account_id)], start=1000 if self.ui_fixtures else 1
            )
        ]

    def reader(self, email, password, *, owner, account_id):
        engine = self

        class Reader:
            def check_connection(self):
                return None

            def list_folders(self):
                return [{"name": "INBOX", "role": "inbox"}, {"name": "Sent", "role": "sent"}]

            def fetch(self, limit, cached=None):
                engine.read_calls += 1
                if engine.before_fetch:
                    engine.before_fetch()
                raw = (
                    f"From: person@example.test\r\nTo: {email}\r\nSubject: Synthetic\r\n"
                    "Message-ID: <seed@example.test>\r\nDate: Mon, 02 Nov 2026 10:00:00 +0000\r\n\r\nSynthetic fixture only"
                ).encode()
                seed = normalize(raw, email, "INBOX", "1", "1", [], "inbox")
                with engine.lock:
                    sent = engine.messages(owner, account_id, email)
                if engine.ui_fixtures:
                    incoming, outgoing = engine.reading_fixtures(owner, account_id, email)
                    sent = outgoing + sent
                else:
                    incoming = [seed]
                return [
                    FolderSnapshot("INBOX", "inbox", "1", [m.uid for m in incoming], incoming),
                    FolderSnapshot("Sent", "sent", "1", [m.uid for m in sent], sent),
                ]

        return Reader()

    def reading_fixtures(self, owner, account, email):
        """Stable synthetic source mail, not projections or fabricated Outbox intents."""
        marker = f"Профиль {owner}; аккаунт {account}"

        def message(uid, sender, to, subject, mid, text, folder="INBOX", reply=None, cc=None):
            from email.message import EmailMessage

            mail = EmailMessage()
            mail["From"], mail["To"], mail["Subject"] = sender, to, subject
            mail["Message-ID"] = f"<{account}-{mid}@example.test>"
            mail["Date"] = f"Mon, 02 Nov 2026 10:{int(uid) % 60:02}:00 +0000"
            if reply:
                mail["In-Reply-To"] = f"<{account}-{reply}@example.test>"
                mail["References"] = mail["In-Reply-To"]
            if cc:
                mail["Cc"] = cc
            mail.set_content(text + "\n" + marker)
            return normalize(
                mail.as_bytes(), email, folder, "1", uid, [], "sent" if folder == "Sent" else "inbox"
            )

        inbox = [
            message("1", "Анна <anna@example.test>", email, "Встреча", "anna-a", "Первая независимая тема"),
            message("2", "Анна <anna@example.test>", email, "Встреча", "anna-b", "Вторая независимая тема"),
            message(
                "3",
                "Борис <boris@example.test>",
                email,
                "Документы",
                "boris",
                "Синтетическое входящее письмо",
            ),
            message(
                "4",
                "Анна <anna@example.test>",
                email,
                "Общий план",
                "group",
                "Групповая переписка",
                cc="boris@example.test",
            ),
        ]
        sent = [
            message(
                "100",
                email,
                "Анна <anna@example.test>",
                "Re: Встреча",
                "anna-reply",
                "Синтетический исходящий ответ",
                "Sent",
                "anna-a",
            )
        ]
        return inbox, sent

    def sender(self, email, password, *, owner, account_id):
        engine = self

        class Sender:
            def send(self, prepared):
                engine.sent_calls += 1
                mode = engine.scenarios.get((owner, account_id), "accepted")
                if mode == "failed":
                    raise SendError("Synthetic confirmed failure", "synthetic_rejected", "failed")
                if mode == "uncertain":
                    raise SendError("Synthetic unknown result", "synthetic_unknown", "uncertain")
                if engine.during_send:
                    engine.during_send(prepared)

        return Sender()

    def sent(self, email, password, *, owner, account_id, allow_append=False):
        engine = self

        class Sent:
            def process(self, local, wire, claim=None):
                with engine.lock:
                    matches = [
                        m for m in engine.messages(owner, account_id, email) if same_mail(local, m.dump())
                    ]
                if len(matches) == 1:
                    m = matches[0]
                    return SentEvidence("persisted", "sent_observed", "Sent", "1", m.uid, matches)
                if len(matches) > 1:
                    return SentEvidence("failed", "sent_candidate_ambiguous")
                if engine.before_claim:
                    engine.before_claim()
                if not allow_append or claim is None or not claim():
                    return SentEvidence("pending", "append_not_claimed")
                with engine.lock:
                    if engine.mailbox_root:
                        directory = engine.fixture_directory(owner, account_id)
                        target = directory / f"{len(engine.sent_wires[(owner, account_id)]) + 1:08d}.eml"
                        temporary = directory / (str(uuid4()) + ".tmp")
                        try:
                            fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                            with os.fdopen(fd, "wb") as stream:
                                stream.write(wire)
                                stream.flush()
                                os.fsync(stream.fileno())
                            os.link(temporary, target)  # atomic publication, never overwrite another UID
                        finally:
                            temporary.unlink(missing_ok=True)
                    engine.sent_wires[(owner, account_id)].append(wire)
                    engine.append_calls += 1
                    message = engine.messages(owner, account_id, email)[-1]
                if engine.after_append:
                    engine.after_append()
                if engine.scenarios.get((owner, account_id)) == "sent_uncertain":
                    raise PersistenceError("append_result_unknown", uncertain=True)
                return SentEvidence("persisted", "append_confirmed", "Sent", "1", message.uid, [message])

        return Sent()
