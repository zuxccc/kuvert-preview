"""N2-C1: no real DNS, sockets, credentials, SMTP or APPEND in these tests."""

import socket
import ssl
import pytest
from backend.auth.oidc import AuthFailure, WebConfig
from backend.mail_access.real_read import ImapEgress, RealReadTransports


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "192.168.1.2",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "::",
        "fc00::1",
        "fe80::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "64:ff9b::7f00:1",
        "2002:7f00:1::",
        "2001:db8::1",
        "fe80::1%lo",
    ],
)
def test_private_reserved_transition_targets_rejected(address):
    assert not ImapEgress.public(address)


class RawSocket:
    def __init__(self, *args):
        self.destination = None
        self.closed = False

    def settimeout(self, value):
        assert value == 20

    def connect(self, address):
        self.destination = address

    def close(self):
        self.closed = True


class TLS:
    check_hostname = True
    verify_mode = ssl.CERT_REQUIRED
    minimum_version = ssl.TLSVersion.TLSv1_2

    def wrap_socket(self, raw, server_hostname):
        self.name = server_hostname
        return raw


def answer(address="93.184.216.34", port=993):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))]


def test_numeric_pin_original_tls_hostname_and_no_rebinding_lookup():
    resolutions = []
    sockets = []
    checks = []

    def resolve(*args, **kwargs):
        resolutions.append(args)
        return answer() if len(resolutions) == 1 else answer("127.0.0.1")

    def factory(*args):
        raw = RawSocket()
        sockets.append(raw)
        return raw

    tls = TLS()
    result = ImapEgress(resolve, factory).socket("imap.yandex.com", 993, tls, lambda: checks.append(True))
    assert (
        len(resolutions) == 1
        and result.destination == ("93.184.216.34", 993)
        and tls.name == "imap.yandex.com"
    )
    assert len(checks) == 3


@pytest.mark.parametrize(
    "answers", [answer("127.0.0.1"), answer() + answer("169.254.169.254"), [], answer(port=465)]
)
def test_dns_answer_rejected_before_socket_creation(answers):
    def forbidden(*args):
        pytest.fail("Socket must not be constructed")

    with pytest.raises(AuthFailure):
        ImapEgress(lambda *a, **k: answers, forbidden).socket("imap.mail.ru", 993, TLS(), lambda: None)


@pytest.mark.parametrize(
    "host,port",
    [("127.0.0.1", 993), ("imap.yandex.com.evil.test", 993), ("imap.mail.ru", 143), ("smtp.mail.ru", 465)],
)
def test_unreviewed_endpoint_cannot_resolve(host, port):
    def forbidden(*args, **kwargs):
        pytest.fail("DNS must not run")

    with pytest.raises(AuthFailure):
        ImapEgress(forbidden).socket(host, port, TLS(), lambda: None)


def test_bad_tls_and_revoked_lease_fail_before_io():
    def forbidden(*args, **kwargs):
        pytest.fail("No network allowed")

    tls = TLS()
    tls.check_hostname = False
    with pytest.raises(AuthFailure):
        ImapEgress(forbidden).socket("imap.mail.ru", 993, tls, lambda: None)

    def revoked():
        raise AuthFailure("permission_revoked", 403)

    with pytest.raises(AuthFailure):
        ImapEgress(forbidden).socket("imap.mail.ru", 993, TLS(), revoked)


def test_tls_error_closes_socket_and_never_downgrades():
    raw = RawSocket()

    class InvalidCert(TLS):
        def wrap_socket(self, *args, **kwargs):
            raise ssl.SSLCertVerificationError("synthetic certificate failure")

    with pytest.raises(ssl.SSLCertVerificationError):
        ImapEgress(lambda *a, **k: answer(), lambda *a: raw).socket(
            "imap.mail.ru", 993, InvalidCert(), lambda: None
        )
    assert raw.closed


