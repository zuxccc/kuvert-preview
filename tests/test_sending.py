"""SMTP and send-ledger tests use fakes/synthetic mail exclusively."""

import smtplib
import ssl
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from uuid import uuid4

import pytest

from backend.app import create_app
from backend.normalize import normalize
from backend.sending import SendError, YandexSMTPTransport, build_mail
from backend.storage import Store
from test_backend import OWN, FakeProvider, FakeSecrets, TestClient, message, snap


class FakeTransport:
    calls = []
    failure = None
    callback = None

    def __init__(self, email, password):
        assert email == OWN and password == "synthetic-password"

    def send(self, prepared):
        self.calls.append(prepared)
        if self.callback:
            type(self).callback(prepared)
        if self.failure:
            raise self.failure


@pytest.fixture
def sending_api(tmp_path):
    FakeTransport.calls, FakeTransport.failure, FakeTransport.callback = [], None, None
    FakeProvider.fail = False
    a = message("1", mid="<root-a@example.test>", subject="Одинаковая тема")
    b = message("2", mid="<root-b@example.test>", subject="Одинаковая тема")
    reply = message(
        "3",
        mid="<reply-a@example.test>",
        subject=a.subject,
        reply=a.message_id,
        refs=a.message_id,
        date="Mon, 02 Nov 2026 11:00:00 +0000",
    )
    FakeProvider.snapshots = [snap([a, b, reply]), snap([], "sent")]
    store = Store(tmp_path / "send.db")
    app = create_app(
        store=store,
        provider_factory=FakeProvider,
        secret_store=FakeSecrets(),
        token="synthetic-token",
        sending_enabled=True,
        transport_factory=FakeTransport,
    )
    client = TestClient(app, "http://127.0.0.1:8765", {"Authorization": "Bearer synthetic-token"})
    account = client.post("/api/accounts", json={"email": OWN, "password": "synthetic-password"}).json()["id"]
    assert client.post(f"/api/accounts/{account}/sync", json={}).status_code == 200
    chat = client.get(f"/api/accounts/{account}/chats").json()["chats"][0]["id"]
    return client, app, account, chat, [a, b, reply]


def intent(chat, **kwargs):
    return {
        "request_id": str(uuid4()),
        "chat_id": chat,
        "mode": "new",
        "subject": "Новая тема",
        "body": "Привет! Тестовое сообщение.",
        **kwargs,
    }


def detail(client, account, chat):
    return client.get(f"/api/accounts/{account}/chats/{chat}").json()


def submit(client, account, payload):
    return client.post(f"/api/accounts/{account}/send", json=payload)


def parsed(prepared):
    return BytesParser(policy=policy.default).parsebytes(prepared.wire)


def find_message(details, mid):
    return next(m for m in details["messages"] if m["message_id"] == mid)


def sent_copy(wire, uid="51", **changes):
    m = normalize(wire, OWN, "Sent", "10", uid, ["\\Seen"], "sent")
    for key, value in changes.items():
        setattr(m, key, value)
    return m


def sync_sent(client, account, inbox, sent):
    FakeProvider.snapshots = [snap(inbox), snap(sent, "sent")]
    return client.post(f"/api/accounts/{account}/sync", json={})


def test_new_topic_headers_cyrillic_history_and_dialogs(sending_api):
    client, _, account, chat, _ = sending_api
    assert client.get("/api/session").json()["sending_enabled"] is True
    result = submit(client, account, intent(chat))
    assert result.status_code == 202
    assert result.json()["send"]["status"] == "accepted"
    mail = parsed(FakeTransport.calls[0])
    assert str(mail["From"]) == OWN
    assert str(mail["To"]) == "alice@example.org"
    assert str(mail["Subject"]) == "Новая тема"
    assert mail.get_content() == "Привет! Тестовое сообщение.\r\n"
    assert mail["Message-ID"] and parsedate_to_datetime(str(mail["Date"])).tzinfo is not None
    assert mail["In-Reply-To"] is None and mail["References"] is None
    details = detail(client, account, chat)
    outgoing = find_message(details, str(mail["Message-ID"]))
    assert outgoing["direction"] == "outgoing" and outgoing["send_status"] == "accepted"
    assert outgoing["send_reconciled"] is False
    assert details["active_thread_id"] == outgoing["thread_id"]
    assert client.get(f"/api/accounts/{account}/chats?section=dialogs").json()["chats"][0]["id"] == chat


