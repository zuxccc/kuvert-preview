"""Local persistent development security; fake IdP/protocols, never provider sockets."""

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from backend.auth.control import ControlStore
from backend.auth.oidc import AuthFailure, WebConfig
from backend.development import Development, DevelopmentTransports
from backend.mail_access.runtime import MailRuntime
from backend.web_app import create_web_app
from test_mail_isolation import Actor
from test_real_mail_send import WireEgress
from test_web_identity import FakeOIDC, ORIGIN, claims


@pytest.fixture
def dev_env(tmp_path, monkeypatch):
    def forbidden(*a, **k):
        pytest.fail("Provider sockets forbidden")

    monkeypatch.setattr("backend.provider.imaplib.IMAP4_SSL", forbidden)
    monkeypatch.setattr("backend.sending.smtplib.SMTP_SSL", forbidden)
    store = ControlStore(tmp_path / "identity.sqlite3", Fernet.generate_key())
    dev = Development(
        dict(
            persistent_development=True,
            development_root=str(tmp_path),
            oidc=dict(local_test=True, origin=ORIGIN, issuer=claims()["iss"]),
        ),
        store,
        WireEgress(),
    )
    runtime = MailRuntime(store, tmp_path / "workspaces", transports=DevelopmentTransports(dev))
    runtime.start = lambda: None
    with TestClient(
        create_web_app(
            WebConfig(ORIGIN, claims()["iss"], "web", "synthetic-only"),
            store,
            FakeOIDC(),
            mail_runtime=runtime,
            development=dev,
        ),
        base_url=ORIGIN,
    ) as web:
        a, b = Actor(store, web, "a"), Actor(store, web, "b")
        with store.db:
            for who, role in [(a, 1), (b, 0)]:
                store.db.execute(
                    "INSERT INTO dev_admissions VALUES(?,?,1,?)",
                    (claims()["iss"], claims("a" if who is a else "b")["sub"], role),
                )
        yield store, dev, runtime, a, b
    store.close()


def configure(a, revision=0):
    return a.call(
        "PUT",
        "/mail/development/policy",
        dict(
            expected_revision=revision,
            network=True,
            send=True,
            providers=["yandex", "mailru"],
            recipients=["person@example.test"],
        ),
    )


def onboard(a, **extra):
    return a.call(
        "POST",
        "/mail/onboard",
        dict(
            provider="yandex",
            email="owner@example.test",
            password="synthetic-only-password",
            server_read_consent=True,
            read=True,
            send=True,
            sent=True,
            **extra,
        ),
    )


def test_network_off_role_csrf_cas(dev_env):
    c, d, r, a, b = dev_env
    assert a.call("GET", "/mail/development").json()["policy"]["network"] is False
    assert b.call("GET", "/mail/development").status_code == 403
    assert configure(b).status_code == 403
    assert onboard(a).status_code == 403
    assert configure(a).status_code == 200
    assert configure(a).status_code == 409
    assert a.web.put("/mail/development/policy", json={}).status_code in {401, 403}


def test_atomic_onboard_independent_grants_and_owner(dev_env):
    c, d, r, a, b = dev_env
    assert configure(a).status_code == 200
    result = onboard(a)
    assert result.status_code == 201, result.text
    aid = result.json()["id"]
    grants = a.call("GET", f"/mail/accounts/{aid}/permissions").json()["permissions"]
    assert {g["purpose"] for g in grants if g["enabled"]} == {
        "interactive_read",
        "mail_send",
        "sent_persistence",
    }
    assert not d.egress.wires and not d.egress.appends
    assert b.call("GET", f"/mail/accounts/{aid}/permissions").status_code == 404
    assert b.call("POST", f"/mail/development/accounts/{aid}/check/imap", {}).status_code == 403
    assert b.call("GET", "/mail/accounts").json()["accounts"] == []
    before = {g["purpose"]: g["epoch"] for g in grants if g["purpose"] in {"interactive_read", "mail_send"}}
    bad = a.call(
        "PUT",
        f"/mail/accounts/{aid}/permission-bundle",
        dict(desired={"interactive_read": False, "mail_send": False}, expected={**before, "mail_send": 999}),
    )
    assert bad.status_code == 409
    assert a.call("GET", f"/mail/accounts/{aid}/permissions").json()["permissions"] == grants
    ok = a.call(
        "PUT",
        f"/mail/accounts/{aid}/permission-bundle",
        dict(desired={"interactive_read": False, "mail_send": False}, expected=before),
    )
    assert ok.status_code == 200
    assert a.call("POST", f"/mail/accounts/{aid}/sync", {}).status_code == 403