def test_network_off_and_nonapproved_mailbox_never_build_reader():
    transport = RealReadTransports(approved_mailboxes=["owner@example.test"])
    with pytest.raises(AuthFailure):
        transport.enrollment()
    with pytest.raises(AuthFailure):
        transport.validate("other@example.test", "mailru", "synthetic-password")
    with pytest.raises(AuthFailure):
        transport.validate("owner@example.test", "mailru", "secret\r\ncommand")
    with pytest.raises(AuthFailure):
        transport.sender()
    with pytest.raises(AuthFailure):
        transport.sent()


def test_real_mode_rejects_public_or_mixed_launch_configuration():
    public = WebConfig("https://web.example.test", "https://idp.example.test/realm", "web", "synthetic")
    with pytest.raises(ValueError):
        RealReadTransports.local_config({}, public)
    local = WebConfig(
        "https://localhost:18766", "http://localhost:18080/realm", "web", "synthetic", local_test=True
    )
    with pytest.raises(ValueError):
        RealReadTransports.local_config({"synthetic_mail": True}, local)
    with pytest.raises(ValueError):
        RealReadTransports(network_authorized=True)


class FixtureEgress:
    """IMAP API double; all parsing/normalization/cache/projections remain real M1."""

    def __init__(self):
        self.logins = []
        self.profiles = []
        self.on_connect = None
        self.on_fetch = None
        self.fail = False

    def client(self, profile, checkpoint):
        owner = self
        owner.profiles.append(profile.id)

        class Client:
            capabilities = ()

            def __init__(self, host, port, ssl_context, timeout):
                assert host == profile.imap_host and port == 993 and ssl_context.check_hostname
                if owner.on_connect:
                    owner.on_connect()

            def login(self, email, password):
                checkpoint()
                if owner.fail:
                    raise __import__("imaplib").IMAP4.error("PRIVATE-CREDENTIAL-MARKER")
                owner.logins.append((email, profile.id))
                return "OK", []

            def list(self):
                checkpoint()
                return "OK", [b'(\\Inbox) "/" "INBOX"', b'(\\Sent) "/" "Sent"']

            def select(self, folder, readonly):
                checkpoint()
                assert readonly
                self.folder = folder.strip('"')
                return "OK", []

            def response(self, name):
                return name, [b"1"]

            def wire(self, uid):
                return f"From: Friend <friend@example.test>\r\nTo: owner@example.test\r\nSubject: Topic {uid}\r\nMessage-ID: <{uid}@example.test>\r\nDate: Tue, 24 Nov 2026 10:00:00 +0000\r\n\r\nPrivate {profile.id} body {uid}".encode()

            def uid(self, command, *args):
                checkpoint()
                if owner.on_fetch:
                    owner.on_fetch()
                if command == "search":
                    return "OK", [b"1 2" if self.folder == "INBOX" else b""]
                uid, query = args
                wire = self.wire(uid)
                if query == "(RFC822.SIZE)":
                    return "OK", [f"{uid} (RFC822.SIZE {len(wire)})".encode()]
                assert "BODY.PEEK[]" in query or query == "(UID FLAGS)"
                if query == "(UID FLAGS)":
                    return "OK", [f"{uid} (UID {uid} FLAGS ())".encode()]
                return "OK", [
                    (
                        f'{uid} (UID {uid} FLAGS () INTERNALDATE "24-Nov-2026 10:00:00 +0000" BODY[] {{{len(wire)}}}'.encode(),
                        wire,
                    )
                ]

            def logout(self):
                return "BYE", []

            def shutdown(self):
                pass

        return Client