def test_continue_uses_latest_appropriate_message_not_subject(sending_api):
    client, _, account, chat, source = sending_api
    details = detail(client, account, chat)
    chosen = find_message(details, source[0].message_id)
    payload = intent(chat, mode="continue", thread_id=chosen["thread_id"])
    payload.pop("subject")
    assert submit(client, account, payload).status_code == 202
    mail = parsed(FakeTransport.calls[0])
    assert str(mail["In-Reply-To"]) == source[2].message_id
    assert str(mail["References"]) == source[0].message_id + " " + source[2].message_id
    assert str(mail["Subject"]) == source[0].subject
    assert source[1].message_id not in str(mail["References"])


def test_exact_reply_does_not_use_latest_message(sending_api):
    client, _, account, chat, source = sending_api
    target = find_message(detail(client, account, chat), source[0].message_id)
    payload = intent(chat, mode="reply", reply_message_id=target["id"], thread_id=target["thread_id"])
    payload.pop("subject")
    assert submit(client, account, payload).status_code == 202
    mail = parsed(FakeTransport.calls[0])
    assert str(mail["In-Reply-To"]) == source[0].message_id != source[2].message_id
    assert str(mail["References"]) == source[0].message_id


def test_repeat_click_and_changed_same_key_never_resubmit(sending_api):
    client, _, account, chat, _ = sending_api
    payload = intent(chat)
    first = submit(client, account, payload)
    assert first.status_code == 202
    assert submit(client, account, payload).json()["send"]["id"] == first.json()["send"]["id"]
    assert submit(client, account, {**payload, "body": "different"}).status_code == 409
    assert len(FakeTransport.calls) == 1


def test_get404_then_late_or_repeated_post_with_same_key_sends_once(sending_api):
    client, _, account, chat, _ = sending_api
    payload = intent(chat)
    assert client.get(f"/api/accounts/{account}/sends/{payload['request_id']}").status_code == 404
    assert submit(client, account, payload).status_code == 202
    assert submit(client, account, payload).json()["send"]["status"] == "accepted"
    assert len(FakeTransport.calls) == 1


def test_in_flight_repeat_returns_status_without_transport(sending_api):
    client, _, account, chat, _ = sending_api
    payload = intent(chat)
    nested = []

    def callback(prepared):
        nested.append(submit(client, account, payload))

    FakeTransport.callback = callback
    assert submit(client, account, payload).status_code == 202
    assert nested[0].json()["send"]["status"] == "in_flight"
    assert len(FakeTransport.calls) == 1


@pytest.mark.parametrize("status", ["failed", "uncertain"])
def test_transport_failure_is_visible_durable_and_not_retried(sending_api, status):
    client, app, account, chat, _ = sending_api
    FakeTransport.failure = SendError("Safe synthetic error", "smtp_network_error", status)
    payload = intent(chat)
    result = submit(client, account, payload)
    assert result.status_code == 502 and result.json()["send"]["status"] == status
    assert submit(client, account, payload).json()["send"]["status"] == status
    assert len(FakeTransport.calls) == 1
    assert len(detail(client, account, chat)["messages"]) == 3
    restarted = create_app(
        store=Store(app.state.store.path),
        provider_factory=FakeProvider,
        secret_store=FakeSecrets(),
        token="restart",
        sending_enabled=True,
        transport_factory=FakeTransport,
    )
    other = TestClient(restarted, "http://127.0.0.1:8765", {"Authorization": "Bearer restart"})
    assert submit(other, account, payload).json()["send"]["status"] == status
    assert len(FakeTransport.calls) == 1


def test_restart_of_in_flight_request_becomes_uncertain_no_resend(sending_api):
    client, app, account, chat, _ = sending_api
    payload = intent(chat)
    assert submit(client, account, payload).status_code == 202
    with app.state.store.db:
        app.state.store.db.execute("UPDATE outgoing SET status='in_flight'")
    restarted = create_app(
        store=Store(app.state.store.path),
        secret_store=FakeSecrets(),
        token="restart",
        sending_enabled=True,
        transport_factory=FakeTransport,
    )
    other = TestClient(restarted, "http://127.0.0.1:8765", {"Authorization": "Bearer restart"})
    assert (
        other.get(f"/api/accounts/{account}/sends/{payload['request_id']}").json()["send"]["status"]
        == "uncertain"
    )
    assert submit(other, account, payload).json()["send"]["status"] == "uncertain"
    assert len(FakeTransport.calls) == 1