def test_failed_probe_compensates_only_pending(dev_env):
    c, d, r, a, b = dev_env
    assert configure(a).status_code == 200

    def fail(*args, **kwargs):
        raise OSError("PRIVATE-SYNTHETIC-MARKER")

    d.egress.smtp_client = fail
    response = onboard(a)
    assert response.status_code == 502, response.text
    assert "PRIVATE" not in response.text
    assert a.call("GET", "/mail/accounts").json()["accounts"] == []
    assert c.db.execute("SELECT count(*) FROM connected_accounts").fetchone()[0] == 0
    assert c.db.execute("SELECT count(*) FROM mail_permissions").fetchone()[0] == 0


def test_policy_epoch_late_result_and_disabled_admission(dev_env):
    c, d, r, a, b = dev_env
    assert configure(a).status_code == 200
    old = d.owner(a.p.user_id, "owner@example.test")
    assert configure(a, 1).status_code == 200
    with pytest.raises(AuthFailure):
        old.enrollment()
    with c.db:
        c.db.execute("UPDATE dev_admissions SET enabled=0")
    assert a.call("GET", "/mail/development").status_code == 403
    with pytest.raises(AuthFailure):
        d.admitted(claims("a")["sub"], verified=True)


def test_development_rejects_production(tmp_path):
    c = ControlStore(tmp_path / "identity.sqlite3", Fernet.generate_key())
    with pytest.raises(ValueError):
        Development(
            dict(persistent_development=True, oidc=dict(local_test=False, origin="https://example.test")), c
        )
    c.close()


@pytest.mark.parametrize("separate_tls", [False, True])
def test_offline_backup_restore_private_new_target(tmp_path, separate_tls):
    import json
    from types import SimpleNamespace
    from scripts.devtools.backup import run

    source = tmp_path / "source"
    source.mkdir()
    for n in ["control", "secrets", "tls", "runtime/keycloak-26.8.2/data"]:
        (source / n).mkdir(parents=True, exist_ok=True)
    cfg = {
        "development_root": str(source),
        "oidc": {"issuer": "https://localhost:19444/realms/email-messenger-dev"},
    }
    for key, name in [
        ("key_file", "secrets/vault"),
        ("tls_key", "tls/key"),
        ("tls_cert", "tls/cert"),
        ("observer_file", "secrets/observer"),
        ("control_dir", "control"),
    ]:
        cfg[key] = str(source / name)
    if separate_tls:
        cfg["oidc"]["identity_ca_file"] = str(source / "tls/root-ca.pem")
        (source / "tls/root-ca.pem").write_bytes(b"synthetic CA, separate from leaf")
    (source / "config.json").write_text(json.dumps(cfg))
    (source / "secrets/vault").write_bytes(b"synthetic-key")
    (source / "control/identity.sqlite3").write_bytes(b"synthetic-database")
    archive = tmp_path / "private.tar.gz"
    args = SimpleNamespace(action="backup", value=str(archive), acknowledge_sensitive=True)
    with pytest.raises(RuntimeError):
        run(args, source, lambda n: 123)
    run(args, source, lambda n: None)
    assert archive.stat().st_mode & 0o777 == 0o600
    target = tmp_path / "new"
    target.mkdir()
    args.action = "restore"
    run(args, target, lambda n: None)
    new = json.loads((target / "config.json").read_text())
    assert new["oidc"]["issuer"] == cfg["oidc"]["issuer"]
    assert new["key_file"] == str(target / "secrets/vault")
    assert new["oidc"]["identity_ca_file"] == str(
        target / ("tls/root-ca.pem" if separate_tls else "tls/cert")
    )
    assert (target / "secrets/vault").read_bytes() == b"synthetic-key"
    assert (target / "run").is_dir()
    with pytest.raises(RuntimeError):
        run(args, target, lambda n: None)