@pytest.fixture
def real_env(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient
    from backend.auth.control import ControlStore
    from backend.web_app import create_web_app
    from backend.mail_access.runtime import MailRuntime
    from test_web_identity import FakeOIDC, claims, ORIGIN
    from test_mail_isolation import Actor

    def forbidden(*args, **kwargs):
        pytest.fail("Real network is forbidden")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    egress = FixtureEgress()
    transport = RealReadTransports(
        network_authorized=True, approved_mailboxes=["owner@example.test"], egress=egress
    )
    control = ControlStore(tmp_path / "control.sqlite3", Fernet.generate_key())
    runtime = MailRuntime(control, tmp_path / "workspaces", transports=transport)
    config = WebConfig(ORIGIN, claims()["iss"], "web", "synthetic-secret")
    with TestClient(
        create_web_app(config, control, FakeOIDC(), mail_runtime=runtime), base_url=ORIGIN
    ) as web:
        yield control, runtime, egress, Actor(control, web, "a"), Actor(control, web, "b")
    control.close()


def connect(actor, provider="yandex", consent=True):
    return actor.call(
        "POST",
        "/mail/accounts",
        {
            "provider": provider,
            "email": "owner@example.test",
            "password": "synthetic-app-password",
            "server_read_consent": consent,
        },
    )


def test_owner_consent_default_grants_and_real_m1_imap_projections(real_env):
    c, r, e, a, b = real_env
    assert connect(a, consent=False).status_code == 403
    aa = connect(a).json()["id"]
    bb = connect(b, "mailru").json()["id"]
    assert aa != bb
    assert not e.logins
    assert not any(
        g["enabled"] for g in a.call("GET", f"/mail/accounts/{aa}/permissions").json()["permissions"]
    )
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 403 and not e.logins
    a.grant(aa, "interactive_read")
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {"limit": 50}).status_code == 200
    assert e.logins == [("owner@example.test", "yandex")]
    chats = a.call("GET", f"/mail/accounts/{aa}/chats").json()["chats"]
    assert len(chats) == 1
    detail = a.call("GET", f"/mail/accounts/{aa}/chats/{chats[0]['id']}?view=all").json()
    assert len(detail["threads"]) == 2 and len(detail["messages"]) == 2
    ids = {m["id"] for m in detail["messages"]}
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 200
    again = a.call("GET", f"/mail/accounts/{aa}/chats/{chats[0]['id']}?view=all").json()
    assert {m["id"] for m in again["messages"]} == ids
    assert b.call("GET", f"/mail/accounts/{aa}/chats").status_code == 404
    b.grant(bb, "interactive_read")
    assert b.call("POST", f"/mail/accounts/{bb}/sync", {}).status_code == 200
    assert e.logins[-1][1] == "mailru"
    assert all(
        "synthetic-app-password" not in x
        for x in [
            str(c.db.execute("SELECT sealed FROM mail_credentials").fetchall()),
            a.call("GET", "/mail/accounts").text,
        ]
    )


def test_read_only_server_guard_even_if_dangerous_grants_exist(real_env):
    c, r, e, a, b = real_env
    aa = connect(a).json()["id"]
    a.grant(aa, "interactive_read")
    for purpose in ["mail_send", "sent_persistence", "background_detection"]:
        assert (
            a.call(
                "PUT", f"/mail/accounts/{aa}/permissions/{purpose}", {"enabled": True, "expected_epoch": 0}
            ).status_code
            == 403
        )
    with c.lock, c.db:
        c.db.execute("UPDATE mail_permissions SET enabled=1 WHERE account_id=?", (aa,))
    for tail in ["send", "drafts/x/send", "sends/x/sent", "jobs/sync"]:
        assert a.call("POST", f"/mail/accounts/{aa}/{tail}", {}).status_code == 403
    assert r.run_jobs_once() == 0 and r.worker is None and not e.logins
    slot = r.open(r.policy.resolve(a.p, aa).workspace_id)
    assert not slot.app.state.sending_enabled
    assert slot.store.db.execute("SELECT count(*) FROM outgoing").fetchone()[0] == 0


@pytest.mark.parametrize("phase", ["connect", "fetch"])
def test_revoke_blocks_login_or_late_snapshot(real_env, phase):
    c, r, e, a, b = real_env
    aa = connect(a).json()["id"]
    a.grant(aa, "interactive_read")

    def revoke():
        with c.lock, c.db:
            c.db.execute("UPDATE mail_permissions SET enabled=0,epoch=epoch+1 WHERE account_id=?", (aa,))

    if phase == "connect":
        e.on_connect = revoke
    else:
        e.on_fetch = revoke
    result = a.call("POST", f"/mail/accounts/{aa}/sync", {})
    assert result.status_code == 403
    if phase == "connect":
        assert not e.logins
    slot = r.open(r.policy.workspace(a.p))
    assert slot.store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


