"""MIME characterization, not attachment feature claims. Artificial data only."""

import json
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from uuid import uuid4

import pytest

from backend.normalize import normalize
from backend.outbox import Outbox
from backend.provider import ImapAdapter
from backend.provider_config import PROFILES, get_profile
from backend.secrets import SecretStore
from backend.sent_persistence import SentPersistence
from backend.sending import PreparedMail, SMTPTransport
from backend.storage import Store
from backend.models import ProviderError
from test_multi_provider import Peer, ReadClient


def mime(kind, sender="contact@example.test", recipient="recipient@example.test"):
    mail = EmailMessage(policy=policy.SMTP)
    mail["From"], mail["To"] = sender, recipient
    mail["Subject"], mail["Message-ID"] = "MIME тест 👋", "<mime@example.test>"
    mail["Date"] = "Mon, 02 Nov 2026 10:00:00 +0000"
    mail["In-Reply-To"], mail["References"] = (
        "<parent@example.test>",
        "<root@example.test> <parent@example.test>",
    )
    mail["X-Email-Messenger-Send-ID"] = str(uuid4())
    mail.set_content("Основной текст 👋 https://example.test/")
    if kind in {"alternative", "inline", "multiple"}:
        mail.add_alternative('<p>HTML текст<img src="cid:picture"></p>', subtype="html")
    if kind in {"pdf", "multiple", "malformed_attachment"}:
        mail.add_attachment(b"%PDF-synthetic\n", maintype="application", subtype="pdf", filename="тест.pdf")
    if kind in {"jpeg", "multiple", "large"}:
        mail.add_attachment(
            b"\xff\xd8" + b"x" * (1024 * 1024 if kind == "large" else 20),
            maintype="image",
            subtype="jpeg",
            filename="photo.jpg",
        )
    if kind in {"inline", "multiple"}:
        # Find the HTML alternative even when the root was promoted to mixed.
        html = next(p for p in mail.walk() if p.get_content_type() == "text/html")
        html.add_related(b"\xff\xd8inline", maintype="image", subtype="jpeg", cid="<picture>")
    if kind == "forwarded":
        child = EmailMessage()
        child["From"], child["To"] = "child@example.test", "other@example.test"
        child.set_content("NESTED BODY MUST NOT MIX INTO PARENT")
        mail.add_attachment(child, filename="forwarded.eml")
    if kind == "malformed_attachment":
        mail.get_payload()[-1].set_payload("%%%not-valid-base64%%%")
    raw = mail.as_bytes()
    if kind == "malformed":
        raw = raw.replace(b'charset="utf-8"', b'charset="unknown-synthetic-charset"')
        raw += b"\xff\xfe"
    return raw


@pytest.mark.parametrize(
    "kind",
    [
        "plain",
        "alternative",
        "pdf",
        "jpeg",
        "inline",
        "forwarded",
        "multiple",
        "large",
        "malformed",
        "malformed_attachment",
    ],
)
def test_supported_metadata_and_documented_mime_limits(kind):
    raw = mime(kind)
    result = normalize(raw, "recipient@example.test", "INBOX", "7", "42", [], "inbox")
    assert "Основной текст 👋" in result.body
    assert "HTML текст" not in result.body and "NESTED BODY" not in result.body
    assert (result.folder, result.uidvalidity, result.uid) == ("INBOX", "7", "42")
    assert result.message_id == "<mime@example.test>"
    assert result.references == ["<root@example.test>", "<parent@example.test>"]
    expected = {
        "pdf": 1,
        "jpeg": 1,
        "inline": 1,
        "multiple": 3,
        "forwarded": 1,
        "large": 1,
        "malformed_attachment": 1,
    }.get(kind, 0)
    assert len(result.attachments) == expected
    for attachment in result.attachments:
        assert set(attachment) == {"filename", "size", "content_type"}
        assert attachment["size"] > 0
    # This deliberately malformed JPEG is metadata only, never a renderable CID.
    if kind in {"inline", "multiple"}:
        assert result.image_status == {"invalid_image": 1}
        assert 'class="blocked-image"' in result.html_body
        assert 'data:image/' not in result.html_body
        assert result.attachments[0]["content_type"] == "image/jpeg"
    assert b"\xff\xd8" not in json.dumps(result.dump()).encode()
    again = normalize(raw, "recipient@example.test", "INBOX", "7", "42", [], "inbox")
    assert again.id == result.id


