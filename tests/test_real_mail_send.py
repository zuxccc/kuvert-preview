"""N2-C2: real M1 SMTP/Sent engines with protocol doubles. No provider network."""

import asyncio
import httpx
import json
import socket
import ssl
import threading
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient
from cryptography.fernet import Fernet
from backend.auth.control import ControlStore
from backend.auth.oidc import AuthFailure, WebConfig
from backend.mail_access.runtime import MailRuntime
from backend.mail_access.real_send import RealMailTransports, SendEgress
from backend.sending import build_mail, SendError
from backend.web_app import create_web_app
from test_mail_isolation import Actor, draft
from test_real_mail_read import FixtureEgress, RawSocket, TLS
from test_web_identity import FakeOIDC, ORIGIN, claims


class WireEgress(FixtureEgress):
    def __init__(self):
        super().__init__()
        self.wires = []
        self.appends = []
        self.smtp_mode = "accepted"
        self.append_mode = "accepted"
        self.before_data = None
        self.during_data = None
        self.before_append = None
        self.during_append = None
        self.entered = None
        self.release = None

    def smtp_client(self, checkpoint):
        owner = self

        class SMTP:
            def __init__(self, host, port, timeout, context):
                assert host in {"smtp.yandex.com", "smtp.mail.ru"} and port == 465 and context.check_hostname
                checkpoint()

            def set_debuglevel(self, value):
                assert value == 0

            def login(self, *args):
                checkpoint()

            def mail(self, sender):
                checkpoint()
                return 250, b""

            def rcpt(self, recipient):
                checkpoint()
                return 250, b""

            def data(self, wire):
                if owner.before_data:
                    owner.before_data()
                checkpoint()
                if owner.smtp_mode == "failed":
                    return 550, b""
                owner.wires.append(wire)
                if owner.entered:
                    owner.entered.set()
                    assert owner.release.wait(5)
                if owner.during_data:
                    owner.during_data()
                if owner.smtp_mode == "uncertain":
                    raise OSError("PRIVATE-MARKER")
                return 250, b""

            def quit(self):
                pass

            def close(self):
                pass

        return SMTP

    def client(self, profile, checkpoint, *, allow_append=False):
        owner = self
        base = super().client(profile, checkpoint)

        class IMAP(base):
            def uid(self, command, *args):
                if command == "search" and args[-1] != "ALL":
                    checkpoint()
                    return "OK", [b""]
                return super().uid(command, *args)

            def append(self, folder, flags, date, wire):
                assert allow_append and folder == '"Sent"'
                if owner.before_append:
                    owner.before_append()
                checkpoint()
                if owner.append_mode == "failed":
                    return "NO", []
                owner.appends.append(wire)
                if owner.during_append:
                    owner.during_append()
                if owner.append_mode == "uncertain":
                    raise OSError("PRIVATE-APPEND-MARKER")
                return "OK", []

            def response(self, name):
                return (name, [b"1 42"]) if name == "APPENDUID" else super().response(name)

        return IMAP


@pytest.fixture
def send_env(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("Provider DNS forbidden"))
    e = WireEgress()
    transport = RealMailTransports(
        network_authorized=True,
        approved_mailboxes=["owner@example.test"],
        send_authorized=True,
        approved_senders=["owner@example.test"],
        approved_recipients=["person@example.test"],
        approved_providers=["yandex", "mailru"],
        egress=e,
    )
    c = ControlStore(tmp_path / "control.sqlite3", Fernet.generate_key())
    r = MailRuntime(c, tmp_path / "workspaces", transports=transport)
    # No automatic background network; explicit requests test the original pipeline.
    r.start = lambda: None
    with TestClient(
        create_web_app(
            WebConfig(ORIGIN, claims()["iss"], "web", "synthetic-only"), c, FakeOIDC(), mail_runtime=r
        ),
        base_url=ORIGIN,
    ) as web:
        a, b = Actor(c, web, "a"), Actor(c, web, "b")
        yield c, r, e, a, b
    c.close()


def account(actor, provider="yandex"):
    response = actor.call(
        "POST",
        "/mail/accounts",
        dict(
            email="owner@example.test", provider=provider, password="synthetic-only", server_read_consent=True
        ),
    )
    assert response.status_code == 201
    return response.json()["id"]