def test_failed_auth_keeps_cache_and_hides_provider_exception(real_env, caplog):
    c, r, e, a, b = real_env
    aa = connect(a).json()["id"]
    a.grant(aa, "interactive_read")
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 200
    e.fail = True
    result = a.call("POST", f"/mail/accounts/{aa}/sync", {})
    assert result.status_code == 502
    assert "PRIVATE-CREDENTIAL-MARKER" not in result.text + caplog.text
    assert len(a.call("GET", f"/mail/accounts/{aa}/chats").json()["chats"]) == 1
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {"limit": 51}).status_code == 422


def test_network_off_rejects_secret_before_reading_request(real_env):
    c, r, e, a, b = real_env
    r.transports.network_authorized = False
    result = connect(a)
    assert result.status_code == 403
    assert not c.db.execute("SELECT 1 FROM mail_credentials").fetchone() and not e.logins


def test_wire_command_gate_and_literal_budget_never_issue_writes():
    from backend.models import ProviderError
    from backend.provider_config import YANDEX

    factory = ImapEgress().client(YANDEX, lambda: None)
    client = factory.__new__(factory)
    client.remaining = 5
    for command, args in [("APPEND", ()), ("STORE", ()), ("SELECT", ()), ("UID", ("STORE",))]:
        with pytest.raises(ProviderError):
            client._command(command, *args)
    with pytest.raises(ProviderError):
        client.read(6)


def test_real_read_restart_preserves_cache_ids_and_owner_binding(real_env):
    from backend.mail_access.runtime import MailRuntime

    c, r, e, a, b = real_env
    aa = connect(a).json()["id"]
    a.grant(aa, "interactive_read")
    assert a.call("POST", f"/mail/accounts/{aa}/sync", {}).status_code == 200
    workspace = r.policy.resolve(a.p, aa).workspace_id
    original = r.open(workspace).store.db.execute("SELECT id FROM messages ORDER BY id").fetchall()
    logins = list(e.logins)
    r.close()
    again = MailRuntime(c, r.root, transports=r.transports)
    try:
        assert again.policy.resolve(a.p, aa).workspace_id == workspace
        assert again.listing(a.p)[0]["id"] == aa
        assert again.listing(b.p) == []
        assert (
            again.open(workspace).store.db.execute("SELECT id FROM messages ORDER BY id").fetchall()
            == original
        )
        assert e.logins == logins and again.run_jobs_once() == 0
        assert not again.open(workspace).app.state.sending_enabled
    finally:
        again.close()
        r.close = lambda: None


def test_corrupt_vault_fails_closed_without_provider_login(real_env, caplog):
    c, r, e, a, b = real_env
    aa = connect(a).json()["id"]
    a.grant(aa, "interactive_read")
    with c.lock, c.db:
        c.db.execute("UPDATE mail_credentials SET sealed='corrupt' WHERE account_id=?", (aa,))
    result = a.call("POST", f"/mail/accounts/{aa}/sync", {})
    assert result.status_code == 500 and result.json()["code"] == "mail_operation_failed"
    assert not e.logins
    assert "synthetic-app-password" not in result.text + caplog.text


def test_unapproved_mailbox_and_custom_endpoint_rejected_before_storage(real_env):
    c, r, e, a, b = real_env
    data = dict(
        provider="yandex",
        email="not-approved@example.test",
        password="synthetic-only",
        server_read_consent=True,
    )
    assert a.call("POST", "/mail/accounts", data).status_code == 403
    data["email"] = "owner@example.test"
    data["imap_host"] = "127.0.0.1"
    assert a.call("POST", "/mail/accounts", data).status_code == 422
    assert not c.db.execute("SELECT 1 FROM mail_credentials").fetchone() and not e.logins


def test_revoke_before_login_closes_established_tls_client():
    from backend.provider_config import YANDEX

    def revoked():
        raise AuthFailure("permission_revoked", 403)

    factory = ImapEgress().client(YANDEX, revoked)
    client = factory.__new__(factory)
    closed = []
    client.shutdown = lambda: closed.append(True)
    with pytest.raises(AuthFailure):
        client.login("owner@example.test", "synthetic-only")
    assert closed == [True]