@pytest.mark.parametrize("provider", PROFILES)
@pytest.mark.parametrize(
    "kind", ["plain", "alternative", "pdf", "jpeg", "inline", "forwarded", "multiple", "malformed"]
)
def test_transports_and_journals_keep_exact_original_mime(tmp_path, monkeypatch, provider, kind):
    peer = Peer(get_profile(provider))
    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", peer.ssl)
    monkeypatch.setattr("backend.sending.smtplib.SMTP_SSL", peer.smtp_ssl)
    raw = mime(kind, peer.own, "contact@example.test")
    store = Store(tmp_path / "synthetic.db")
    account = store.add_account(peer.own, provider)["id"]
    outbox = Outbox(store)
    request_id = str(uuid4())
    intent = {
        "request_id": request_id,
        "chat_id": "synthetic-chat",
        "mode": "new",
        "subject": "MIME тест 👋",
        "body": "Synthetic",
    }
    prepared = PreparedMail(peer.own, ["contact@example.test"], [], raw, "<mime@example.test>")
    outbox.reserve(account, intent, prepared, "synthetic-chat", "", str(uuid4()))
    SMTPTransport(peer.own, peer.password, profile=peer.profile).send(prepared)
    outbox.finish(account, request_id, "accepted", "smtp_accepted")
    secrets = SecretStore()
    secrets._backend = None
    secrets.put(account, peer.password, False)
    service = SentPersistence(outbox, secrets, scope=(account, request_id))
    result = service.process(account, request_id, persist=True)
    assert result["state"] == "persisted" and result["attempt_count"] == 1
    assert bytes(outbox.get(account, request_id)["wire"]) == raw
    assert peer.smtp_wires == peer.append_wires == [raw]
    original = BytesParser(policy=policy.default).parsebytes(raw)
    saved = BytesParser(policy=policy.default).parsebytes(peer.append_wires[0])
    for name in ("Message-ID", "Subject", "Date", "In-Reply-To", "References"):
        assert str(saved[name]) == str(original[name])
    assert [p.get_content_type() for p in original.walk()] == [p.get_content_type() for p in saved.walk()]
    # No API/UI attachment submission was added: testing low-level byte contracts only.


def test_oversize_missing_metadata_rejects_snapshot_without_partial_cache_changes(tmp_path, monkeypatch):
    peer = Peer(get_profile("mailru"))
    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", peer.ssl)
    store = Store(tmp_path / "synthetic.db")
    account = store.add_account(peer.own, "mailru")["id"]
    adapter = ImapAdapter(peer.own, peer.password, profile=peer.profile)
    store.sync(account, adapter.fetch(50), 50)
    before = list(store.db.execute("SELECT id,payload FROM messages"))
    original = ReadClient.uid

    def oversized(self, command, *args):
        if command == "fetch" and args == ("2", "(RFC822.SIZE)"):
            return "OK", [b"2 (UID 2 RFC822.SIZE 10485761)"]
        return original(self, command, *args)

    monkeypatch.setattr(ReadClient, "uid", oversized)
    with pytest.raises(ProviderError) as error:
        snapshots = adapter.fetch(50, store.cached_uids(account))
        store.sync(account, snapshots, 50)
    assert error.value.reason_code == "fetch_headers_failed"
    assert [tuple(r) for r in store.db.execute("SELECT id,payload FROM messages")] == [
        tuple(r) for r in before
    ]
    assert peer.clients[-1].closed