def send(actor, aid, did, rid):
    return actor.call(
        "POST", f"/mail/accounts/{aid}/drafts/{did}/send", dict(request_id=rid, source_revision=1)
    )


@pytest.mark.parametrize("provider", ["yandex", "mailru"])
@pytest.mark.parametrize("outcome", ["accepted", "failed", "uncertain"])
def test_original_smtp_intent_and_failure_source_recovery(send_env, provider, outcome):
    c, r, e, a, b = send_env
    aid = account(a, provider)
    a.grant(aid, "interactive_read")
    did = draft(a, aid)
    rid = str(uuid4())
    assert send(a, aid, did, rid).status_code == 403 and not e.wires
    a.grant(aid, "mail_send")
    e.smtp_mode = outcome
    result = send(a, aid, did, rid)
    assert result.status_code in {202, 409, 502}
    row = r.open(r.policy.workspace(a.p)).app.state.send_service.outbox.get(aid, rid)
    assert row["status"] == outcome
    original = bytes(row["wire"])
    again = send(a, aid, did, rid)
    assert again.status_code in {202, 409, 502}
    assert (
        bytes(r.open(r.policy.workspace(a.p)).app.state.send_service.outbox.get(aid, rid)["wire"]) == original
    )
    assert len(e.wires) == (0 if outcome == "failed" else 1)
    saved = a.call("GET", f"/mail/accounts/{aid}/drafts/{did}").json()
    assert saved["content"]["body"] == "Private synthetic text"
    if outcome == "failed":
        e.smtp_mode = "accepted"
        retry = str(uuid4())
        assert (
            a.call(
                "POST",
                f"/mail/accounts/{aid}/drafts/{did}/send",
                dict(request_id=retry, source_revision=1, retry_of_request_id=rid),
            ).status_code
            == 202
        )
        assert len(e.wires) == 1
    if outcome == "uncertain":
        assert send(a, aid, did, str(uuid4())).status_code == 409 and len(e.wires) == 1
    assert b.call("GET", f"/mail/accounts/{aid}/sends/{rid}").status_code == 404


@pytest.mark.parametrize("append", ["accepted", "failed", "uncertain"])
def test_sent_original_mime_independent_of_smtp_and_no_reappend(send_env, append):
    c, r, e, a, b = send_env
    aid = account(a)
    a.grant(aid, "interactive_read")
    a.grant(aid, "mail_send")
    did = draft(a, aid)
    rid = str(uuid4())
    assert send(a, aid, did, rid).json()["send"]["status"] == "accepted"
    path = f"/mail/accounts/{aid}/sends/{rid}/sent"
    assert a.call("POST", path, {"action": "persist"}).status_code == 403 and not e.appends
    a.grant(aid, "sent_persistence")
    e.append_mode = append
    assert a.call("POST", path, {"action": "persist"}).status_code == 200
    slot = r.open(r.policy.workspace(a.p))
    row = slot.app.state.send_service.outbox.get(aid, rid)
    assert row["status"] == "accepted"
    state = slot.app.state.send_service.outbox.sent_state.get(aid, rid)
    assert state["state"] == {"accepted": "persisted", "failed": "failed", "uncertain": "uncertain"}[append]
    assert len(e.wires) == 1
    if e.appends:
        assert e.appends[0] == e.wires[0] == bytes(row["wire"])
    a.call("POST", path, {"action": "persist"})
    assert len(e.wires) == 1 and len(e.appends) < 2


@pytest.mark.parametrize("phase", ["before", "during"])
def test_revoke_during_smtp_preserves_factual_outcome(send_env, phase):
    c, r, e, a, b = send_env
    aid = account(a)
    a.grant(aid, "interactive_read")
    a.grant(aid, "mail_send")
    did = draft(a, aid)
    rid = str(uuid4())

    def revoke():
        with c.lock, c.db:
            c.db.execute(
                "UPDATE mail_permissions SET enabled=0,epoch=epoch+1 WHERE account_id=? AND purpose='mail_send'",
                (aid,),
            )

    if phase == "before":
        e.before_data = revoke
    else:
        e.during_data = revoke
    result = send(a, aid, did, rid)
    assert result.status_code == 403
    row = r.open(r.policy.workspace(a.p)).app.state.send_service.outbox.get(aid, rid)
    assert row["status"] == ("failed" if phase == "before" else "accepted")
    assert len(e.wires) == (phase == "during")