def test_backup_rejects_symlink(tmp_path):
    from types import SimpleNamespace
    from scripts.devtools.backup import run

    source = tmp_path / "source"
    source.mkdir()
    (source / "secrets").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(RuntimeError):
        run(
            SimpleNamespace(action="backup", value=str(tmp_path / "archive"), acknowledge_sensitive=True),
            source,
            lambda n: None,
        )


def test_interrupted_pending_enrollment_explicit_retry(dev_env):
    c, d, r, a, b = dev_env
    assert configure(a).status_code == 200
    pending = r.register(a.p, "owner@example.test", "yandex", "old-synthetic", pending=True)
    assert a.call("POST", f"/mail/accounts/{pending['id']}/sync", {}).status_code == 403
    with d.enrolling(a.p.user_id, "owner@example.test"):
        assert onboard(a).status_code == 409
    result = onboard(a)
    assert result.status_code == 201, result.text
    assert result.json()["id"] == pending["id"]
    lease = r.policy.lease(a.p, pending["id"], ["interactive_read"])
    assert r.policy.secret(lease) == "synthetic-only-password"
    assert c.db.execute("SELECT count(*) FROM connected_accounts").fetchone()[0] == 1


def test_unimplemented_purposes_cannot_be_enabled(dev_env):
    c, d, r, a, b = dev_env
    assert configure(a).status_code == 200
    aid = onboard(a).json()["id"]
    assert (
        a.call(
            "PUT",
            f"/mail/accounts/{aid}/permissions/push_notifications",
            dict(enabled=True, expected_epoch=0),
        ).status_code
        == 403
    )


def test_sent_worker_status_remains_readable_during_append(dev_env):
    import threading
    from uuid import uuid4
    from test_mail_isolation import draft

    c, d, r, a, b = dev_env
    assert configure(a).status_code == 200
    aid = onboard(a).json()["id"]
    did = draft(a, aid)
    entered, release = threading.Event(), threading.Event()

    def blocked_append():
        entered.set()
        assert release.wait(5)

    d.egress.before_append = blocked_append
    request = str(uuid4())
    response = a.call(
        "POST", f"/mail/accounts/{aid}/drafts/{did}/send", dict(request_id=request, source_revision=1)
    )
    assert response.status_code == 202, response.text
    MailRuntime.start(r)
    try:
        assert entered.wait(5)
        state = a.call("GET", f"/mail/accounts/{aid}/sends/{request}")
        assert state.status_code == 200, state.text
        assert state.json()["send"]["status"] == "accepted"
    finally:
        release.set()