def test_sent_reconciliation_hides_only_local_projection_and_keeps_physical(sending_api):
    client, app, account, chat, inbox = sending_api
    payload = intent(chat)
    result = submit(client, account, payload).json()
    mid = result["send"]["message_id"]
    assert len(detail(client, account, chat)["messages"]) == 4
    active = detail(client, account, chat)["active_thread_id"]
    physical = sent_copy(FakeTransport.calls[0].wire)
    assert sync_sent(client, account, inbox, [physical]).status_code == 200
    for _ in range(2):
        details = detail(client, account, chat)
        assert len([m for m in details["messages"] if m["message_id"] == mid]) == 1
        matched = find_message(details, mid)
        assert matched["id"] == physical.id and matched["send_reconciled"]
        assert details["active_thread_id"] == active
        assert sync_sent(client, account, inbox, [physical]).status_code == 200
    assert app.state.store.db.execute("SELECT count(*) FROM messages WHERE folder='Sent'").fetchone()[0] == 1
    assert client.get(f"/api/accounts/{account}/sends/{payload['request_id']}").json()["send"]["reconciled"]
    # Later provider deletion does not resurrect the local accepted overlay.
    sync_sent(client, account, inbox, [])
    assert all(m["message_id"] != mid for m in detail(client, account, chat)["messages"])


def test_same_message_id_with_different_content_does_not_reconcile(sending_api):
    client, _, account, chat, inbox = sending_api
    result = submit(client, account, intent(chat)).json()
    bad = sent_copy(FakeTransport.calls[0].wire, body="different content")
    sync_sent(client, account, inbox, [bad])
    matches = [
        m
        for m in detail(client, account, chat)["messages"]
        if m["message_id"] == result["send"]["message_id"]
    ]
    assert len(matches) == 2
    assert len({m["thread_id"] for m in matches}) == 2


def test_multiple_matching_sent_occurrences_are_not_physically_or_visually_deleted(sending_api):
    client, app, account, chat, inbox = sending_api
    result = submit(client, account, intent(chat)).json()
    wire = FakeTransport.calls[0].wire
    sync_sent(client, account, inbox, [sent_copy(wire, "51"), sent_copy(wire, "52")])
    matches = [
        m
        for m in detail(client, account, chat)["messages"]
        if m["message_id"] == result["send"]["message_id"]
    ]
    assert len(matches) == 2 and all(not m["id"].startswith("local:") for m in matches)
    assert app.state.store.db.execute("SELECT count(*) FROM messages WHERE folder='Sent'").fetchone()[0] == 2


def test_uncertain_smtp_is_resolved_only_by_matching_sent_evidence(sending_api):
    client, _, account, chat, inbox = sending_api
    FakeTransport.failure = SendError("Unknown", "smtp_network_error", "uncertain")
    payload = intent(chat)
    assert submit(client, account, payload).status_code == 502
    sync_sent(client, account, inbox, [sent_copy(FakeTransport.calls[0].wire)])
    result = client.get(f"/api/accounts/{account}/sends/{payload['request_id']}").json()
    assert result["send"]["status"] == "accepted" and result["send"]["reconciled"]
    assert len(FakeTransport.calls) == 1


def test_new_manual_selection_is_not_overwritten_by_late_send_ack(sending_api):
    client, _, account, chat, source = sending_api
    before = detail(client, account, chat)
    branch_b = find_message(before, source[1].message_id)["thread_id"]

    def callback(prepared):
        client.put(f"/api/accounts/{account}/chats/{chat}/active-thread", json={"thread_id": branch_b})

    FakeTransport.callback = callback
    payload = intent(chat, selection_revision=before["selection_revision"])
    assert submit(client, account, payload).status_code == 202
    assert detail(client, account, chat)["active_thread_id"] == branch_b


