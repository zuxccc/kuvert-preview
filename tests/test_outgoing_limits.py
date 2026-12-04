"""Shared outgoing MIME / envelope contract, never a real connection."""

from email import policy
from email.parser import BytesParser
from dataclasses import replace
import pytest
from backend.sending import MAX_OUTGOING_MIME, SMTPTransport, SendError, build_mail, check_mime_size


class SMTP:
    def __init__(self, *args, **kwargs):
        self.rcpts, self.data_calls = [], []
        assert kwargs["context"].check_hostname

    def set_debuglevel(self, level):
        assert level == 0

    def login(self, *args):
        pass

    def mail(self, sender):
        return 250, b"ok"

    def rcpt(self, address):
        self.rcpts.append(address)
        return (550, b"no") if address.startswith("bad@") else (250, b"ok")

    def data(self, wire):
        self.data_calls.append(wire)
        return 250, b"ok"

    def quit(self):
        pass

    def close(self):
        pass


def sized_mime(size):
    header = (
        build_mail("me@example.test", ["one@example.test"], [], "", "body").wire.split(b"\r\n\r\n", 1)[0]
        + b"\r\n\r\n"
    )
    remaining = size - len(header)
    # Valid encoded MIME with bounded SMTP line lengths; bypass text editor budget
    # only to exercise the lower transport's exact wire-byte limit.
    return header + b"a\r\n" * (remaining // 3) + b"x" * (remaining % 3)


def transport():
    clients = []

    def factory(*args, **kwargs):
        client = SMTP(*args, **kwargs)
        clients.append(client)
        return client

    return SMTPTransport("me@example.test", "synthetic", connection_factory=factory), clients


@pytest.mark.parametrize("size", [MAX_OUTGOING_MIME - 1, MAX_OUTGOING_MIME])
def test_full_encoded_mime_boundary_accepted(size):
    core, clients = transport()
    prepared = replace(
        build_mail("me@example.test", ["one@example.test"], [], "", "body"), wire=sized_mime(size)
    )
    core.send(prepared)
    assert clients[0].data_calls == [prepared.wire]


def test_over_limit_rejected_before_any_connection_or_data():
    core, clients = transport()
    prepared = replace(
        build_mail("me@example.test", ["one@example.test"], [], "", "body"),
        wire=sized_mime(MAX_OUTGOING_MIME + 1),
    )
    with pytest.raises(SendError) as failure:
        core.send(prepared)
    assert failure.value.reason == "outgoing_mime_too_large"
    assert failure.value.status == "failed" and not clients


def test_restricted_qa_can_be_stricter_without_changing_global_limit():
    with pytest.raises(SendError):
        check_mime_size(b"x" * (1024 * 1024 + 1), 1024 * 1024)
    check_mime_size(b"x" * (1024 * 1024 + 1))
    with pytest.raises(SendError):
        check_mime_size(b"x" * (MAX_OUTGOING_MIME + 1), MAX_OUTGOING_MIME * 2)


def test_to_cc_bcc_dedup_envelope_and_no_bcc_wire():
    mail = build_mail(
        "me@example.test",
        ["one@EXAMPLE.test", "two@example.test"],
        ["one@example.test", "three@example.test"],
        "topic",
        "body",
        bcc=["secret@example.test", "three@example.test"],
    )
    headers = BytesParser(policy=policy.default).parsebytes(mail.wire)
    assert headers["Bcc"] is None and b"secret@example.test" not in mail.wire
    assert mail.to == ["one@example.test", "two@example.test"]
    assert mail.cc == ["three@example.test"] and mail.bcc == ["secret@example.test"]
    core, clients = transport()
    core.send(mail)
    assert clients[0].rcpts == mail.to + mail.cc + mail.bcc


def test_partial_rcpt_refusal_aborts_all_before_data_no_partial_delivery():
    mail = build_mail(
        "me@example.test", ["one@example.test", "bad@example.test"], ["three@example.test"], "topic", "body"
    )
    core, clients = transport()
    with pytest.raises(SendError) as failure:
        core.send(mail)
    assert failure.value.reason == "smtp_recipient_rejected"
    assert failure.value.status == "failed"
    assert clients[0].data_calls == []


def test_multi_recipient_data_disconnect_remains_unknown_no_retry():
    core, clients = transport()

    def fail(wire):
        raise OSError("synthetic")

    class Unknown(SMTP):
        data = staticmethod(fail)

    core.connection_factory = lambda *args, **kwargs: clients.append(Unknown(*args, **kwargs)) or clients[-1]
    with pytest.raises(SendError) as failure:
        core.send(
            build_mail("me@example.test", ["one@example.test", "two@example.test"], [], "topic", "body")
        )
    assert failure.value.status == "uncertain" and len(clients) == 1


def test_personal_web_uses_global_limit_and_sent_not_restricted_allowlist():
    from backend.mail_access.real_send import RealMailTransports
    from backend.normalize import normalize
    from test_real_mail_send import WireEgress

    egress = WireEgress()
    transport = RealMailTransports(
        network_authorized=True,
        approved_mailboxes=["owner@example.test"],
        send_authorized=True,
        personal_delivery=True,
        approved_senders=["owner@example.test"],
        approved_providers=["yandex"],
        egress=egress,
    )
    # Existing100000-char text budget stays; quoted-printable emoji wire exceeds1 MiB.
    mail = build_mail("owner@example.test", ["unlisted@example.test"], [], "large", "🙂" * 100000)
    assert 1024 * 1024 < len(mail.wire) < MAX_OUTGOING_MIME
    sender = transport.sender(
        "owner@example.test",
        "synthetic",
        owner="owner",
        account_id="account",
        provider="yandex",
        checkpoint=lambda: None,
    )
    sender.send(mail)
    local = normalize(mail.wire, "owner@example.test", "Sent", "1", "1", [], "sent").dump()
    sent = transport.sent(
        "owner@example.test",
        "synthetic",
        owner="owner",
        account_id="account",
        provider="yandex",
        checkpoint=lambda: None,
        allow_append=True,
    )
    evidence = sent.process(local, mail.wire, lambda: True)
    assert evidence.state == "persisted"
    assert egress.wires == [mail.wire] and egress.appends == [mail.wire]
    # Until N3-R1 durably persists the envelope, Web must reject unrepresented Bcc.
    with pytest.raises(SendError) as failure:
        sender.send(replace(mail, bcc=["hidden@example.test"]))
    assert failure.value.reason == "qa_recipient_forbidden" and len(egress.wires) == 1


def test_large_existing_sent_candidate_never_authorizes_duplicate_append():
    from backend.mail_access.real_send import RealMailTransports
    from backend.normalize import normalize
    from backend.sent_adapter import PersistenceError
    from test_real_mail_send import WireEgress

    class LargeCandidate(WireEgress):
        def client(self, profile, checkpoint, *, allow_append=False):
            base = super().client(profile, checkpoint, allow_append=allow_append)

            class IMAP(base):
                def uid(self, command, *args):
                    if command == "search":
                        return "OK", [b"42"]
                    if command == "fetch" and "RFC822.SIZE" in args[-1]:
                        return "OK", [b"42 (UID 42 RFC822.SIZE 15728640)"]
                    raise AssertionError("Oversized candidate must not be fetched or ignored")

            return IMAP

    egress = LargeCandidate()
    transport = RealMailTransports(
        network_authorized=True,
        approved_mailboxes=["owner@example.test"],
        send_authorized=True,
        personal_delivery=True,
        approved_senders=["owner@example.test"],
        approved_providers=["yandex"],
        egress=egress,
    )
    mail = build_mail("owner@example.test", ["unlisted@example.test"], [], "large", "body")
    local = normalize(mail.wire, "owner@example.test", "Sent", "1", "1", [], "sent").dump()
    sent = transport.sent(
        "owner@example.test",
        "synthetic",
        owner="owner",
        account_id="account",
        provider="yandex",
        checkpoint=lambda: None,
        allow_append=True,
    )
    with pytest.raises(PersistenceError) as failure:
        sent.process(local, mail.wire, lambda: True)
    assert failure.value.reason == "sent_fetch_failed"
    assert egress.appends == []