def test_backup_serializes_with_start_stop_command_lock(tmp_path):
    import fcntl
    import os
    import subprocess
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    root = tmp_path / "email-messenger-dev-test-lock"
    root.mkdir(mode=0o700)
    (root / "config.json").write_text('{"synthetic":true}')
    archive = tmp_path / "private-backup.tar.gz"
    env = {**os.environ, "EM_DEV_ROOT": str(root), "EM_DEV_ALLOW_DISPOSABLE": "1"}
    code = "import sys;sys.path.insert(0,'scripts/devtools');import cli;print('READY',flush=True);cli.main()"
    with (root / "command.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        child = subprocess.Popen(
            [str(repo / ".venv/bin/python"), "-c", code, "backup", str(archive), "--acknowledge-sensitive"],
            cwd=repo,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert child.stdout.readline().strip() == "READY"
            with pytest.raises(subprocess.TimeoutExpired):
                child.communicate(timeout=0.3)
            assert not archive.exists()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        child.communicate(timeout=10)
        assert child.returncode == 0
    assert archive.exists() and archive.stat().st_mode & 0o777 == 0o600


def test_personal_delivery_requires_explicit_policy_and_preserves_unknown(dev_env):
    from uuid import uuid4
    from test_mail_isolation import draft

    c, d, r, a, b = dev_env
    payload = dict(
        expected_revision=0,
        network=True,
        send=True,
        personal=True,
        providers=["yandex", "mailru"],
        recipients=[],
    )
    assert a.call("PUT", "/mail/development/policy", payload).status_code == 200
    aid = onboard(a).json()["id"]
    did = draft(a, aid)
    d.egress.smtp_mode = "uncertain"
    request = str(uuid4())
    result = a.call(
        "POST", f"/mail/accounts/{aid}/drafts/{did}/send", dict(source_revision=1, request_id=request)
    )
    assert result.status_code == 202, result.text
    assert result.json()["send"]["status"] == "uncertain"
    assert len(d.egress.wires) == 1
    a.call("POST", f"/mail/accounts/{aid}/drafts/{did}/send", dict(source_revision=1, request_id=request))
    other = a.call(
        "POST", f"/mail/accounts/{aid}/drafts/{did}/send", dict(source_revision=1, request_id=str(uuid4()))
    )
    assert other.status_code == 409
    assert len(d.egress.wires) == 1
    assert b.call("GET", f"/mail/accounts/{aid}/sends/{request}").status_code == 404


def test_personal_delivery_rate_limit_is_from_existing_outbox(dev_env):
    from uuid import uuid4
    from test_mail_isolation import draft

    c, d, r, a, b = dev_env
    assert (
        a.call(
            "PUT",
            "/mail/development/policy",
            dict(
                expected_revision=0,
                network=True,
                send=True,
                personal=True,
                providers=["yandex"],
                recipients=[],
            ),
        ).status_code
        == 200
    )
    aid = onboard(a).json()["id"]
    for index in range(2):
        did = draft(a, aid, "Synthetic " + str(index))
        result = a.call(
            "POST",
            f"/mail/accounts/{aid}/drafts/{did}/send",
            dict(source_revision=1, request_id=str(uuid4())),
        )
        assert result.status_code == 202, result.text
        assert result.json()["send"]["status"] == ("accepted" if index == 0 else "failed")
    assert len(d.egress.wires) == 1
    assert result.json()["send"]["reason_code"] == "personal_send_rate_limited"
    # No new table or independent retry queue is used for quotas.
    workspace = r.policy.owned(a.p, aid)["workspace_id"]
    assert r.open(workspace).store.db.execute("SELECT count(*) FROM outgoing").fetchone()[0] == 2


def test_registration_configuration_never_updates_user_records():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/devtools"))
    from registration import configure

    profile = {
        "attributes": [
            {"name": "username", "required": {"roles": ["user"]}},
            {"name": "email", "required": {"roles": ["user"]}, "validations": {"email": {}}},
            {"name": "firstName", "required": {"roles": ["user"]}},
            {"name": "lastName", "required": {"roles": ["user"]}},
        ]
    }
    writes = []

    def request(path, data=None, token=None, method=None):
        if method == "PUT":
            writes.append(path)
            if path.endswith("/users/profile"):
                profile.update(data)
            return {}
        return profile

    configure(request, "synthetic-only-token")
    assert writes == ["/admin/realms/email-messenger-dev/users/profile", "/admin/realms/email-messenger-dev"]
    attrs = {a["name"]: a for a in profile["attributes"]}
    assert attrs["username"]["required"]
    assert not any(attrs[key].get("required") for key in ["email", "firstName", "lastName"])
    assert attrs["email"]["validations"] == {"email": {}}


def test_personal_hour_quota_uses_persisted_ledger_after_workspace_reopen(dev_env):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    from test_mail_isolation import draft

    c, d, r, a, b = dev_env
    assert (
        a.call(
            "PUT",
            "/mail/development/policy",
            dict(
                expected_revision=0,
                network=True,
                send=True,
                personal=True,
                providers=["yandex"],
                recipients=[],
            ),
        ).status_code
        == 200
    )
    aid = onboard(a).json()["id"]
    workspace = r.policy.owned(a.p, aid)["workspace_id"]
    for index in range(20):
        did = draft(a, aid, "Hourly synthetic " + str(index))
        result = a.call(
            "POST",
            f"/mail/accounts/{aid}/drafts/{did}/send",
            dict(
                source_revision=1,
                request_id=str(uuid4()),
            ),
        )
        assert result.status_code == 202, result.text
        assert result.json()["send"]["status"] == "accepted"
        slot = r.open(workspace)
        with slot.store.db:
            slot.store.db.execute(
                "UPDATE outgoing SET created=? WHERE account_id=?",
                (
                    (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
                    aid,
                ),
            )
    assert len(d.egress.wires) == 20
    # Reopen the existing SQLite through a new slot; quotas are not process-memory counters.
    with r.lock:
        slot = r.slots.pop(workspace)
        slot.app.state.sent_worker.stop()
        slot.store.db.close()
    did = draft(a, aid, "Over hourly limit")
    blocked = a.call(
        "POST",
        f"/mail/accounts/{aid}/drafts/{did}/send",
        dict(
            source_revision=1,
            request_id=str(uuid4()),
        ),
    )
    assert blocked.status_code == 202, blocked.text
    assert blocked.json()["send"]["status"] == "failed"
    assert blocked.json()["send"]["reason_code"] == "personal_send_rate_limited"
    assert len(d.egress.wires) == 20


def test_explicit_tls_leaf_preserves_keys_identity_and_existing_data(tmp_path):
    import sys
    import json
    from pathlib import Path
    from datetime import datetime, timedelta, timezone
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/devtools"))
    from local_tls import issue_leaf

    tls = tmp_path / "tls"
    tls.mkdir()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc) - timedelta(minutes=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .sign(key, hashes.SHA256())
    )
    (tls / "server.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (tls / "server.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    (tmp_path / "mail.sqlite3").write_bytes(b"synthetic data must not be opened")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    cfg = dict(
        tls_cert=str(tls / "server.pem"),
        tls_key=str(tls / "server.key"),
        oidc=dict(
            issuer="https://localhost:19444/realms/synthetic", identity_ca_file=str(tls / "server.pem")
        ),
    )

    def private(path, value):
        path.write_bytes(json.dumps(value).encode() if isinstance(value, dict) else value)

    issue_leaf(cfg, tmp_path, private)
    updated = json.loads((tmp_path / "config.json").read_text())
    assert updated == {**cfg, "tls_cert": str(tls / "localhost.pem")}
    leaf_bytes = (tls / "localhost.pem").read_bytes()
    leaf = x509.load_pem_x509_certificate(leaf_bytes)
    assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
        x509.DNSName
    ) == ["localhost"]
    leaf.verify_directly_issued_by(ca)
    issue_leaf(updated, tmp_path, private)
    assert (tls / "localhost.pem").read_bytes() == leaf_bytes
    assert all(path.read_bytes() == content for path, content in before.items())


def test_onboarding_status_is_owner_scoped_csrf_protected_and_reconciles(dev_env):
    c, d, r, a, b = dev_env
    configure(a)
    payload = dict(email='owner@example.test', provider='yandex')
    def status(actor):
        return actor.call('POST', '/mail/onboard/status', payload)
    assert status(a).json() == {'state': 'absent'}
    assert a.web.post('/mail/onboard/status', json=payload).status_code in {401, 403}
    result = onboard(a)
    assert result.status_code == 201
    assert status(a).json() == {'state': 'connected', 'id': result.json()['id']}
    assert status(b).json() == {'state': 'absent'}
    assert c.db.execute('SELECT count(*) FROM connected_accounts').fetchone()[0] == 1
    assert onboard(a).status_code == 409


@pytest.mark.parametrize('protocol', ['imap', 'smtp'])
def test_slow_onboarding_stays_pending_and_late_success_reconciles(dev_env, protocol):
    import threading
    c, d, r, a, b = dev_env
    configure(a)
    entered, release = threading.Event(), threading.Event()
    result = []
    def delay():
        entered.set()
        assert release.wait(5)
    if protocol == 'imap':
        d.egress.on_connect = delay
    else:
        original = d.egress.smtp_client
        def smtp(checkpoint):
            base = original(checkpoint)
            class Slow(base):
                def login(self, *args):
                    delay()
                    return super().login(*args)
            return Slow
        d.egress.smtp_client = smtp
    worker = threading.Thread(target=lambda: result.append(onboard(a)))
    worker.start()
    try:
        assert entered.wait(5)
        status = a.call('POST', '/mail/onboard/status', dict(email='owner@example.test', provider='yandex'))
        assert status.json() == {'state': 'checking'}
        assert not a.call('GET', '/mail/accounts').json()['accounts'][0]['enabled']
        assert not c.db.execute('SELECT 1 FROM mail_permissions WHERE enabled=1').fetchone()
        assert onboard(a).status_code == 409
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert result[0].status_code == 201
    status = a.call('POST', '/mail/onboard/status', dict(email='owner@example.test', provider='yandex')).json()
    assert status == {'state': 'connected', 'id': result[0].json()['id']}
    assert not d.egress.wires and not d.egress.appends


@pytest.mark.parametrize('protocol', ['imap', 'smtp'])
def test_onboarding_deadline_cannot_commit_late_success(dev_env, monkeypatch, protocol):
    import time
    from backend.mail_access.probe_budget import ProbeBudget
    c, d, r, a, b = dev_env
    configure(a)
    monkeypatch.setattr('backend.development_routes.ProbeBudget', lambda: ProbeBudget(0.02))
    if protocol == 'imap':
        d.egress.on_connect = lambda: time.sleep(0.04)
    else:
        original = d.egress.smtp_client
        def smtp(checkpoint):
            base = original(checkpoint)
            class Slow(base):
                def login(self, *args):
                    time.sleep(0.04)
                    return super().login(*args)
            return Slow
        d.egress.smtp_client = smtp
    response = onboard(a)
    assert response.status_code == 504, response.text
    assert response.json()['code'] == 'onboarding_timeout'
    assert not c.db.execute('SELECT 1 FROM connected_accounts').fetchone()
    assert not c.db.execute('SELECT 1 FROM mail_credentials').fetchone()
    assert not c.db.execute('SELECT 1 FROM mail_permissions').fetchone()
    assert a.call('POST', '/mail/onboard/status', dict(email='owner@example.test', provider='yandex')).json() == {'state': 'absent'}


def test_pending_restart_reconciliation_is_read_only(dev_env):
    c, d, r, a, b = dev_env
    configure(a)
    pending = r.register(a.p, 'owner@example.test', 'yandex', 'synthetic-only-password', pending=True)
    before = r.policy.permissions(a.p, pending['id'])
    result = a.call('POST', '/mail/onboard/status', dict(email='OWNER@example.test', provider='yandex'))
    assert result.json() == {'state': 'incomplete'}
    assert r.policy.permissions(a.p, pending['id']) == before
    assert onboard(a).json()['id'] == pending['id']


def test_policy_revoke_during_probe_cannot_enable_account(dev_env):
    c, d, r, a, b = dev_env
    configure(a)
    d.egress.on_connect = lambda: configure(a, 1)
    assert onboard(a).status_code == 502
    assert not c.db.execute('SELECT 1 FROM connected_accounts WHERE enabled=1').fetchone()
    assert not c.db.execute('SELECT 1 FROM mail_credentials').fetchone()
    assert not d.egress.wires and not d.egress.appends