def test_delayed_send_request_does_not_overwrite_newer_selection(sending_api):
    client, _, account, chat, source = sending_api
    before = detail(client, account, chat)
    branch_b = find_message(before, source[1].message_id)["thread_id"]
    payload = intent(chat, selection_revision=before["selection_revision"])
    client.put(f"/api/accounts/{account}/chats/{chat}/active-thread", json={"thread_id": branch_b})
    assert submit(client, account, payload).status_code == 202
    assert detail(client, account, chat)["active_thread_id"] == branch_b


def test_same_key_retry_ignores_only_selection_revision(sending_api):
    client, _, account, chat, _ = sending_api
    payload = intent(chat, selection_revision=0)
    assert submit(client, account, payload).status_code == 202
    assert (
        submit(client, account, {**payload, "selection_revision": 999}).json()["send"]["status"] == "accepted"
    )
    assert len(FakeTransport.calls) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"subject": "injected\r\nBcc: stolen@example.test"},
        {"body": "   "},
        {"mode": "new", "thread_id": "unrelated-old-thread"},
        {"to": ["stolen@example.test"]},
        {"cc": ["stolen@example.test"]},
        {"mode": "reply", "reply_message_id": "other-account-message"},
        {"mode": "continue", "thread_id": "wrong-thread"},
    ],
)
def test_unsafe_invalid_or_cross_context_requests_never_reach_smtp(sending_api, changes):
    client, _, account, chat, _ = sending_api
    assert submit(client, account, intent(chat, **changes)).status_code in (400, 422)
    assert FakeTransport.calls == []


def test_gate_disabled_never_calls_smtp(sending_api):
    client, app, account, chat, _ = sending_api
    app.state.sending_enabled = False
    assert client.get("/api/session").json()["sending_enabled"] is False
    assert submit(client, account, intent(chat)).status_code == 403
    assert FakeTransport.calls == []


def test_different_reply_to_is_rejected_not_silently_ignored(sending_api):
    client, app, account, chat, inbox = sending_api
    inbox[0].headers["Reply-To"] = ["different@example.test"]
    sync_sent(client, account, inbox, [])
    target = find_message(detail(client, account, chat), inbox[0].message_id)
    assert (
        submit(client, account, intent(chat, mode="reply", reply_message_id=target["id"])).status_code == 400
    )
    assert FakeTransport.calls == []


def test_group_message_cannot_be_sent_from_personal_endpoint(sending_api):
    client, _, account, _, inbox = sending_api
    group = message("4", to=OWN + ", bob@example.test", mid="<group@example.test>")
    FakeProvider.snapshots = [snap(inbox + [group]), snap([], "sent")]
    client.post(f"/api/accounts/{account}/sync", json={})
    group_chat = next(
        c for c in client.get(f"/api/accounts/{account}/chats").json()["chats"] if c["kind"] == "group"
    )
    assert submit(client, account, intent(group_chat["id"])).status_code == 400
    assert not FakeTransport.calls


class SMTPPeer:
    fault = None
    instances = []
    reject_recipient = None
    data_reply = 250

    def __init__(self, host, port, timeout, context):
        assert (host, port, timeout) == ("smtp.yandex.com", 465, 20)
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        self.commands, self.closed = [], False
        self.instances.append(self)

    def hit(self, name):
        self.commands.append(name)
        if self.fault and self.fault[0] == name:
            raise self.fault[1]

    def set_debuglevel(self, value):
        assert value == 0

    def login(self, email, password):
        self.hit("login")

    def mail(self, sender):
        self.hit("mail")
        return 250, b"OK"

    def rcpt(self, recipient):
        self.hit("rcpt")
        return (550, b"private smtp response") if recipient == self.reject_recipient else (250, b"OK")

    def data(self, wire):
        self.hit("data")
        self.wire = wire
        return self.data_reply, b"private smtp response"

    def quit(self):
        self.hit("quit")

    def close(self):
        self.closed = True


@pytest.fixture
def smtp_peer(monkeypatch):
    SMTPPeer.fault, SMTPPeer.reject_recipient, SMTPPeer.data_reply = None, None, 250
    SMTPPeer.instances = []
    monkeypatch.setattr("backend.sending.smtplib.SMTP_SSL", SMTPPeer)
    return SMTPPeer