def test_same_mailbox_same_uuid_separate_owners_foreign_and_expired_denied(send_env):
    c, r, e, a, b = send_env
    aa, bb = account(a), account(b)
    rid = str(uuid4())
    assert aa != bb
    for actor, aid in [(a, aa), (b, bb)]:
        actor.grant(aid, "interactive_read")
        actor.grant(aid, "mail_send")
        did = draft(actor, aid, actor.p.user_id)
        foreign = b if actor is a else a
        assert send(foreign, aid, did, rid).status_code == 404
        assert send(actor, aid, did, rid).status_code == 202
    assert len(e.wires) == 2 and e.wires[0] != e.wires[1]
    c.revoke(a.p.session_id)
    assert a.call("GET", f"/mail/accounts/{aa}/sends/{rid}").status_code == 401


def test_explicit_send_feature_and_recipient_guards(send_env):
    c, r, e, a, b = send_env
    aid = account(a)
    a.grant(aid, "interactive_read")
    a.grant(aid, "mail_send")
    r.transports.send_authorized = False
    assert send(a, aid, draft(a, aid), str(uuid4())).status_code == 403 and not e.wires
    r.transports.send_authorized = True
    r.transports.recipients = frozenset({"different@example.test"})
    rid = str(uuid4())
    send(a, aid, draft(a, aid), rid)
    assert (
        r.open(r.policy.workspace(a.p)).app.state.send_service.outbox.get(aid, rid)["status"] == "failed"
        and not e.wires
    )
    for tail in ["jobs/sync"]:
        assert a.call("POST", f"/mail/accounts/{aid}/{tail}", {}).status_code == 403


def test_smtp_pinning_and_tls_allowlist():
    calls = []
    raw = RawSocket()

    def resolver(*args, **kwargs):
        calls.append(1)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 465))]

    e = SendEgress(resolver=resolver, socket_factory=lambda *args: raw)
    context = TLS()
    e.socket("smtp.yandex.com", 465, context, lambda: None)
    assert len(calls) == 1 and raw.destination == ("8.8.8.8", 465)
    with pytest.raises(AuthFailure):
        e.socket("smtp.evil.test", 465, context, lambda: None)
    context.check_hostname = False
    with pytest.raises(AuthFailure):
        e.socket("smtp.mail.ru", 465, context, lambda: None)


def test_smtp_data_lease_failure_is_confirmed_before_submission():
    def denied():
        raise SendError("denied", "permission_revoked", "failed")

    factory = SendEgress().smtp_client(denied)
    client = factory.__new__(factory)
    with pytest.raises(SendError) as exc:
        client.data(b"synthetic")
    assert exc.value.status == "failed"


def test_sync_is_nonblocking_and_other_profile_requests_remain_responsive(send_env):
    c, r, e, a, b = send_env
    aid = account(a)
    a.grant(aid, "interactive_read")
    entered = threading.Event()
    release = threading.Event()
    e.on_fetch = lambda: (entered.set(), release.wait(5))
    lease = r.policy.lease(a.p, aid, ["interactive_read"])

    async def exercise():
        task = asyncio.create_task(r.dispatch(lease, "POST", "sync", body=b'{"limit":50}'))
        assert await asyncio.to_thread(entered.wait, 3)
        # An async heartbeat must run while synchronous IMAP is blocked in a worker.
        await asyncio.wait_for(asyncio.sleep(0.01), 0.5)
        assert r.listing(b.p) == []
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=b.web.app), base_url=ORIGIN) as client:
            response = await asyncio.wait_for(
                client.get(
                    "/mail/accounts", headers={"Cookie": "__Host-em_session=" + b.raw, "Origin": ORIGIN}
                ),
                0.5,
            )
            assert response.status_code == 200 and response.json() == {"accounts": []}
        slot = r.open(lease.workspace_id)
        slot.app.state.sent_service.scope = (aid, "unchanged-sentinel")
        cached_status, _ = await asyncio.wait_for(r.dispatch(lease, "GET", "chats"), 0.5)
        assert cached_status == 200
        assert slot.app.state.sent_service.scope == (aid, "unchanged-sentinel")
        release.set()
        status, _ = await task
        assert status == 200

    asyncio.run(exercise())