def test_sync_status_tracks_late_success_and_rejects_duplicate_and_foreign_owner(real_env):
    import threading
    c, r, e, a, b = real_env
    aa = connect(a).json()['id']
    a.grant(aa, 'interactive_read')
    entered, release = threading.Event(), threading.Event()
    results = []
    def delay():
        entered.set()
        assert release.wait(5)
    e.on_fetch = delay
    worker = threading.Thread(target=lambda: results.append(a.call('POST', f'/mail/accounts/{aa}/sync', {})))
    worker.start()
    try:
        assert entered.wait(5)
        assert a.call('GET', f'/mail/accounts/{aa}/sync-status').json()['state'] == 'running'
        assert b.call('GET', f'/mail/accounts/{aa}/sync-status').status_code == 404
        assert a.call('POST', f'/mail/accounts/{aa}/sync', {}).status_code == 409
        assert a.call('GET', f'/mail/accounts/{aa}/chats').status_code == 200
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and results[0].status_code == 200
    assert a.call('GET', f'/mail/accounts/{aa}/sync-status').json()['state'] == 'succeeded'
    a.grant(aa, 'interactive_read', False)
    assert a.call('GET', f'/mail/accounts/{aa}/sync-status').status_code == 403


@pytest.mark.parametrize('error,code', [(TimeoutError(), 'sync_timeout'), (socket.gaierror(), 'sync_dns_failed'), (ConnectionError(), 'sync_network_failed')])
def test_sync_errors_are_classified_without_deleting_cached_history(real_env, error, code):
    c, r, e, a, b = real_env
    aa = connect(a).json()['id']
    a.grant(aa, 'interactive_read')
    assert a.call('POST', f'/mail/accounts/{aa}/sync', {}).status_code == 200
    before = a.call('GET', f'/mail/accounts/{aa}/chats').json()
    def fail():
        raise error
    e.on_connect = fail
    response = a.call('POST', f'/mail/accounts/{aa}/sync', {})
    assert response.status_code == 502 and response.json()['code'] == code
    after = a.call('GET', f'/mail/accounts/{aa}/chats').json()
    assert after['chats'] == before['chats']
    assert after['coverage'] == 'stale'
    state = a.call('GET', f'/mail/accounts/{aa}/sync-status').json()
    assert state['state'] == 'failed' and state['code'] == code
    assert len(state['operation_id']) == 36


def test_sync_deadline_rejects_late_snapshot_without_erasing_cache(real_env, monkeypatch):
    import time
    from backend.mail_access.probe_budget import ProbeBudget
    c, r, e, a, b = real_env
    aa = connect(a).json()['id']
    a.grant(aa, 'interactive_read')
    assert a.call('POST', f'/mail/accounts/{aa}/sync', {}).status_code == 200
    before = a.call('GET', f'/mail/accounts/{aa}/chats').json()['chats']
    monkeypatch.setattr('backend.mail_access.runtime.ProbeBudget', lambda _: ProbeBudget(0.01))
    e.on_fetch = lambda: time.sleep(0.03)
    response = a.call('POST', f'/mail/accounts/{aa}/sync', {})
    assert response.status_code >= 400 and response.json()['code'] == 'sync_timeout'
    assert a.call('GET', f'/mail/accounts/{aa}/chats').json()['chats'] == before


def test_sync_operation_correlation_is_validated_and_does_not_leak_execution_lock(real_env):
    c, r, e, a, b = real_env
    aa = connect(a).json()['id']
    a.grant(aa, 'interactive_read')
    assert a.call('POST', f'/mail/accounts/{aa}/sync', {'operation_id':'invalid'}).status_code == 422
    operation = '12345678-1234-4234-8234-123456789abc'
    assert a.call('POST', f'/mail/accounts/{aa}/sync', {'operation_id':operation}).status_code == 200
    assert a.call('GET', f'/mail/accounts/{aa}/sync-status').json()['operation_id'] == operation