def test_transport_tls_to_cc_and_text_headers(smtp_peer):
    prepared = build_mail(OWN, ["alice@example.test"], ["copy@example.test"], "Тема", "Текст")
    YandexSMTPTransport(OWN, "synthetic").send(prepared)
    peer = smtp_peer.instances[0]
    assert peer.commands == ["login", "mail", "rcpt", "rcpt", "data", "quit"]
    assert peer.closed
    assert str(parsed(prepared)["Cc"]) == "copy@example.test"
    assert parsed(prepared).get_content().strip() == "Текст"
    assert prepared.wire.isascii()  # RFC2047 + quoted-printable, no SMTPUTF8 needed


@pytest.mark.parametrize(
    "phase,error,status,reason",
    [
        ("login", smtplib.SMTPAuthenticationError(535, b"private secret"), "failed", "smtp_auth_failed"),
        ("mail", TimeoutError("private secret"), "failed", "smtp_network_error"),
        ("data", TimeoutError("private secret"), "uncertain", "smtp_network_error"),
        ("data", smtplib.SMTPServerDisconnected("private secret"), "uncertain", "smtp_network_error"),
        ("data", smtplib.SMTPDataError(550, b"private secret"), "failed", "smtp_data_rejected"),
    ],
)
def test_transport_error_categories_and_resource_cleanup(smtp_peer, phase, error, status, reason, caplog):
    smtp_peer.fault = (phase, error)
    prepared = build_mail(OWN, ["alice@example.test"], [], "Subject", "Body")
    with pytest.raises(SendError) as failure:
        YandexSMTPTransport(OWN, "synthetic-password").send(prepared)
    assert failure.value.status == status and failure.value.reason == reason
    assert "private secret" not in str(failure.value)
    assert smtp_peer.instances[-1].closed and len(smtp_peer.instances) == 1
    assert "synthetic-password" not in caplog.text and "private secret" not in caplog.text


def test_recipient_failure_aborts_before_data_even_if_other_rcpt_accepted(smtp_peer):
    smtp_peer.reject_recipient = "copy@example.test"
    prepared = build_mail(OWN, ["alice@example.test"], ["copy@example.test"], "Subject", "Body")
    with pytest.raises(SendError, match="получателя"):
        YandexSMTPTransport(OWN, "synthetic").send(prepared)
    assert "data" not in smtp_peer.instances[0].commands


def test_quit_failure_does_not_turn_confirmed_acceptance_into_retry(smtp_peer):
    smtp_peer.fault = ("quit", smtplib.SMTPServerDisconnected("private"))
    YandexSMTPTransport(OWN, "synthetic").send(build_mail(OWN, ["alice@example.test"], [], "Subject", "Body"))
    assert smtp_peer.instances[0].closed


@pytest.mark.parametrize(
    "recipient",
    [
        "a@example.test\r\nBcc: b@example.test",
        "a@example.test,b@example.test",
        "Name <a@example.test>",
        "undisclosed-recipients:;",
        "bad",
        "a@example.test\x00",
    ],
)
def test_recipient_validation_rejects_header_or_list_injection(recipient):
    with pytest.raises(SendError):
        build_mail(OWN, [recipient], [], "Subject", "Body")


def test_new_topic_with_existing_subject_still_starts_independent_thread(sending_api):
    client, _, account, chat, source = sending_api
    result = submit(client, account, intent(chat, subject=source[0].subject)).json()
    mail = parsed(FakeTransport.calls[0])
    assert mail["In-Reply-To"] is None and mail["References"] is None
    details = detail(client, account, chat)
    assert find_message(details, result["send"]["message_id"])["thread_id"] not in {
        find_message(details, source[0].message_id)["thread_id"],
        find_message(details, source[1].message_id)["thread_id"],
    }


def test_ambiguous_in_reply_to_fallback_is_not_sent(sending_api):
    client, _, account, chat, _ = sending_api
    a = message("11", mid="<collision@example.test>", body="A")
    b = message("12", mid=a.message_id, body="B")
    reply = message("13", mid="<reply@example.test>", reply=a.message_id)
    sync_sent(client, account, [a, b, reply], [])
    target = find_message(detail(client, account, chat), reply.message_id)
    result = submit(client, account, intent(chat, mode="reply", reply_message_id=target["id"]))
    assert result.status_code == 400
    assert not FakeTransport.calls