def test_timing_header_is_numeric_and_has_no_mail_content(send_env, caplog):
    c, r, e, a, b = send_env
    aid = account(a)
    a.grant(aid, "interactive_read")
    result = a.call("POST", f"/mail/accounts/{aid}/sync", {"limit": 50})
    assert result.status_code == 200
    value = result.headers["server-timing"]
    for phase in ["auth;dur=", "policy;dur=", "fetch;dur=", "mime;dur=", "sqlite;dur="]:
        assert phase in value
    assert (
        "owner@" not in value + caplog.text
        and "Private" not in value + caplog.text
        and "synthetic-only" not in value + caplog.text
    )


@pytest.mark.parametrize("outcome", ["accepted", "uncertain", "bad_certificate", "revoked_before_body"])
def test_actual_stdlib_smtp_over_local_verified_tls(tmp_path, outcome):
    """Actual socket/TLS/SMTP framing, but connect is mapped only to owned loopback server."""
    from datetime import datetime, timedelta, timezone
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from backend.sending import SMTPTransport

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "smtp.yandex.com")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc) - timedelta(minutes=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("wrong.example.test" if outcome == "bad_certificate" else "smtp.yandex.com")]
            ),
            False,
        )
        .sign(key, hashes.SHA256())
    )
    certfile = tmp_path / "test-cert.pem"
    keyfile = tmp_path / "test-key.pem"
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile, keyfile)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(4)
    target = listener.getsockname()
    received = []
    errors = []
    admission = [True]

    def server():
        try:
            raw, _ = listener.accept()
            try:
                stream = ctx.wrap_socket(raw, server_side=True)
            except ssl.SSLError:
                raw.close()
                return
            with stream, stream.makefile("rb") as file:
                stream.sendall(b"220 localhost synthetic\r\n")
                while True:
                    line = file.readline(8192)
                    if not line:
                        break
                    command = line.split(b" ", 1)[0].strip().upper()
                    if command == b"EHLO":
                        stream.sendall(b"250-localhost\r\n250 AUTH PLAIN\r\n")
                    elif command == b"AUTH":
                        stream.sendall(b"235 authenticated\r\n")
                    elif command in {b"MAIL", b"RCPT"}:
                        stream.sendall(b"250 ok\r\n")
                    elif command == b"DATA":
                        if outcome == "revoked_before_body":
                            admission[0] = False
                        stream.sendall(b"354 continue\r\n")
                        wire = bytearray()
                        while True:
                            part = file.readline(1024 * 1024)
                            if part == b".\r\n":
                                break
                            if not part and outcome == "revoked_before_body":
                                return
                            assert part
                            wire.extend(part)
                        received.append(bytes(wire))
                        if outcome == "uncertain":
                            return
                        stream.sendall(b"250 accepted\r\n")
                    elif command == b"QUIT":
                        stream.sendall(b"221 bye\r\n")
                        return
                    else:
                        raise AssertionError("Unexpected SMTP command")
        except BaseException as exc:
            errors.append(type(exc).__name__)
        finally:
            listener.close()

    thread = threading.Thread(target=server)
    thread.start()

    class LoopbackTestSocket(socket.socket):
        def connect(self, address):
            assert address == ("8.8.8.8", 465)
            return super().connect(target)

    egress = SendEgress(
        resolver=lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 465))
        ],
        socket_factory=LoopbackTestSocket,
    )

    def checkpoint():
        if not admission[0]:
            raise SendError("denied", "permission_revoked", "failed")

    pinned = egress.smtp_client(checkpoint)

    def factory(*args, **kwargs):
        kwargs["context"] = ssl.create_default_context(cafile=str(certfile))
        return pinned(*args, **kwargs)

    transport = SMTPTransport("owner@example.test", "synthetic-only", connection_factory=factory)
    prepared = build_mail(
        "owner@example.test", ["person@example.test"], [], "", "Synthetic text", send_id=str(uuid4())
    )
    try:
        if outcome == "accepted":
            transport.send(prepared)
        else:
            with pytest.raises(SendError) as exc:
                transport.send(prepared)
            assert exc.value.status == ("uncertain" if outcome == "uncertain" else "failed")
        assert received == ([] if outcome in {"bad_certificate", "revoked_before_body"} else [prepared.wire])
    finally:
        thread.join(5)
        listener.close()
    assert not thread.is_alive() and not errors