def test_existing_long_subject_is_preserved_on_reply(sending_api):
    client, _, account, chat, _ = sending_api
    source = message("11", mid="<long@example.test>", subject="Длинная тема " * 30)
    sync_sent(client, account, [source], [])
    target = find_message(detail(client, account, chat), source.message_id)
    assert (
        submit(client, account, intent(chat, mode="reply", reply_message_id=target["id"])).status_code == 202
    )
    assert str(parsed(FakeTransport.calls[0])["Subject"]) == source.subject


def test_db_finalize_failure_after_smtp_does_not_allow_replay(sending_api, monkeypatch):
    import sqlite3

    client, app, account, chat, _ = sending_api

    def fail(*args):
        raise sqlite3.OperationalError("private body must not escape")

    monkeypatch.setattr(app.state.send_service.outbox, "finish", fail)
    payload = intent(chat)
    response = submit(client, account, payload)
    assert response.status_code == 503 and "private body" not in response.text
    assert (
        client.get(f"/api/accounts/{account}/sends/{payload['request_id']}").json()["send"]["status"]
        == "in_flight"
    )
    assert submit(client, account, payload).json()["send"]["status"] == "in_flight"
    assert len(FakeTransport.calls) == 1


def test_transport_certificate_failure_is_not_retried(monkeypatch):
    calls = []

    def reject(*args, **kwargs):
        calls.append(1)
        raise ssl.SSLCertVerificationError("private details")

    monkeypatch.setattr("backend.sending.smtplib.SMTP_SSL", reject)
    with pytest.raises(SendError) as failure:
        YandexSMTPTransport(OWN, "synthetic-password").send(
            build_mail(OWN, ["a@example.test"], [], "Subject", "Body")
        )
    assert failure.value.status == "failed" and failure.value.reason == "smtp_tls_failed"
    assert calls == [1] and "private" not in str(failure.value)


def test_preflight_rejection_is_durable_terminal_not_an_unrecoverable_404(sending_api):
    client, _, account, chat, _ = sending_api
    payload = intent(chat, mode="reply", reply_message_id="missing-target")
    response = submit(client, account, payload)
    assert response.status_code == 400 and response.json()["send"]["status"] == "failed"
    assert response.json()["send"]["message_id"] is None
    assert (
        client.get(f"/api/accounts/{account}/sends/{payload['request_id']}").json()["send"]["status"]
        == "failed"
    )
    assert submit(client, account, payload).json()["send"]["status"] == "failed"
    assert not FakeTransport.calls
    # A new explicit corrected intent can proceed after terminal rejection.
    assert submit(client, account, intent(chat)).status_code == 202
    assert len(FakeTransport.calls) == 1


@pytest.mark.parametrize(
    "header",
    [
        "Message-ID: <same@example.test>\r\nMessage-ID: <other@example.test>",
        "Message-ID: garbage <same@example.test>",
        "Message-ID: <one@@example.test>",
        "Message-ID: <same@example.test> <other@example.test>",
    ],
)
def test_reply_rejects_malformed_or_duplicate_original_id(header):
    raw = (f"From: alice@example.test\r\nTo: {OWN}\r\nSubject: Parent\r\n{header}\r\n\r\nBody").encode()
    target = normalize(raw, OWN, "INBOX", "1", "1", [], "inbox").dump()
    with pytest.raises(SendError):
        build_mail(OWN, ["alice@example.test"], [], "Parent", "Reply", target=target)


@pytest.mark.parametrize("mid", [None, "invalid", "<broken@@example.test>"])
def test_missing_or_invalid_parent_never_generates_fictional_reference(mid):
    with pytest.raises(SendError):
        build_mail(OWN, ["alice@example.test"], [], "Parent", "Reply", target={"message_id": mid})


def test_reply_references_with_valid_parent_and_irt_fallback():
    parent = {
        "message_id": "<parent@example.test>",
        "references": ["<root@example.test>"],
        "in_reply_to": "<different@example.test>",
    }
    wire = parsed(build_mail(OWN, ["alice@example.test"], [], "Unchanged", "Reply", target=parent))
    assert str(wire["In-Reply-To"]) == parent["message_id"]
    assert str(wire["References"]) == "<root@example.test> <parent@example.test>"
    parent["references"] = []
    wire = parsed(build_mail(OWN, ["alice@example.test"], [], "Unchanged", "Reply", target=parent))
    assert str(wire["References"]) == "<different@example.test> <parent@example.test>"


def test_multiple_parent_in_reply_to_is_not_arbitrarily_reduced():
    raw = (
        f"From: alice@example.test\r\nTo: {OWN}\r\nMessage-ID: <parent@example.test>\r\n"
        "In-Reply-To: <root-a@example.test> <root-b@example.test>\r\n\r\nBody"
    ).encode()
    parent = normalize(raw, OWN, "INBOX", "1", "1", [], "inbox").dump()
    with pytest.raises(SendError):
        build_mail(OWN, ["alice@example.test"], [], "Parent", "Reply", target=parent)


@pytest.mark.parametrize("mode", ["reply", "continue"])
def test_invalid_parent_api_stops_before_transport(sending_api, mode):
    client, app, account, chat, _ = sending_api
    bad = message("20", mid="<broken@@example.test>")
    sync_sent(client, account, [bad], [])
    target = detail(client, account, chat)["messages"][0]
    before = app.state.store.db.execute("SELECT count(*) FROM outgoing").fetchone()[0]
    result = submit(
        client,
        account,
        intent(
            chat,
            mode=mode,
            thread_id=target["thread_id"],
            **({"reply_message_id": target["id"]} if mode == "reply" else {}),
        ),
    )
    assert result.status_code == 400 and not FakeTransport.calls
    # A rejected-intent tombstone is expected and prevents replay; no wire is
    # constructed and no previously accepted record is modified.
    assert app.state.store.db.execute("SELECT count(*) FROM outgoing").fetchone()[0] == before + 1
    row = app.state.store.db.execute("SELECT status,wire FROM outgoing").fetchone()
    assert tuple(row) == ("failed", b"")


def test_offline_header_comparison_outputs_no_private_values(tmp_path, capsys, monkeypatch):
    import json
    from scripts.check_reply_headers import main

    parent = tmp_path / "parent.eml"
    received = tmp_path / "received.eml"
    parent.write_bytes(b"Message-ID: <PRIVATE@example.test>\r\nSubject: SECRET\r\n\r\nPRIVATE BODY")
    received.write_bytes(
        b"Message-ID: <other@example.test>\r\nIn-Reply-To: <PRIVATE@example.test>\r\n"
        b"References: <PRIVATE@example.test>\r\nSubject: SECRET\r\n\r\nPRIVATE BODY"
    )
    monkeypatch.setattr(
        "sys.argv", ["check_reply_headers.py", str(parent), str(received), "--sent", str(received)]
    )
    assert main() == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["reply_targets_selected_parent"] and report["references_follow_parent_history"]
    assert all(value is True for key, value in report.items() if key.startswith("sent_received_equal_"))
    assert not any(private in output for private in ("PRIVATE", "SECRET", "@example.test", str(tmp_path)))


def test_long_parent_identifiers_are_never_rfc2047_encoded_in_thread_headers():
    mid = "<" + "parent" * 22 + "@example.test>"
    refs = ["<" + "root" * 24 + str(i) + "@example.test>" for i in range(20)]
    prepared = build_mail(
        OWN, ["alice@example.test"], [], "Тема", "Ответ", target={"message_id": mid, "references": refs}
    )
    mail = parsed(prepared)
    raw = {key.lower(): value for key, value in mail.raw_items()}
    assert "=?" not in raw["in-reply-to"] and "=?" not in raw["references"]
    assert str(mail["In-Reply-To"]).strip() == mid
    from backend.normalize import ids

    assert ids(str(mail["References"])) == refs + [mid]
    assert max(map(len, prepared.wire.split(b"\r\n"))) <= 998


def test_overlong_parent_identifier_is_rejected_instead_of_encoded():
    with pytest.raises(SendError):
        build_mail(
            OWN,
            ["alice@example.test"],
            [],
            "Subject",
            "Body",
            target={"message_id": "<" + "a" * 990 + "@example.test>"},
        )


def test_offline_comparison_detects_encoded_words_even_if_python_decodes_them():
    from scripts.check_reply_headers import compare

    parent = BytesParser(policy=policy.default).parsebytes(b"Message-ID: <parent@example.test>\r\n\r\n")
    child = BytesParser(policy=policy.default).parsebytes(
        b"In-Reply-To: =?utf-8?q?=3Cparent=40example=2Etest=3E?=\r\n\r\n"
    )
    assert compare(parent, child)["received_thread_headers_contain_encoded_words"]