@pytest.mark.parametrize("phase", ["before", "during"])
def test_sent_revoke_never_repeats_smtp_or_changes_accepted(send_env, phase):
    c, r, e, a, b = send_env
    aid = account(a)
    for purpose in ["interactive_read", "mail_send", "sent_persistence"]:
        a.grant(aid, purpose)
    rid = str(uuid4())
    assert send(a, aid, draft(a, aid), rid).json()["send"]["status"] == "accepted"

    def revoke():
        with c.lock, c.db:
            c.db.execute(
                "UPDATE mail_permissions SET enabled=0,epoch=epoch+1 WHERE account_id=? AND purpose='sent_persistence'",
                (aid,),
            )

    if phase == "before":
        e.before_append = revoke
    else:
        e.during_append = revoke
    result = a.call("POST", f"/mail/accounts/{aid}/sends/{rid}/sent", {"action": "persist"})
    assert result.status_code == 403
    slot = r.open(r.policy.workspace(a.p))
    row = slot.app.state.send_service.outbox.get(aid, rid)
    assert row["status"] == "accepted" and len(e.wires) == 1
    state = slot.app.state.send_service.outbox.sent_state.get(aid, rid)
    assert state["state"] == ("uncertain" if phase == "before" else "persisted")
    assert len(e.appends) == (phase == "during")


def test_unknown_real_transport_restart_preserves_source_uuid_and_wire(send_env):
    c, r, e, a, b = send_env
    aid = account(a)
    a.grant(aid, "interactive_read")
    a.grant(aid, "mail_send")
    did = draft(a, aid)
    rid = str(uuid4())
    e.smtp_mode = "uncertain"
    send(a, aid, did, rid)
    workspace = r.policy.workspace(a.p)
    row = r.open(workspace).app.state.send_service.outbox.get(aid, rid)
    wire = bytes(row["wire"])
    r.close()
    again = MailRuntime(c, r.root, transports=r.transports)
    try:
        slot = again.open(workspace)
        assert bytes(slot.app.state.send_service.outbox.get(aid, rid)["wire"]) == wire
        assert slot.app.state.drafts.get(aid, did)["active_request"] == rid
        lease = again.policy.lease(a.p, aid, ["interactive_read", "mail_send"])
        status, _ = asyncio.run(
            again.dispatch(
                lease,
                "POST",
                f"drafts/{did}/send",
                body=json.dumps({"request_id": rid, "source_revision": 1}).encode(),
            )
        )
        assert status == 202 and len(e.wires) == 1
        status, _ = asyncio.run(
            again.dispatch(
                lease,
                "POST",
                f"drafts/{did}/send",
                body=json.dumps({"request_id": str(uuid4()), "source_revision": 1}).encode(),
            )
        )
        assert status == 409 and len(e.wires) == 1
    finally:
        again.close()
        r.close = lambda: None


def test_session_revoke_after_data_does_not_erase_acceptance(send_env):
    c, r, e, a, b = send_env
    aid = account(a)
    a.grant(aid, "interactive_read")
    a.grant(aid, "mail_send")
    did = draft(a, aid)
    rid = str(uuid4())
    workspace = r.policy.workspace(a.p)
    e.during_data = lambda: c.revoke(a.p.session_id)
    assert send(a, aid, did, rid).status_code == 401
    assert r.open(workspace).app.state.send_service.outbox.get(aid, rid)["status"] == "accepted"
    assert len(e.wires) == 1


def test_smtp_rejects_private_mixed_dns_and_closes_tls_failure():
    from test_real_mail_read import answer

    raw = RawSocket()
    e = SendEgress(
        resolver=lambda *a, **k: answer("127.0.0.1", 465),
        socket_factory=lambda *a: pytest.fail("Private SMTP socket"),
    )
    with pytest.raises(AuthFailure):
        e.socket("smtp.mail.ru", 465, TLS(), lambda: None)

    class BadTLS(TLS):
        def wrap_socket(self, *args, **kwargs):
            raise ssl.SSLCertVerificationError("synthetic-only")

    e = SendEgress(resolver=lambda *a, **k: answer("8.8.8.8", 465), socket_factory=lambda *a: raw)
    with pytest.raises(ssl.SSLCertVerificationError):
        e.socket("smtp.mail.ru", 465, BadTLS(), lambda: None)
    assert raw.closed


def test_default_send_configuration_never_escalates_c1_read():
    t = RealMailTransports()
    assert t.read_only and not t.send_authorized
    for value in [
        dict(send_authorized=True),
        dict(send_authorized="true"),
        dict(send_authorized=True, network_authorized=True, approved_mailboxes=["owner@example.test"]),
    ]:
        with pytest.raises(ValueError):
            RealMailTransports(**value)


def test_recipient_allowlist_preserves_case_sensitive_localpart(send_env):
    c, r, e, a, b = send_env
    assert r.transports.delivery_address("Person@EXAMPLE.TEST") == "Person@example.test"
    assert r.transports.delivery_address("Person@example.test") not in r.transports.recipients
    sender = r.transports.sender(
        "owner@example.test",
        "synthetic-only",
        owner=a.p.user_id,
        account_id="synthetic",
        provider="yandex",
        checkpoint=lambda: None,
    )
    with pytest.raises(SendError):
        sender.send(build_mail("owner@example.test", ["Person@example.test"], [], "", "synthetic"))
    assert not e.wires


def test_real_protocol_debug_cannot_expose_credentials(capsys):
    from backend.mail_access.real_read import ImapEgress
    from backend.provider_config import YANDEX

    smtp = SendEgress().smtp_client(lambda: None)
    imap = ImapEgress().client(YANDEX, lambda: None)
    smtp.__new__(smtp)._print_debug("PRIVATE-AUTH-MARKER")
    imap.__new__(imap)._mesg("PRIVATE-LOGIN-MARKER")
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("outcome", ["accepted", "uncertain"])
def test_original_sent_worker_only_handles_enrolled_accepted_request(send_env, outcome):
    c, r, e, a, b = send_env
    aid = account(a)
    for purpose in ["interactive_read", "mail_send", "sent_persistence"]:
        a.grant(aid, purpose)
    rid = str(uuid4())
    assert send(a, aid, draft(a, aid), rid).json()["send"]["status"] == "accepted"

    async def online(lease):
        with r.policy.guard(lease):
            pass

    r.online_authorize = online
    e.append_mode = outcome
    r.run_jobs_once()
    r.run_jobs_once()
    assert len(e.wires) == 1 and len(e.appends) == 1
    row = r.open(r.policy.workspace(a.p)).app.state.send_service.outbox.sent_state.get(aid, rid)
    assert row["state"] == ("persisted" if outcome == "accepted" else "uncertain")


def test_stale_sent_grant_cannot_resume_background_append(send_env):
    c, r, e, a, b = send_env
    aid = account(a)
    for purpose in ["interactive_read", "mail_send", "sent_persistence"]:
        a.grant(aid, purpose)
    rid = str(uuid4())
    send(a, aid, draft(a, aid), rid)
    a.grant(aid, "sent_persistence", False)
    a.grant(aid, "sent_persistence", True)

    async def online(lease):
        pass

    r.online_authorize = online
    r.run_jobs_once()
    assert not e.appends and len(e.wires) == 1
    assert a.call("POST", f"/mail/accounts/{aid}/sends/{rid}/sent", {"action": "persist"}).status_code == 200
    assert len(e.appends) == 1 and len(e.wires) == 1


def test_http_cancellation_keeps_workspace_owned_until_smtp_finishes(send_env):
    c, r, e, a, b = send_env
    aid = account(a)
    a.grant(aid, "interactive_read")
    a.grant(aid, "mail_send")
    did = draft(a, aid)
    rid = str(uuid4())
    lease = r.policy.lease(a.p, aid, ["interactive_read", "mail_send"])
    slot = r.open(lease.workspace_id)
    e.entered = threading.Event()
    e.release = threading.Event()

    async def exercise():
        task = asyncio.create_task(
            r.dispatch(
                lease,
                "POST",
                f"drafts/{did}/send",
                body=json.dumps({"request_id": rid, "source_revision": 1}).encode(),
            )
        )
        assert await asyncio.to_thread(e.entered.wait, 3)
        task.cancel()
        try:
            await asyncio.sleep(0.02)
            assert slot.execution.locked(), (
                "HTTP cancellation released provider ownership before DATA finished"
            )
        finally:
            e.release.set()
            try:
                await task
            except asyncio.CancelledError:
                pass
            for _ in range(200):
                row = slot.app.state.send_service.outbox.get(aid, rid)
                if row["status"] == "accepted":
                    break
                await asyncio.sleep(0.01)
        assert row["status"] == "accepted" and len(e.wires) == 1 and not slot.execution.locked()

    asyncio.run(exercise())
